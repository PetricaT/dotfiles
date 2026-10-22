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
  proton_sandbox.py check          report missing dependencies
"""
import hashlib
import json
import os
import select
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

HOME = Path.home()
UID, GID = os.getuid(), os.getgid()
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config")) / "proton-launch"
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", HOME / ".local/state")) / "proton-launch"
SANDBOX_HOME = Path(os.environ.get("XDG_DATA_HOME", HOME / ".local/share")) / "proton-sandboxes"

DEFAULTS = {
    "network": "gated",      # gated | off
    "audio": True,           # exposes the PulseAudio/PipeWire-pulse socket (can also record the mic)
    "game_dir": "rw",        # rw | ro   (the exe's own folder)
    "display": "1920x1080",  # size of the private X server window
    "fullscreen": False,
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
    sys.exit(125)


def load_cfg():
    cfg = dict(DEFAULTS)
    try:
        cfg.update(json.loads((CONFIG_DIR / "sandbox.json").read_text()))
    except (OSError, ValueError):
        pass
    if cfg["network"] not in ("gated", "off"):
        cfg["network"] = "gated"
    if cfg["game_dir"] not in ("rw", "ro"):
        cfg["game_dir"] = "rw"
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
                "WINE", "MANGOHUD", "__GL_", "__NV_", "__VK_", "MESA_", "RADV_", "SDL_", "STEAM_COMPAT_DATA")):
            keep[k] = v
    return keep


# --------------------------------------------------------------------------
# private X server
# --------------------------------------------------------------------------

def start_display(cfg):
    """Returns (proc, display_number). The sandbox only ever sees this server's socket."""
    r, w = os.pipe()
    os.set_inheritable(w, True)
    geom = cfg["display"]
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("Xwayland"):
        cmd = ["Xwayland", "-displayfd", str(w), "-geometry", geom, "-nolisten", "tcp",
               "-noreset", "-extension", "MIT-SHM"]
        if cfg["fullscreen"]:
            cmd.append("-fullscreen")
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
    for name in ("passwd", "group", "nsswitch.conf", "resolv.conf", "hosts"):
        a += ["--ro-bind", f"{p['rt']}/etc/{name}", f"/etc/{name}"]

    a += ["--proc", "/proc", "--dev", "/dev", "--ro-bind", "/sys", "/sys"]
    for n in gpu_nodes():
        a += ["--dev-bind-try", n, n]

    home = "/home/sandbox"
    a += ["--size", str(512 << 20), "--tmpfs", home,
          "--size", str(2 << 30), "--tmpfs", "/tmp",
          "--size", str(64 << 20), "--perms", "0700", "--tmpfs", f"/run/user/{UID}"]
    a += ["--dir", "/tmp/steam-stub"]

    a += ["--ro-bind", p["runner_dir"], p["runner_dir"]]
    a += ["--bind", p["prefix"], p["prefix"]]
    a += ["--bind" if cfg["game_dir"] == "rw" else "--ro-bind", p["folder"], p["folder"]]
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
    for k, v in env.items():
        a += ["--setenv", k, v]

    a += ["--remount-ro", "/", "--chdir", p["folder"], "--seccomp", str(p["seccomp_fd"]), "--",
          p["real_proton"], "run", p["target"]]
    return a


def write_etc(rt):
    d = Path(rt) / "etc"
    d.mkdir(parents=True)
    (d / "passwd").write_text(f"sandbox:x:{UID}:{GID}:sandbox:/home/sandbox:/bin/sh\n")
    (d / "group").write_text(f"sandbox:x:{GID}:\n")
    (d / "nsswitch.conf").write_text("passwd: files\ngroup: files\nhosts: files dns\n")
    (d / "resolv.conf").write_text("nameserver 127.0.0.1\n")
    (d / "hosts").write_text("127.0.0.1 localhost sandbox\n")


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


def netns_init(cfg_path):
    import ctypes
    ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL)        # PR_SET_PDEATHSIG
    cfg = json.loads(Path(cfg_path).read_text())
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

    prefix = os.path.realpath(os.environ.get("WINEPREFIX", ""))
    if not os.environ.get("WINEPREFIX") or not prefix.startswith(str(HOME)):
        die("sandbox needs its own WINEPREFIX; start this through proton-launch.sh --sandbox")
    os.makedirs(prefix, exist_ok=True)

    folder = os.path.dirname(exe)
    inner_target = exe
    if is_broad(folder):
        work = SANDBOX_HOME / hashlib.md5(exe.encode()).hexdigest()[:8] / "work"
        work.mkdir(parents=True, exist_ok=True)
        shutil.copy2(exe, work / os.path.basename(exe))
        folder, inner_target = str(work), str(work / os.path.basename(exe))
        log(f"{os.path.dirname(exe)} is too broad to expose; running a copy of the exe in {work}")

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
    xproc = init = None
    try:
        write_etc(rt)
        xproc, dnum = start_display(cfg)
        log(f"private display :{dnum} ({cfg['display']}), network={cfg['network']}, "
            f"folder={folder} ({cfg['game_dir']}), prefix={prefix}")

        bpf = build_seccomp() if os.uname().machine == "x86_64" else None
        if bpf is None:
            log("warning: seccomp filter is x86_64-only; relying on namespaces only")
            bpf = struct.pack("HBBI", 0x06, 0, 0, RET_ALLOW)
        fd = os.memfd_create("seccomp")
        os.write(fd, bpf)
        os.lseek(fd, 0, 0)
        os.set_inheritable(fd, True)

        pol = dict(runner_dir=os.path.dirname(real_proton), real_proton=real_proton, prefix=prefix,
                   folder=folder, target=inner_target, display=dnum, rt=str(rt), seccomp_fd=fd)
        sock = str(rt / "broker.sock")
        if cfg["network"] == "gated":
            import proton_netgate
            prompt = [os.environ["PROTON_SANDBOX_PROMPT"]] if os.environ.get("PROTON_SANDBOX_PROMPT") \
                else [sys.executable, str(HERE / "proton_netprompt.py")]
            proton_netgate.Broker(exe, sock, lambda m: log(m), prompt).start()

        icfg = {"network": cfg["network"], "broker_sock": sock, "seccomp_fd": fd,
                "bwrap": build_bwrap(cfg, pol), "ip": which("ip"), "nft": which("nft"),
                "env": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}}
        (rt / "init.json").write_text(json.dumps(icfg))
        os.chmod(rt / "init.json", 0o600)

        init = subprocess.Popen(
            [which("unshare"), "--user", "--map-root-user", "--net", sys.executable, str(Path(__file__).resolve()),
             "_netns-init", str(rt / "init.json")],
            pass_fds=[fd], cwd=folder)
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(s, lambda *_: init.terminate())
        code = init.wait()
        log(f"sandbox exited with {code}")
        return code
    finally:
        if init and init.poll() is None:
            init.kill()
        if xproc:
            xproc.terminate()
        shutil.rmtree(rt, ignore_errors=True)


def check():
    ok = True
    for t in ("bwrap", "unshare", "nft", "ip", "Xwayland", "Xephyr"):
        p = which(t)
        need = t in ("bwrap", "unshare", "nft", "ip")
        print(f"{t:9} {p or ('MISSING' + (' (required)' if need else ' (one of Xwayland/Xephyr needed)'))}")
        ok &= bool(p) or not need
    if not (which("Xwayland") or which("Xephyr")):
        print("display    MISSING: need Xwayland (Wayland session) or Xephyr (X11 session)")
        ok = False
    r = subprocess.run([which("unshare") or "unshare", "--user", "--map-root-user", "--net", "true"], capture_output=True)
    print("userns    ", "ok" if r.returncode == 0 else f"BLOCKED: {r.stderr.decode().strip()}")
    ok &= r.returncode == 0
    print("seccomp   ", "x86_64 filter" if os.uname().machine == "x86_64" else "unsupported arch (namespaces only)")
    return 0 if ok else 1


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "run":
        sys.exit(run(sys.argv[2]))
    if len(sys.argv) == 2 and sys.argv[1] == "check":
        sys.exit(check())
    if len(sys.argv) == 3 and sys.argv[1] == "_netns-init":
        netns_init(sys.argv[2])
    print(__doc__)
    sys.exit(2)
