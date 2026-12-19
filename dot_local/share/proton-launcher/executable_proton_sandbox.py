#!/usr/bin/env python3
"""
Sandboxed replacement for `proton run`.

proton-launch.sh --sandbox points the monitor at this script instead of Proton, so the
monitor calls:   proton_sandbox.py run TARGET.exe      (real Proton comes in $PROTON_REAL)

Layers, all unprivileged (no root, no setuid):
  * user/pid/ipc/uts/cgroup namespaces, zero capabilities, no nested user namespaces
  * empty root: only /usr, a curated /etc, the Proton runner (ro), a dedicated prefix (rw)
    and the exe's own folder (rw by default) are visible. No $HOME, no Steam dir, no ~/.ssh
  * scrubbed environment (no tokens, no D-Bus/SSH-agent sockets)
  * own network namespace; all TCP is redirected to a gate that asks you (proton_netgate.py)
  * private X server (rootful Xwayland / Xephyr) so the game can't see or type into your windows
  * seccomp filter (x86_64 + i386) denying namespace/bpf/io_uring/mount/module/keyring syscalls

Fails closed: if any layer can't be set up, nothing is launched.

  proton_sandbox.py run TARGET     launch (what the monitor calls)
  proton_sandbox.py check          report missing dependencies and whether limits are enforceable
  proton_sandbox.py check --quick  dependencies only (what the launcher runs)
"""
import hashlib
import json
import os
import re
import select
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import proton_gamepads  # noqa: E402
from proton_profile import native_resolution  # noqa: E402

HOME = Path.home()
UID, GID = os.getuid(), os.getgid()
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config")) / "proton-launch"
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", HOME / ".local/state")) / "proton-launch"
SANDBOX_HOME = Path(os.environ.get("XDG_DATA_HOME", HOME / ".local/share")) / "proton-sandboxes"

# None = unlimited. Overridable per program in sandbox-games.json. Enforced with systemd-run --user --scope.
LIMIT_DEFAULTS = {"memory": "80%", "no_swap": True, "cpu": None, "tasks": 4096}

DEFAULTS = {
    "network": "gated",      # gated | off
    "audio": True,           # exposes the PulseAudio/PipeWire-pulse socket (can also record the mic)
    "game_dir": "ro",        # ro | divert | rw   (the exe's own folder: read-only, writes diverted into
                             # the sandbox's own storage, or read-write on the real folder)
    "runner_scratch_mb": 512,  # RAM-backed scratch the Proton runner may write to (lock files, fixups); discarded on exit
    "window_manager": "auto",  # auto | none | a command: gives windows inside the private display borders, so they can be moved/closed
    "resolution": "native",  # native (biggest connected monitor, detected at launch) | WIDTHxHEIGHT
    "fullscreen": False,
    "limits": dict(LIMIT_DEFAULTS),
    # global, all sandboxed programs; devices are {"name","vendor","product"} identities
    "gamepads": {"enabled": False, "devices": [], "hidraw": False},
}

# --------------------------------------------------------------------------
# seccomp (classic BPF, assembled by hand; syscall numbers from the kernel headers)
# --------------------------------------------------------------------------
BLOCK64 = {
    "unshare": 272, "setns": 308, "bpf": 321, "perf_event_open": 298, "userfaultfd": 323,
    "keyctl": 250, "add_key": 248, "request_key": 249, "io_uring_setup": 425,
    "io_uring_enter": 426, "io_uring_register": 427, "mount": 165, "umount2": 166,
    "pivot_root": 155, "chroot": 161, "kexec_load": 246, "kexec_file_load": 320,
    "init_module": 175, "finit_module": 313, "delete_module": 176, "open_by_handle_at": 304,
    "name_to_handle_at": 303, "move_mount": 429, "open_tree": 428, "fsopen": 430,
    "fsconfig": 431, "fsmount": 432, "fspick": 433, "mount_setattr": 442, "reboot": 169,
    "swapon": 167, "swapoff": 168, "acct": 163, "syslog": 103, "uselib": 134,
    "lookup_dcookie": 212, "quotactl": 179, "settimeofday": 164, "clock_settime": 227,
    "adjtimex": 159, "clock_adjtime": 305, "sethostname": 170, "setdomainname": 171,
    "iopl": 172, "ioperm": 173, "vhangup": 153, "pidfd_getfd": 438, "_sysctl": 156,
}
BLOCK32 = {
    "unshare": 310, "setns": 346, "bpf": 357, "perf_event_open": 336, "userfaultfd": 374,
    "keyctl": 288, "add_key": 286, "request_key": 287, "io_uring_setup": 425,
    "io_uring_enter": 426, "io_uring_register": 427, "mount": 21, "umount2": 52,
    "pivot_root": 217, "chroot": 61, "kexec_load": 283, "init_module": 128,
    "finit_module": 350, "delete_module": 129, "open_by_handle_at": 342,
    "name_to_handle_at": 341, "move_mount": 429, "open_tree": 428, "fsopen": 430,
    "fsconfig": 431, "fsmount": 432, "fspick": 433, "mount_setattr": 442, "reboot": 88,
    "swapon": 87, "swapoff": 115, "acct": 51, "syslog": 103, "uselib": 86,
    "lookup_dcookie": 253, "quotactl": 131, "settimeofday": 79, "clock_settime": 264,
    "adjtimex": 124, "clock_adjtime": 343, "sethostname": 74, "setdomainname": 121,
    "iopl": 110, "ioperm": 101, "vhangup": 111, "pidfd_getfd": 438, "_sysctl": 149,
}
CLONE = {64: 56, 32: 120}
CLONE3 = 435
CLONE_NS_MASK = 0x7E020000     # NEWNS|NEWCGROUP|NEWUTS|NEWIPC|NEWUSER|NEWPID|NEWNET
AUDIT_X86_64, AUDIT_I386 = 0xC000003E, 0x40000003
RET_ALLOW = 0x7FFF0000
RET_EPERM, RET_ENOSYS = 0x00050000 | 1, 0x00050000 | 38
# NOT blocked on purpose: modify_ldt, personality, ptrace, futex_waitv (Wine/Proton need them)


def build_seccomp():
    """Raw cBPF program (what bwrap --seccomp expects). x86_64 hosts only."""
    prog = []
    L = lambda n: prog.append(("label", n))
    I = lambda *t: prog.append(t)

    I("ld", 4)
    I("jeq", AUDIT_X86_64, "x64", None)
    I("jeq", AUDIT_I386, "x32", "eperm")

    for bits, table, lab in ((64, BLOCK64, "x64"), (32, BLOCK32, "x32")):
        L(lab)
        I("ld", 0)
        if bits == 64:
            I("jset", 0x40000000, "enosys", None)     # x32 ABI: never needed
        for nr in table.values():
            I("jeq", nr, "eperm", None)
        I("jeq", CLONE3, "enosys", None)               # glibc falls back to clone()
        I("jeq", CLONE[bits], f"clone{bits}", "allow")
        L(f"clone{bits}")
        I("ld", 16)                                     # args[0] = flags
        I("jset", CLONE_NS_MASK, "eperm", "allow")
    L("eperm");  I("ret", RET_EPERM)
    L("enosys"); I("ret", RET_ENOSYS)
    L("allow");  I("ret", RET_ALLOW)

    idx, pos = {}, 0
    for t in prog:
        if t[0] == "label":
            idx[t[1]] = pos
        else:
            pos += 1
    out, pos = b"", 0
    for t in prog:
        if t[0] == "label":
            continue
        op = t[0]
        if op == "ld":
            out += struct.pack("HBBI", 0x20, 0, 0, t[1])
        elif op == "ret":
            out += struct.pack("HBBI", 0x06, 0, 0, t[1])
        else:
            code = 0x15 if op == "jeq" else 0x45
            jt = idx[t[2]] - (pos + 1) if t[2] else 0
            jf = idx[t[3]] - (pos + 1) if t[3] else 0
            assert 0 <= jt < 256 and 0 <= jf < 256, "bpf jump out of range"
            out += struct.pack("HBBI", code, jt, jf, t[1])
        pos += 1
    return out


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def log(msg):
    line = f"[sandbox] {msg}"
    print(line, file=sys.stderr, flush=True)
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with open(STATE_DIR / "sandbox.log", "a") as f:
            f.write(time.strftime("%F %T ") + line + "\n")
    except OSError:
        pass


def die(msg):
    log(f"REFUSING TO RUN: {msg}")
    ns = shutil.which("notify-send")
    if ns:   # the monitor window closes in 3 seconds; make sure the reason is seen
        try:
            subprocess.run([ns, "-u", "critical", "-a", "Proton sandbox",
                            "Proton sandbox refused to run", msg[:400]], timeout=5, check=False)
        except Exception:
            pass
    sys.exit(125)


def load_cfg():
    cfg = json.loads(json.dumps(DEFAULTS))
    try:
        user = json.loads((CONFIG_DIR / "sandbox.json").read_text())
    except (OSError, ValueError):
        user = {}
    for k, v in (user.items() if isinstance(user, dict) else []):
        if k in ("limits", "gamepads") and isinstance(v, dict):
            cfg[k].update(v)
        elif k in cfg:
            cfg[k] = v
    if cfg["network"] not in ("gated", "off"):
        cfg["network"] = "gated"
    if cfg["game_dir"] not in ("ro", "divert", "rw"):
        cfg["game_dir"] = "ro"
    if cfg["resolution"] != "native" and not re.fullmatch(r"\d{3,5}x\d{3,5}", str(cfg["resolution"])):
        cfg["resolution"] = "native"
    try:
        cfg["runner_scratch_mb"] = max(64, int(cfg["runner_scratch_mb"]))
    except (TypeError, ValueError):
        cfg["runner_scratch_mb"] = 512
    return cfg


def which(tool):
    """shutil.which, but also looks in sbin (nft/ip aren't on a user's PATH everywhere)."""
    return shutil.which(tool, path=os.environ.get("PATH", "") + ":/usr/sbin:/sbin:/usr/bin")


def preflight():
    return [t for t in ("bwrap", "unshare", "nft", "ip") if not which(t)]


def is_broad(folder):
    folder = Path(folder)
    fixed = {Path(p) for p in ("/", "/tmp", "/var", "/usr", "/etc", "/mnt", "/media", "/run",
                              "/home", "/opt", "/srv", "/dev", "/proc", "/sys", "/boot")}
    fixed |= {HOME / d for d in ("Downloads", "Desktop", "Documents", "Pictures", "Videos",
                                 "Music", "Public")}
    if folder in fixed:
        return True
    # folder contains $HOME or something sensitive in it
    for s in (HOME, HOME / ".ssh", HOME / ".gnupg", HOME / ".config", HOME / ".local",
              HOME / ".steam", HOME / ".mozilla"):
        if folder == s or folder in s.parents:
            return True
    return False


def passthrough_env():
    keep = {}
    for k, v in os.environ.items():
        if k in ("LANG", "LANGUAGE", "TZ", "TERM") or k.startswith(("LC_", "PROTON_", "DXVK_", "VKD3D_",
                "WINE", "MANGOHUD", "__GL_", "__GLX_", "__NV_", "__VK_", "MESA_", "RADV_", "SDL_", "STEAM_COMPAT_DATA",
                "STEAM_COMPAT_SHADER", "DRI_PRIME", "PULSE_LATENCY", "PIPEWIRE_LATENCY", "ENABLE_")):
            keep[k] = v
    return keep


# --------------------------------------------------------------------------
# resource limits (systemd transient scope, verified from inside it)
# --------------------------------------------------------------------------
_MEM_RE = re.compile(r"^(?:(\d{1,3})%|(\d+(?:\.\d+)?)([KMGT]))$")
BUS_HINT = ("can't reach your systemd user session. It needs a running user manager and "
            "XDG_RUNTIME_DIR set (normal on a KDE login). Or turn the limits off in Proton Launch Settings.")
DELEGATE_HINT = ("systemd must delegate the controllers to your user session: "
                 "sudo systemctl edit user@.service, add  [Service]  Delegate=cpu cpuset io memory pids  "
                 "then log out and in. Or turn the limits off in Proton Launch Settings.")


def normalize_limits(lim):
    """Validate; returns a clean dict, raises ValueError with a readable message."""
    out = {"memory": None, "no_swap": bool(lim.get("no_swap", True)), "cpu": None, "tasks": None}
    m = lim.get("memory")
    if m not in (None, "", 0):
        m = str(m).strip().upper()
        mm = _MEM_RE.match(m)
        if not mm or (mm.group(1) and not 1 <= int(mm.group(1)) <= 100):
            raise ValueError(f"bad memory limit {m!r} (use e.g. 80% or 8G)")
        out["memory"] = m
    c = lim.get("cpu")
    if c not in (None, "", 0):
        c = int(c)
        if not 1 <= c <= 100000:
            raise ValueError("cpu limit must be 1-100000 (percent of one core)")
        out["cpu"] = c
    t = lim.get("tasks")
    if t not in (None, "", 0):
        t = int(t)
        if not 16 <= t <= 4000000:
            raise ValueError("task limit must be 16-4000000")
        out["tasks"] = t
    return out


def effective_limits(cfg, exe):
    lim = dict(cfg["limits"])
    try:
        games = json.loads((CONFIG_DIR / "sandbox-games.json").read_text())
    except (OSError, ValueError):
        games = {}
    over = (games.get(exe) or {}).get("limits") if isinstance(games, dict) else None
    if isinstance(over, dict):
        lim.update({k: v for k, v in over.items() if k in LIMIT_DEFAULTS})
    return normalize_limits(lim)


def limit_properties(lim):
    p = []
    if lim["memory"]:
        p.append(f"MemoryMax={lim['memory']}")
        if lim["no_swap"]:
            p.append("MemorySwapMax=0")
    if lim["cpu"]:
        p.append(f"CPUQuota={lim['cpu']}%")
    if lim["tasks"]:
        p.append(f"TasksMax={lim['tasks']}")
    return p


def mem_total():
    return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")


def mem_bytes(spec, total):
    mm = _MEM_RE.match(spec)
    if mm.group(1):
        return total * int(mm.group(1)) // 100
    return int(float(mm.group(2)) * 1024 ** "KMGT".index(mm.group(3)) * 1024)


def own_cgroup_dir(root="/sys/fs/cgroup", proc="/proc/self/cgroup"):
    try:
        for line in Path(proc).read_text().splitlines():
            if line.startswith("0::"):
                return Path(root) / line[3:].replace(" (deleted)", "").strip().lstrip("/")
    except OSError:
        pass
    return None


def verify_limits(lim, cdir, total):
    """Read the limits back from the cgroup we are actually in. [] means enforced."""
    if cdir is None:
        return ["cgroup v2 is not in use"]
    problems = []

    def val(name):
        try:
            return (cdir / name).read_text().strip()
        except OSError:
            return None

    if lim["memory"]:
        want, got = mem_bytes(lim["memory"], total), val("memory.max")
        if got is None:
            problems.append("memory controller unavailable")
        elif got == "max" or abs(int(got) - want) > max(want // 50, 1 << 20):
            problems.append(f"memory.max is {got}, expected about {want}")
        if lim["no_swap"]:
            sw = val("memory.swap.max")
            if sw is None:
                problems.append("swap limit unavailable")
            elif sw != "0":
                problems.append(f"memory.swap.max is {sw}, expected 0")
    if lim["cpu"]:
        got = val("cpu.max")
        if got is None:
            problems.append("cpu controller unavailable")
        else:
            q, _, per = got.partition(" ")
            if q == "max" or abs(int(q) * 100 / int(per or 100000) - lim["cpu"]) > 1:
                problems.append(f"cpu.max is '{got}', expected {lim['cpu']}%")
    if lim["tasks"]:
        got = val("pids.max")
        if got is None:
            problems.append("pids controller unavailable")
        elif got != str(lim["tasks"]):
            problems.append(f"pids.max is {got}, expected {lim['tasks']}")
    return problems


def scope_probe():
    """None if a transient user scope can be created, else the reason."""
    sr = which("systemd-run")
    if not sr:
        return "systemd-run not found"
    try:
        r = subprocess.run([sr, "--user", "--scope", "--quiet", "--collect", "-p", "TasksMax=512", "--", "true"],
                           capture_output=True, text=True, timeout=20)
    except Exception as e:
        return str(e)
    return None if r.returncode == 0 else (r.stderr.strip() or f"exit status {r.returncode}")


# --------------------------------------------------------------------------
# private X server
# --------------------------------------------------------------------------

def display_geometry(cfg):
    if cfg["resolution"] != "native":
        return cfg["resolution"]
    nat = native_resolution()
    if nat:
        return f"{nat[0]}x{nat[1]}"
    log("warning: could not detect the monitor size, using 1920x1080 (set a size in Proton Launch Settings)")
    return "1920x1080"


def start_display(cfg):
    """Returns (proc, display_number). The sandbox only ever sees this server's socket."""
    r, w = os.pipe()
    os.set_inheritable(w, True)
    geom = display_geometry(cfg)
    log(f"display size {geom} ({'native' if cfg['resolution'] == 'native' else 'set in settings'})")
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("Xwayland"):
        cmd = ["Xwayland", "-displayfd", str(w), "-geometry", geom, "-nolisten", "tcp",
               "-noreset", "-extension", "MIT-SHM"]
        if cfg["fullscreen"]:
            cmd.append("-fullscreen")
        else:
            try:                                         # a title bar on the private screen itself, so it can be moved
                if "-decorate" in subprocess.run(["Xwayland", "-help"], capture_output=True, text=True).stderr:
                    cmd.append("-decorate")
            except OSError:
                pass
    elif os.environ.get("DISPLAY") and shutil.which("Xephyr"):
        cmd = ["Xephyr", "-displayfd", str(w), "-screen", geom, "-nolisten", "tcp",
               "-noreset", "-extension", "MIT-SHM"]
    else:
        die("no way to give the game a private display (need Xwayland on a Wayland session, "
            "or Xephyr on X11). Sharing your real X server would let the game read and type "
            "into your other windows.")
    def die_with_parent():
        import ctypes
        ctypes.CDLL(None).prctl(1, signal.SIGTERM)          # PR_SET_PDEATHSIG
    proc = subprocess.Popen(cmd, pass_fds=[w], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            preexec_fn=die_with_parent)
    os.close(w)
    buf = b""
    deadline = time.time() + 15
    while b"\n" not in buf and time.time() < deadline:
        if select.select([r], [], [], 0.2)[0]:
            chunk = os.read(r, 32)
            if not chunk:
                break
            buf += chunk
        if proc.poll() is not None:
            break
    os.close(r)
    try:
        num = int(buf.split()[0])
    except (IndexError, ValueError):
        proc.kill()
        die("private X server failed to start")
    return proc, num


WM_CANDIDATES = [["openbox", "--sm-disable"], ["icewm"], ["fluxbox"], ["marco"], ["metacity"],
                 ["matchbox-window-manager", "-use_titlebar", "yes"], ["twm"]]


def find_wm(cfg):
    """argv of the window manager to run on the private display, or None."""
    want = str(cfg.get("window_manager", "auto")).strip()
    if want == "none":
        return None
    if want not in ("", "auto"):
        try:
            parts = shlex.split(want)
        except ValueError:
            return None
        return parts if parts and shutil.which(parts[0]) else None
    for c in WM_CANDIDATES:
        if shutil.which(c[0]):
            return c
    return None


def start_wm(cfg, dnum):
    """A window manager on the private display, started on the host side (it is not inside the sandbox).
    Without one, windows the program opens have no title bar and cannot be moved or closed."""
    argv = find_wm(cfg)
    if not argv:
        if str(cfg.get("window_manager", "auto")) != "none":
            log("warning: no window manager found for the private display, so windows inside the sandbox "
                "cannot be moved or closed. Install openbox (or icewm / fluxbox).")
        return None
    def die_with_parent():
        import ctypes
        ctypes.CDLL(None).prctl(1, signal.SIGTERM)
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(Path.home()), "DISPLAY": f":{dnum}",
           "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", ""), "LANG": os.environ.get("LANG", "C.UTF-8")}
    proc = subprocess.Popen(argv, env=env, cwd="/", stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, preexec_fn=die_with_parent)
    time.sleep(0.4)
    if proc.poll() is not None:
        log(f"warning: window manager {argv[0]} exited immediately; windows will have no borders")
        return None
    log(f"window manager: {argv[0]}")
    return proc


# --------------------------------------------------------------------------
# bwrap command
# --------------------------------------------------------------------------

def gpu_nodes():
    out = []
    for pat in ("/dev/dri", "/dev/nvidia*", "/dev/nvidia-caps", "/dev/ntsync"):
        out += [str(p) for p in Path("/").glob(pat.lstrip("/"))]
    return out


def build_bwrap(cfg, p):
    """p: dict with runner_dir, real_proton, prefix, folder, target, display, rt (runtime dir)."""
    a = [which("bwrap"), "--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
         "--unshare-cgroup-try", "--uid", str(UID), "--gid", str(GID), "--hostname", "sandbox",
         "--disable-userns", "--cap-drop", "ALL", "--new-session", "--die-with-parent",
         "--clearenv"]

    for d in ("/bin", "/sbin", "/lib", "/lib32", "/lib64"):
        if os.path.islink(d):
            a += ["--symlink", os.readlink(d), d]
        elif os.path.isdir(d):
            a += ["--ro-bind", d, d]
    a += ["--ro-bind", "/usr", "/usr"]

    for e in ("ld.so.cache", "ld.so.conf", "ld.so.conf.d", "fonts", "vulkan", "glvnd", "ssl",
              "ca-certificates", "pki", "localtime", "os-release", "alsa", "drirc", "drirc.d", "alternatives"):
        a += ["--ro-bind-try", f"/etc/{e}", f"/etc/{e}"]
    for name in ("passwd", "group", "nsswitch.conf", "resolv.conf", "hosts", "machine-id"):
        a += ["--ro-bind", f"{p['rt']}/etc/{name}", f"/etc/{name}"]

    a += ["--proc", "/proc", "--dev", "/dev", "--ro-bind", "/sys", "/sys"]
    for n in gpu_nodes():
        a += ["--dev-bind-try", n, n]
    pads = cfg["gamepads"]
    if pads["enabled"]:
        pairs, notes = proton_gamepads.resolve(pads["devices"], bool(pads["hidraw"]))
        for note in notes:
            log(f"gamepads: {note}")
        for src, dst in pairs:
            a += ["--dev-bind", str(src), str(dst)]
        if pairs:       # libudev (SDL, Wine) reads device properties from here
            a += ["--ro-bind-try", "/run/udev", "/run/udev"]

    home = "/home/sandbox"
    a += ["--size", str(512 << 20), "--tmpfs", home,
          "--size", str(2 << 30), "--tmpfs", "/tmp",
          "--size", str(64 << 20), "--perms", "0700", "--tmpfs", f"/run/user/{UID}"]
    a += ["--dir", "/tmp/steam-stub"]

    # The runner is never writable on the host. Proton still wants to write lock files into its own
    # directory, so it gets a RAM-backed overlay (see setup_overlays); on failure it falls back to read-only.
    if p.get("runner_merged"):
        a += ["--bind", p["runner_merged"], p["runner_dir"]]
    elif p.get("runner_dir"):
        a += ["--ro-bind", p["runner_dir"], p["runner_dir"]]
    a += ["--bind", p["prefix"], p["prefix"]]
    if p["file_only"]:        # broad folder (Downloads, home...): expose the exe alone, never the folder
        a += ["--ro-bind", p["target"], p["target"]]
    elif cfg["game_dir"] == "rw":
        a += ["--bind", p["folder"], p["folder"]]
    elif cfg["game_dir"] == "divert":
        a += ["--bind", p["folder_merged"], p["folder"]]
    else:
        a += ["--ro-bind", p["folder"], p["folder"]]
    for extra in p.get("extra_ro", []):         # mapped drives / ISO images from the profile (read-only)
        a += ["--ro-bind-try", extra, extra]
    sock = f"/tmp/.X11-unix/X{p['display']}"
    a += ["--bind", sock, sock]
    if cfg["audio"]:
        pulse = f"{os.environ.get('XDG_RUNTIME_DIR', f'/run/user/{UID}')}/pulse/native"
        a += ["--bind-try", pulse, f"/run/user/{UID}/pulse/native"]

    env = {
        "PATH": "/usr/local/bin:/usr/bin", "HOME": home, "USER": "sandbox", "LOGNAME": "sandbox",
        "XDG_RUNTIME_DIR": f"/run/user/{UID}", "DISPLAY": f":{p['display']}",
        "XDG_CONFIG_HOME": f"{home}/.config", "XDG_CACHE_HOME": f"{home}/.cache",
        "XDG_DATA_HOME": f"{home}/.local/share",
        "STEAM_COMPAT_CLIENT_INSTALL_PATH": "/tmp/steam-stub",
        "STEAM_COMPAT_DATA_PATH": p["prefix"], "WINEPREFIX": p["prefix"],
    }
    if cfg["audio"]:
        env["PULSE_SERVER"] = f"unix:/run/user/{UID}/pulse/native"
    for k, v in passthrough_env().items():
        env.setdefault(k, v)
    env.update(p.get("extra_env", {}))        # variables the user set in the profile (trusted, not from the program)
    for k, v in env.items():
        a += ["--setenv", k, v]

    a += ["--remount-ro", "/", "--chdir", p["folder"], "--seccomp", str(p["seccomp_fd"]), "--",
          *p["cmd"]]
    return a


def write_etc(rt):
    d = Path(rt) / "etc"
    d.mkdir(parents=True)
    (d / "passwd").write_text(f"sandbox:x:{UID}:{GID}:sandbox:/home/sandbox:/bin/sh\n")
    (d / "group").write_text(f"sandbox:x:{GID}:\n")
    (d / "nsswitch.conf").write_text("passwd: files\ngroup: files\nhosts: files dns\n")
    (d / "resolv.conf").write_text("nameserver 127.0.0.1\n")
    (d / "hosts").write_text("127.0.0.1 localhost sandbox\n")
    # random per-run id: stops GLib/DBus/Firefox complaining, and does not leak the host's real machine-id
    (d / "machine-id").write_text(os.urandom(16).hex() + "\n")


# --------------------------------------------------------------------------
# network namespace init (runs as root-in-userns, then execs bwrap as a child)
# --------------------------------------------------------------------------

def nft_rules(mode):
    if mode == "gated":
        return """
table ip pgate {
  chain nat_out { type nat hook output priority -100; policy accept;
    ip daddr 127.0.0.0/8 return
    meta l4proto tcp redirect to :15001
    meta l4proto udp udp dport 53 redirect to :53
  }
  chain flt_out { type filter hook output priority 0; policy drop;
    ct state established,related accept
    ip daddr 127.0.0.0/8 accept
  }
}
table ip6 pgate6 {
  chain out { type filter hook output priority 0; policy drop;
    ip6 daddr ::1 accept
  }
}
"""
    return """
table ip pgate {
  chain flt_out { type filter hook output priority 0; policy drop;
    ip daddr 127.0.0.0/8 accept
    meta l4proto tcp reject with tcp reset
  }
}
table ip6 pgate6 {
  chain out { type filter hook output priority 0; policy drop;
    ip6 daddr ::1 accept
  }
}
"""


def _mount(src, target, fstype, flags, data):
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    libc.mount.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_ulong, ctypes.c_char_p]
    if libc.mount(src.encode(), str(target).encode(), fstype.encode(), flags, data.encode()) != 0:
        e = ctypes.get_errno()
        raise OSError(e, os.strerror(e), str(target))


def setup_overlays(cfg):
    """Mount overlays (inside the init's private user+mount namespace) and point bwrap at them.
    Writes go to the upper dir; the lower (host) directory is never modified or copied.
    If an overlay can't be mounted the path is bound read-only instead (fail closed for the host)."""
    bw = cfg["bwrap"]
    for ov in cfg.get("overlays", []):
        try:
            for ch in ",:":
                if ch in ov["lower"]:
                    raise OSError(22, f"'{ch}' in the path can't be used in overlay options", ov["lower"])
            if ov.get("tmpfs"):
                mp, mb = ov["tmpfs"]
                _mount("tmpfs", mp, "tmpfs", 6, f"size={mb}m,mode=0700")       # MS_NOSUID|MS_NODEV
            for d in (ov["upper"], ov["work"], ov["merged"]):
                os.makedirs(d, exist_ok=True)
            _mount("overlay", ov["merged"], "overlay", 6,
                   f"lowerdir={ov['lower']},upperdir={ov['upper']},workdir={ov['work']},userxattr")
        except OSError as e:
            log(f"warning: could not overlay {ov['lower']} ({e}); mounting it read-only instead")
            for i in range(len(bw) - 2):
                if bw[i] == "--bind" and bw[i + 1] == ov["merged"]:
                    bw[i], bw[i + 1] = "--ro-bind", ov["lower"]


def overlay_selftest():
    d = Path(tempfile.mkdtemp(prefix="sbx-ov-"))
    try:
        _mount("tmpfs", d, "tmpfs", 6, "size=8m")
        for n in ("low", "u", "w", "m"):
            (d / n).mkdir()
        _mount("overlay", d / "m", "overlay", 6, f"lowerdir={d}/low,upperdir={d}/u,workdir={d}/w,userxattr")
        (d / "m" / "probe").write_text("x")
        return 0
    except OSError as e:
        print(e)
        return 1
    finally:
        shutil.rmtree(d, ignore_errors=True)


def netns_init(cfg_path):
    import ctypes
    ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL)        # PR_SET_PDEATHSIG
    cfg = json.loads(Path(cfg_path).read_text())
    if limit_properties(cfg["limits"]):
        problems = verify_limits(cfg["limits"], own_cgroup_dir(), mem_total())
        if problems:
            die("resource limits are not being enforced (" + "; ".join(problems) + "). " + DELEGATE_HINT)
        log("limits enforced: " + ", ".join(limit_properties(cfg["limits"])))
    cmds = [[cfg["ip"], "link", "set", "lo", "up"]]
    if cfg["network"] == "gated":      # off mode: no route at all, so connect() fails instantly
        cmds.append([cfg["ip"], "route", "add", "local", "default", "dev", "lo"])
    for cmd in cmds:
        subprocess.run(cmd, check=True)
    r = subprocess.run([cfg["nft"], "-f", "-"], input=nft_rules(cfg["network"]), text=True, capture_output=True)
    if r.returncode:
        die(f"could not install firewall rules: {r.stderr.strip()}")
    if cfg["network"] == "gated":
        import proton_netgate
        proton_netgate.Forwarder(cfg["broker_sock"], "gated", log).start()
    setup_overlays(cfg)
    child = subprocess.Popen(cfg["bwrap"], pass_fds=[cfg["seccomp_fd"]], env=cfg["env"])
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, lambda *_: child.terminate())
    sys.exit(child.wait())


# --------------------------------------------------------------------------
# run
# --------------------------------------------------------------------------

def run(target):
    cfg = load_cfg()
    missing = preflight()
    if missing:
        die(f"missing: {', '.join(missing)} (pacman -S bubblewrap nftables iproute2 util-linux)")
    real_proton = os.environ.get("PROTON_REAL")
    if not real_proton or not os.path.isfile(real_proton):
        die("PROTON_REAL is not set to a Proton runner; start this through proton-launch.sh --sandbox")
    real_proton = os.path.realpath(real_proton)
    exe = os.path.realpath(target)
    if not os.path.isfile(exe):
        die(f"target not found: {target}")

    try:
        limits = effective_limits(cfg, exe)
    except (ValueError, TypeError) as e:
        die(f"invalid resource limit: {e}")
    props = limit_properties(limits)
    if props:
        err = scope_probe()
        if err:
            die(f"resource limits are configured but a limited scope can't be created ({err}). "
                "Fix systemd --user, or turn the limits off in Proton Launch Settings.")

    prefix = os.path.realpath(os.environ.get("WINEPREFIX", ""))
    if not os.environ.get("WINEPREFIX") or not prefix.startswith(str(HOME)):
        die("sandbox needs its own WINEPREFIX; start this through proton-launch.sh --sandbox")
    os.makedirs(prefix, exist_ok=True)

    folder = os.path.dirname(exe)
    inner_target = exe
    file_only = is_broad(folder)
    if file_only:
        log(f"{folder} is too broad to expose; only the executable itself is mounted (read-only, not copied)")

    if not os.environ.get("WAYLAND_DISPLAY") and not os.environ.get("DISPLAY") and cfg["network"] == "gated":
        log("warning: no GUI session visible, network prompts cannot be shown (everything will be denied)")

    base = Path(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir())
    for stale in base.glob("proton-sandbox-*"):          # leftovers from a hard-killed run
        try:
            os.kill(int(stale.name.rsplit("-", 1)[1]), 0)
        except ProcessLookupError:
            shutil.rmtree(stale, ignore_errors=True)
        except (ValueError, PermissionError):
            pass
    rt = base / f"proton-sandbox-{os.getpid()}"
    rt.mkdir(mode=0o700)
    xproc = init = wmproc = None
    try:
        write_etc(rt)
        xproc, dnum = start_display(cfg)
        wmproc = start_wm(cfg, dnum)
        log(f"private display :{dnum}, network={cfg['network']}, "
            f"folder={folder} ({cfg['game_dir']}), prefix={prefix}")

        bpf = build_seccomp() if os.uname().machine == "x86_64" else None
        if bpf is None:
            log("warning: seccomp filter is x86_64-only; relying on namespaces only")
            bpf = struct.pack("HBBI", 0x06, 0, 0, RET_ALLOW)
        fd = os.memfd_create("seccomp")
        os.write(fd, bpf)
        os.lseek(fd, 0, 0)
        os.set_inheritable(fd, True)

        try:
            launch = json.loads(os.environ.get("PROTON_LAUNCH") or "{}")
            extra_ro = [str(x) for x in json.loads(os.environ.get("PROTON_EXTRA_RO") or "[]")]
            extra_env = {str(k): str(v) for k, v in json.loads(os.environ.get("PROTON_PROFILE_ENV") or "{}").items()}
        except (ValueError, AttributeError):
            launch, extra_ro, extra_env = {}, [], {}
        engine = launch.get("engine", "proton")
        cmd_inner = [str(x) for x in launch.get("wrap", [])] + [real_proton] \
            + [str(x) for x in launch.get("args", ["run", inner_target])]
        overlays, runner_dir, runner_merged = [], None, ""
        if engine == "proton":      # Proton writes a lock file into its own folder: give it a RAM overlay
            runner_dir = os.path.dirname(real_proton)
            ovr = rt / "ov-runner"
            ovr.mkdir()
            runner_merged = str(ovr / "merged")
            overlays.append({"lower": runner_dir, "tmpfs": [str(ovr), cfg["runner_scratch_mb"]],
                             "upper": str(ovr / "u"), "work": str(ovr / "w"), "merged": runner_merged})
        elif not real_proton.startswith("/usr/"):
            runner_dir = os.path.dirname(os.path.dirname(real_proton))      # a Wine build: .../bin/wine
        for sub in ("dxvk", "vkd3d", "mesa", "gl"):                     # persistent shader caches live in the prefix
            try:
                (Path(prefix) / "shader-cache" / sub).mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
        pol = dict(runner_dir=runner_dir, real_proton=real_proton, prefix=prefix,
                   folder=folder, target=inner_target, display=dnum, rt=str(rt), seccomp_fd=fd,
                   runner_merged=runner_merged, file_only=file_only, folder_merged="",
                   cmd=cmd_inner, extra_ro=extra_ro, extra_env=extra_env)
        log(f"engine={engine}" + (f", {os.environ['PROTON_PROFILE_SUMMARY']}" if os.environ.get("PROTON_PROFILE_SUMMARY") else ""))
        if cfg["game_dir"] == "divert" and not file_only:
            store = SANDBOX_HOME / hashlib.md5(folder.encode()).hexdigest()[:8] / "folder"
            for d in ("upper", "work"):
                (store / d).mkdir(parents=True, exist_ok=True)
            ovg = rt / "ov-game" / "merged"
            ovg.mkdir(parents=True)
            overlays.append({"lower": folder, "tmpfs": None, "upper": str(store / "upper"),
                             "work": str(store / "work"), "merged": str(ovg)})
            pol["folder_merged"] = str(ovg)
            log(f"writes to {folder} are diverted into {store} (delete it to reset)")
        sock = str(rt / "broker.sock")
        if cfg["network"] == "gated":
            import proton_netgate
            prompt = [os.environ["PROTON_SANDBOX_PROMPT"]] if os.environ.get("PROTON_SANDBOX_PROMPT") \
                else [sys.executable, str(HERE / "proton_netprompt.py")]
            proton_netgate.Broker(exe, sock, lambda m: log(m), prompt).start()

        icfg = {"network": cfg["network"], "broker_sock": sock, "seccomp_fd": fd,
                "bwrap": build_bwrap(cfg, pol), "overlays": overlays, "ip": which("ip"), "nft": which("nft"), "limits": limits,
                "env": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}}
        (rt / "init.json").write_text(json.dumps(icfg))
        os.chmod(rt / "init.json", 0o600)

        cmd = [which("unshare"), "--user", "--map-root-user", "--mount", "--net", sys.executable,
               str(Path(__file__).resolve()), "_netns-init", str(rt / "init.json")]
        if props:       # everything below (init, forwarder, bwrap, game) lands in one limited cgroup
            cmd = [which("systemd-run"), "--user", "--scope", "--quiet", "--collect",
                   f"--description=proton sandbox: {os.path.basename(exe)}"] \
                + [x for pr in props for x in ("-p", pr)] + ["--"] + cmd
            log("limits: " + ", ".join(props))
        init = subprocess.Popen(cmd, pass_fds=[fd], cwd=folder)
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(s, lambda *_: init.terminate())
        code = init.wait()
        log(f"sandbox exited with {code}")
        return code
    finally:
        if init and init.poll() is None:
            init.kill()
        if wmproc:
            wmproc.terminate()
        if xproc:
            xproc.terminate()
        shutil.rmtree(rt, ignore_errors=True)


def check(quick=False):
    ok = True
    for t in ("bwrap", "unshare", "nft", "ip", "Xwayland", "Xephyr"):
        p = which(t)
        need = t in ("bwrap", "unshare", "nft", "ip")
        print(f"{t:9} {p or ('MISSING' + (' (required)' if need else ' (one of Xwayland/Xephyr needed)'))}")
        ok &= bool(p) or not need
    wm = find_wm(DEFAULTS)
    print(f"{'window mgr':10}", wm[0] if wm else "MISSING (optional): windows inside the sandbox will have no title bars. Install openbox, icewm or fluxbox.")
    if not (which("Xwayland") or which("Xephyr")):
        print("display    MISSING: need Xwayland (Wayland session) or Xephyr (X11 session)")
        ok = False
    r = subprocess.run([which("unshare") or "unshare", "--user", "--map-root-user", "--net", "true"], capture_output=True)
    print("userns    ", "ok" if r.returncode == 0 else f"BLOCKED: {r.stderr.decode().strip()}")
    ok &= r.returncode == 0
    r = subprocess.run([which("unshare") or "unshare", "--user", "--map-root-user", "--mount",
                        sys.executable, str(Path(__file__).resolve()), "_overlay-test"], capture_output=True, text=True)
    print("overlayfs ", "ok" if r.returncode == 0 else
          "unavailable (" + (r.stdout.strip() or r.stderr.strip()) + "): the Proton runner and diverted game "
          "folders fall back to read-only; Proton versions that write a lock file into their own folder will fail")
    print("seccomp   ", "x86_64 filter" if os.uname().machine == "x86_64" else "unsupported arch (namespaces only)")
    if not quick:
        test = {"memory": "64M", "no_swap": True, "cpu": 50, "tasks": 64}
        sr = which("systemd-run")
        if not sr:
            print("limits     systemd-run MISSING (resource limits cannot be enforced)")
            lim_ok = False
        else:
            r = subprocess.run([sr, "--user", "--scope", "--quiet", "--collect"]
                               + [x for pr in limit_properties(test) for x in ("-p", pr)]
                               + ["--", sys.executable, str(Path(__file__).resolve()), "_verify-limits", json.dumps(test)],
                               capture_output=True, text=True, timeout=30)
            lim_ok = r.returncode == 0
            print("limits    ", "memory, swap, cpu, tasks all enforceable" if lim_ok
                  else "NOT enforceable: " + (r.stdout.strip() or r.stderr.strip()).replace("\n", "; ") + "\n           "
                  + (BUS_HINT if "bus" in (r.stdout + r.stderr).lower() else DELEGATE_HINT))
        try:
            active = bool(limit_properties(effective_limits(load_cfg(), "")))
        except (ValueError, TypeError):
            active = True
        ok &= lim_ok or not active
    return 0 if ok else 1


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "run":
        sys.exit(run(sys.argv[2]))
    if sys.argv[1:2] == ["check"] and len(sys.argv) <= 3:
        sys.exit(check(quick=sys.argv[2:] == ["--quick"]))
    if len(sys.argv) == 3 and sys.argv[1] == "_verify-limits":
        problems = verify_limits(json.loads(sys.argv[2]), own_cgroup_dir(), mem_total())
        print("\n".join(problems) or "ok")
        sys.exit(1 if problems else 0)
    if sys.argv[1:2] == ["_overlay-test"]:
        sys.exit(overlay_selftest())
    if len(sys.argv) == 3 and sys.argv[1] == "_netns-init":
        netns_init(sys.argv[2])
    print(__doc__)
    sys.exit(2)
