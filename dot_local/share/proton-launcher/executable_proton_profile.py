#!/usr/bin/env python3
"""
Launch profiles for proton-launch.sh. No Qt, stdlib only.

A profile is a flat dict (see DEFAULTS). ~/.config/proton-launch/profiles.json holds
  {"defaults": {...}, "programs": {"/real/path/game.exe": {...only what differs...}}, "library": [...]}

CLI (used by proton-launch.sh):
  proton_profile.py env EXE [--sandbox]   print shell code to `eval` (exports, maybe PROTON=/WINEPREFIX=)
  proton_profile.py kind EXE              pe64 | pe32 | win16 | dos | unknown
  proton_profile.py scan LOGFILE          print hints for common failures found in a log
"""
import hashlib
import json
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

HOME = Path.home()
CONF = Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config")) / "proton-launch"
STATE = Path(os.environ.get("XDG_STATE_HOME", HOME / ".local/state")) / "proton-launch"
CACHE = Path(os.environ.get("XDG_CACHE_HOME", HOME / ".cache")) / "proton-launch"
PROFILES = CONF / "profiles.json"
PREFIXES_BASE = HOME / ".local/share/proton-prefixes"

ENUMS = {
    "engine": ("proton", "wine"),
    "renderer": ("dxvk", "wined3d"),
    "sync": ("default", "no_fsync", "no_esync_fsync", "ntsync"),
    "gpu": ("auto", "integrated", "discrete", "name"),
    "wine_arch": ("win64", "win32"),
    "dos_mode": ("ask", "dosbox", "wine"),
    "wine_debug": ("default", "errors", "dlls", "seh", "custom"),
    "dxvk_log": ("default", "none", "error", "warn", "info", "debug"),
    "gs_filter": ("none", "fsr", "nis", "linear", "nearest", "pixel"),
    "gs_scaler": ("auto", "integer", "fit", "stretch"),
}

DEFAULTS = {
    # compatibility
    "engine": "proton", "runner": "", "wine_bin": "", "wine_arch": "win64", "prefix": "",
    "locale": "", "virtual_desktop": False, "vd_size": "native",
    "dos_mode": "ask", "drives": [], "dll_overrides": [], "env": {}, "wrapper": "",
    "large_address_aware": False,
    # graphics
    "renderer": "dxvk", "no_d3d11": False, "no_d3d12": False, "sync": "default",
    "nvapi": False, "gpu": "auto", "gpu_name": "", "wayland": False, "hdr": False,
    "shader_cache": True,
    # performance
    "fps_limit": 0, "mangohud": False, "mangohud_config": "", "gamemode": False,
    "cpu_affinity": "", "audio_latency_ms": 0,
    "gamescope": False, "gs_game_size": "", "gs_out_size": "", "gs_filter": "none",
    "gs_scaler": "auto", "gs_fullscreen": True, "gs_vrr": False, "gs_fps": 0, "gs_extra": "",
    # diagnostics
    "proton_log": False, "wine_debug": "default", "wine_debug_custom": "",
    "dxvk_log": "default", "dxvk_hud": "",
}

PRESETS = {
    "Default": ("Proton defaults. Nothing special.", {}),
    "Modern (D3D11 / D3D12 / Vulkan)": (
        "Current games. DXVK and VKD3D-Proton, shader cache on.", {"renderer": "dxvk"}),
    "DirectX 8 / 9 era (2001-2012)": (
        "Older 32-bit games. Large-address-aware helps those that run out of memory.",
        {"renderer": "dxvk", "large_address_aware": True}),
    "DirectDraw / Direct3D 7 and older": (
        "Pre-2002 games. WineD3D, a 4:3 virtual desktop (so they cannot mess with your screen "
        "mode) and a 60 fps cap for games that tie physics to frame rate.",
        {"renderer": "wined3d", "virtual_desktop": True, "vd_size": "1280x960", "fps_limit": 60}),
    "Japanese game / visual novel": (
        "Runs with a Japanese locale. Needs the ja_JP.UTF-8 locale installed on your system.",
        {"locale": "ja_JP.UTF-8"}),
    "Troubleshooting": (
        "WineD3D, no esync/fsync, and logs written so the crash helper can read them.",
        {"renderer": "wined3d", "sync": "no_esync_fsync", "proton_log": True, "wine_debug": "errors"}),
}

WINE_DEBUG = {"errors": "err+all,fixme-all", "dlls": "+loaddll,err+all", "seh": "+seh,+tid,err+all"}
LETTER_RE = re.compile(r"^[D-Yd-y]$")
SIZE_RE = re.compile(r"^\d{3,5}x\d{3,5}$")
ENVNAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
AFFINITY_RE = re.compile(r"^\d+(-\d+)?(,\d+(-\d+)?)*$")


# --------------------------------------------------------------------------
# store
# --------------------------------------------------------------------------

def sanitize(d):
    """Keep only known keys, coerce types, drop invalid enum values."""
    out = {}
    for k, v in (d.items() if isinstance(d, dict) else []):
        if k not in DEFAULTS:
            continue
        base = DEFAULTS[k]
        try:
            if isinstance(base, bool):
                v = bool(v)
            elif isinstance(base, int):
                v = max(0, int(v))
            elif isinstance(base, str):
                v = str(v)
            elif isinstance(base, list):
                if not isinstance(v, list):
                    continue
                v = list(v)
            elif isinstance(base, dict):
                if not isinstance(v, dict):
                    continue
                v = {str(a): str(b) for a, b in v.items()}
        except (TypeError, ValueError):
            continue
        if k in ENUMS and v not in ENUMS[k]:
            continue
        out[k] = v
    return out


def load_store():
    try:
        d = json.loads(PROFILES.read_text())
    except (OSError, ValueError):
        d = {}
    if not isinstance(d, dict):
        d = {}
    d["defaults"] = d["defaults"] if isinstance(d.get("defaults"), dict) else {}
    d["programs"] = d["programs"] if isinstance(d.get("programs"), dict) else {}
    d["library"] = d["library"] if isinstance(d.get("library"), list) else []
    d["recent"] = [e for e in d["recent"] if isinstance(e, str)] if isinstance(d.get("recent"), list) else []
    return d


def save_store(d):
    PROFILES.parent.mkdir(parents=True, exist_ok=True)
    tmp = PROFILES.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=2, sort_keys=True))
    tmp.replace(PROFILES)


def defaults_profile(store=None):
    store = store or load_store()
    p = deepcopy(DEFAULTS)
    p.update(sanitize(store["defaults"]))
    return p


def effective(exe=None, store=None):
    store = store or load_store()
    p = defaults_profile(store)
    if exe:
        p.update(sanitize(store["programs"].get(os.path.realpath(exe), {})))
    return p


def diff(profile, base):
    """Only the keys of `profile` that differ from `base` (what a per-program entry stores)."""
    return {k: v for k, v in profile.items() if k in DEFAULTS and v != base.get(k)}


# --------------------------------------------------------------------------
# host probing
# --------------------------------------------------------------------------

def which(tool):
    return shutil.which(tool, path=os.environ.get("PATH", "") + ":/usr/sbin:/sbin:/usr/bin")


def native_resolution():
    """Pixel size of the largest connected monitor, or None. Tries KDE, wlroots, then xrandr."""
    def out(cmd):
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            return ""
    sizes = []
    if which("kscreen-doctor"):
        try:
            for o in json.loads(out([which("kscreen-doctor"), "-j"]) or "{}").get("outputs", []):
                cur = next((m for m in o.get("modes", []) if m.get("id") == o.get("currentModeId")), None)
                if o.get("enabled") and cur:
                    sizes.append((int(cur["size"]["width"]), int(cur["size"]["height"])))
        except (ValueError, KeyError, TypeError, AttributeError):
            sizes = []
    if not sizes and which("wlr-randr"):
        try:
            for o in json.loads(out([which("wlr-randr"), "--json"]) or "[]"):
                cur = next((m for m in o.get("modes", []) if m.get("current")), None)
                if o.get("enabled") and cur:
                    sizes.append((int(cur["width"]), int(cur["height"])))
        except (ValueError, KeyError, TypeError, AttributeError):
            sizes = []
    if not sizes and which("xrandr"):
        sizes = [(int(w), int(h)) for w, h in
                 re.findall(r" connected(?: primary)? (\d+)x(\d+)\+", out([which("xrandr"), "--query"]))]
    return max(sizes, key=lambda z: z[0] * z[1]) if sizes else None


def locale_installed(name):
    try:
        have = subprocess.run(["locale", "-a"], capture_output=True, text=True, timeout=5).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return True                      # can't tell, don't nag
    norm = lambda s: s.lower().replace("utf-8", "utf8")
    return norm(name) in {norm(h) for h in have}


def dosbox_binary():
    for name in ("dosbox-x", "dosbox-staging", "dosbox"):
        if which(name):
            return which(name)
    return None


# --------------------------------------------------------------------------
# executable kind
# --------------------------------------------------------------------------

def exe_kind(path):
    """pe64 | pe32 | win16 | dos | unknown, from the file's headers."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            head = f.read(64)
            if head[:2] not in (b"MZ", b"ZM"):
                return "dos" if str(path).lower().endswith(".com") else "unknown"
            if len(head) < 0x40:
                return "dos"
            off = struct.unpack_from("<I", head, 0x3C)[0]
            if off < 0x40 or off + 6 > size:
                return "dos"
            f.seek(off)
            sig = f.read(6)
    except OSError:
        return "unknown"
    if sig[:4] == b"PE\0\0":
        return "pe64" if struct.unpack_from("<H", sig, 4)[0] in (0x8664, 0xAA64) else "pe32"
    if sig[:2] == b"NE":
        return "win16"
    if sig[:2] in (b"LE", b"LX"):
        return "dos"                     # DOS-extender programs (DOS/4GW and friends)
    return "unknown"


def ask_dos(exe, engine_has_dosbox):
    """Returns 'dosbox' | 'wine' | None (cancelled)."""
    msg = f"{os.path.basename(exe)} looks like a DOS program.\nRun it in DOSBox (recommended) or in Wine?"
    if which("kdialog"):
        r = subprocess.run([which("kdialog"), "--title", "Proton Launch", "--yes-label", "DOSBox",
                            "--no-label", "Wine", "--yesnocancel", msg]).returncode
        return {0: "dosbox", 1: "wine"}.get(r)
    if which("zenity"):
        r = subprocess.run([which("zenity"), "--question", "--title", "Proton Launch", "--text", msg,
                            "--ok-label", "DOSBox", "--cancel-label", "Wine"]).returncode
        return "dosbox" if r == 0 else "wine"
    return "dosbox" if engine_has_dosbox else "wine"


# --------------------------------------------------------------------------
# dll override strings
# --------------------------------------------------------------------------

def parse_overrides(s):
    """'a,b=n,b;c=' -> ordered {name: flags}"""
    out = {}
    for part in [x for x in (s or "").split(";") if x.strip()]:
        names, _, flags = part.partition("=")
        for n in names.split(","):
            if n.strip():
                out[n.strip()] = flags.strip()
    return out


def merge_overrides(base, extra_entries):
    d = parse_overrides(base)
    for e in extra_entries:
        d.update(parse_overrides(e))
    # re-group names that share flags to keep the string short
    groups = {}
    for n, f in d.items():
        groups.setdefault(f, []).append(n)
    return ";".join(f"{','.join(ns)}={f}" for f, ns in groups.items())


# --------------------------------------------------------------------------
# build the launch description
# --------------------------------------------------------------------------

def prefix_root(prefix):
    p = Path(prefix)
    return p / "pfx" if (p / "pfx").is_dir() else p


def win_path(unix_path):
    return "Z:" + str(unix_path).replace("/", "\\")


def valid_drives(drives):
    out = []
    for d in drives:
        try:
            letter, path, kind = str(d["letter"]).upper(), str(d["path"]), d.get("kind", "folder")
        except (KeyError, TypeError):
            continue
        if LETTER_RE.match(letter) and kind in ("folder", "iso") and path:
            out.append({"letter": letter, "path": path, "kind": kind})
    return out


def apply_drives(prefix, drives):
    """Create dosdevices symlinks (d: for folders, d:: for ISO images). Returns notes."""
    notes = []
    root = prefix_root(prefix)
    dev = root / "dosdevices"
    marker = Path(prefix) / ".proton-launch-drives.json"
    if not dev.is_dir():
        if drives:
            notes.append("Drive mappings will apply from the second launch (the prefix is created on the first).")
        return notes
    try:
        old = json.loads(marker.read_text())
    except (OSError, ValueError):
        old = []
    keep = set()
    for d in valid_drives(drives):
        name = d["letter"].lower() + (":" if d["kind"] == "folder" else "::")
        link = dev / name
        keep.add(name)
        if link.is_symlink():
            if os.readlink(link) == d["path"]:
                continue
            link.unlink()
        elif link.exists():
            notes.append(f"{name} already exists in the prefix and is not a link, skipped")
            continue
        if not os.path.exists(d["path"]):
            notes.append(f"{d['path']} does not exist, drive {d['letter']}: skipped")
            continue
        link.symlink_to(d["path"])
    for name in old:
        if name not in keep and (dev / name).is_symlink():
            (dev / name).unlink()
    try:
        marker.write_text(json.dumps(sorted(keep)))
    except OSError:
        pass
    return notes


def shader_env(base_dir):
    d = str(base_dir)
    return {"DXVK_STATE_CACHE_PATH": d + "/dxvk", "VKD3D_SHADER_CACHE_PATH": d + "/vkd3d",
            "MESA_SHADER_CACHE_DIR": d + "/mesa", "MESA_GLSL_CACHE_DIR": d + "/mesa",
            "__GL_SHADER_DISK_CACHE_PATH": d + "/gl", "__GL_SHADER_DISK_CACHE_SKIP_CLEANUP": "1",
            "STEAM_COMPAT_SHADER_PATH": d}


def gamescope_args(p):
    a = []
    if SIZE_RE.match(p["gs_game_size"]):
        w, h = p["gs_game_size"].split("x")
        a += ["-w", w, "-h", h]
    if SIZE_RE.match(p["gs_out_size"]):
        w, h = p["gs_out_size"].split("x")
        a += ["-W", w, "-H", h]
    if p["gs_filter"] != "none":
        a += ["-F", p["gs_filter"]]
    if p["gs_scaler"] != "auto":
        a += ["-S", p["gs_scaler"]]
    if p["gs_fullscreen"]:
        a.append("-f")
    if p["gs_vrr"]:
        a.append("--adaptive-sync")
    if p["gs_fps"] > 0:
        a += ["-r", str(p["gs_fps"])]
    if p["gs_extra"].strip():
        a += shlex.split(p["gs_extra"])
    return a


def build(profile, exe, sandbox=False, proton="", prefix="", dll_overrides="", interactive=True):
    """-> dict(env, wrap, args, engine, runner, prefix, drives, ro_binds, notes, summary)"""
    p = {**DEFAULTS, **sanitize(profile)}
    exe = os.path.realpath(exe)
    notes, env, wrap = [], {}, []
    engine, runner = p["engine"], (p["runner"] or proton)

    # --- which program do we start? -------------------------------------
    kind = exe_kind(exe)
    if kind == "win16":
        notes.append("16-bit Windows program: it needs plain Wine with a 32-bit prefix "
                     "(Compatibility tab > Engine), Proton cannot run it.")
    if kind == "dos" and p["dos_mode"] != "wine":
        dbx = dosbox_binary()
        choice = p["dos_mode"]
        if choice == "ask":
            choice = ask_dos(exe, bool(dbx)) if interactive else ("dosbox" if dbx else "wine")
            if choice is None:
                return {"cancel": True}
        if choice == "dosbox":
            if dbx:
                engine, runner = "dosbox", dbx
            else:
                notes.append("DOS program, but DOSBox is not installed. Install dosbox-x or dosbox-staging.")
    if engine == "wine":
        runner = p["wine_bin"] or which("wine") or ""
        if not runner:
            notes.append("Plain Wine engine selected but no wine binary was found, using Proton instead.")
            engine, runner = "proton", (p["runner"] or proton)

    # --- prefix ------------------------------------------------------------
    out_prefix = prefix
    if not sandbox:
        if p["prefix"]:
            out_prefix = p["prefix"]
        elif engine == "wine" and p["wine_arch"] == "win32":
            out_prefix = str(PREFIXES_BASE / ("wine32-" + hashlib.md5(exe.encode()).hexdigest()[:8]))
    elif engine == "wine" and p["wine_arch"] == "win32":
        notes.append("32-bit Wine prefixes are created fresh for sandboxed runs as well.")
    if engine == "wine":
        env["WINEARCH"] = p["wine_arch"]
        env["WINEPREFIX"] = out_prefix
        if p["wine_debug"] == "default":
            env["WINEDEBUG"] = "-all"

    # --- graphics ----------------------------------------------------------
    if engine == "proton":
        if p["renderer"] == "wined3d":
            env["PROTON_USE_WINED3D"] = "1"
        if p["no_d3d11"]:
            env["PROTON_NO_D3D11"] = "1"
        if p["no_d3d12"]:
            env["PROTON_NO_D3D12"] = "1"
        if p["sync"] == "no_fsync":
            env["PROTON_NO_FSYNC"] = "1"
        elif p["sync"] == "no_esync_fsync":
            env["PROTON_NO_FSYNC"] = env["PROTON_NO_ESYNC"] = "1"
        elif p["sync"] == "ntsync":
            env["PROTON_USE_NTSYNC"] = "1"
        elif p["sync"] == "default":
            try:                                  # esync needs a huge open-files limit; without it, fall back before it fails
                import proton_smart
                if proton_smart.nofile_hard() < 524288:
                    env["PROTON_NO_ESYNC"] = "1"
            except Exception:
                pass
        if p["nvapi"]:
            env["PROTON_ENABLE_NVAPI"] = "1"
        if p["large_address_aware"]:
            env["PROTON_FORCE_LARGE_ADDRESS_AWARE"] = "1"
        if p["proton_log"]:
            STATE.joinpath("logs").mkdir(parents=True, exist_ok=True)
            env["PROTON_LOG"] = "1"
            env["PROTON_LOG_DIR"] = str(STATE / "logs")
    elif engine == "wine" and p["renderer"] == "dxvk":
        notes.append("Plain Wine uses WineD3D unless DXVK is installed into the prefix (Tools tab > Components).")
    if p["wayland"] or p["hdr"]:
        if sandbox:
            notes.append("Native Wayland and HDR are ignored in sandboxed runs (the game uses a private X display).")
        else:
            if p["wayland"]:
                env["PROTON_ENABLE_WAYLAND"] = "1"
            if p["hdr"]:
                env.update({"PROTON_ENABLE_HDR": "1", "DXVK_HDR": "1", "ENABLE_HDR_WSI": "1"})
    if p["gpu"] == "discrete":
        env.update({"DRI_PRIME": "1", "__NV_PRIME_RENDER_OFFLOAD": "1",
                    "__GLX_VENDOR_LIBRARY_NAME": "nvidia", "__VK_LAYER_NV_optimus": "NVIDIA_only"})
    elif p["gpu"] == "integrated":
        env["DRI_PRIME"] = "0"
    elif p["gpu"] == "name" and p["gpu_name"].strip():
        env["DXVK_FILTER_DEVICE_NAME"] = env["VKD3D_FILTER_DEVICE_NAME"] = p["gpu_name"].strip()
    if p["dxvk_log"] != "default":
        env["DXVK_LOG_LEVEL"] = p["dxvk_log"]
    if p["dxvk_hud"].strip():
        env["DXVK_HUD"] = p["dxvk_hud"].strip()
    if p["wine_debug"] in WINE_DEBUG:
        env["WINEDEBUG"] = WINE_DEBUG[p["wine_debug"]]
    elif p["wine_debug"] == "custom" and p["wine_debug_custom"].strip():
        env["WINEDEBUG"] = p["wine_debug_custom"].strip()

    # --- shader cache ------------------------------------------------------
    if p["shader_cache"] and out_prefix:
        cache = (Path(out_prefix) / "shader-cache") if sandbox else \
            CACHE / "shaders" / hashlib.md5(str(out_prefix).encode()).hexdigest()[:10]
        if not sandbox:
            cache.mkdir(parents=True, exist_ok=True)
        env.update(shader_env(cache))

    # --- performance ---------------------------------------------------------
    mango_cfg = [c for c in p["mangohud_config"].split(",") if c.strip()]
    if p["fps_limit"] > 0:
        env["DXVK_FRAME_RATE"] = str(p["fps_limit"])
        if p["mangohud"]:
            mango_cfg.append(f"fps_limit={p['fps_limit']}")
    if p["audio_latency_ms"] > 0:
        env["PULSE_LATENCY_MSEC"] = str(p["audio_latency_ms"])
    if p["locale"].strip():
        env["LANG"] = env["LC_ALL"] = p["locale"].strip()
        if not locale_installed(p["locale"].strip()):
            notes.append(f"Locale {p['locale'].strip()} is not installed on this system "
                         "(generate it, e.g. in /etc/locale.gen), the game will fall back.")
    if p["cpu_affinity"].strip():
        if AFFINITY_RE.match(p["cpu_affinity"].strip()) and which("taskset"):
            wrap += ["taskset", "-c", p["cpu_affinity"].strip()]
        else:
            notes.append("CPU affinity ignored (expected a list like 0,1 or 0-3, and taskset installed).")
    if p["gamemode"]:
        if sandbox:
            notes.append("GameMode is ignored in sandboxed runs (it needs your session bus).")
        elif which("gamemoderun"):
            wrap.append("gamemoderun")
        else:
            notes.append("GameMode requested but gamemoderun is not installed.")
    if p["gamescope"]:
        if which("gamescope"):
            wrap += ["gamescope"] + gamescope_args(p) + ["--"]
            if sandbox:
                notes.append("gamescope runs inside the sandbox on its private display (experimental).")
        else:
            notes.append("gamescope requested but not installed.")
    if p["mangohud"]:
        if which("mangohud"):
            wrap.append("mangohud")
            if mango_cfg:
                env["MANGOHUD_CONFIG"] = ",".join(mango_cfg)
        else:
            notes.append("MangoHud requested but not installed.")
    if p["wrapper"].strip():
        try:
            wrap += shlex.split(p["wrapper"])
        except ValueError:
            notes.append("Custom wrapper command could not be parsed, ignored.")

    # --- user env ------------------------------------------------------------
    for k, v in p["env"].items():
        if ENVNAME_RE.match(k):
            env[k] = v
        else:
            notes.append(f"Environment variable name {k!r} is invalid, skipped.")

    # --- dll overrides ----------------------------------------------------------
    merged = merge_overrides(dll_overrides, p["dll_overrides"])
    if merged != dll_overrides:
        env["WINEDLLOVERRIDES"] = merged

    # --- arguments -----------------------------------------------------------------
    vd = []
    if p["virtual_desktop"] and engine in ("proton", "wine"):
        size = p["vd_size"]
        if not SIZE_RE.match(size):
            nat = native_resolution()
            size = f"{nat[0]}x{nat[1]}" if nat else "1920x1080"
        vd = ["explorer", f"/desktop=Game,{size}"]
    if engine == "proton":
        args = ["run"] + (vd + [win_path(exe)] if vd else [exe])
    elif engine == "wine":
        args = vd + [win_path(exe)] if vd else [exe]
    else:
        folder, name = os.path.dirname(exe), os.path.basename(exe)
        args = ["-c", f'mount c "{folder}"', "-c", "c:", "-c", name, "-c", "exit"]

    drives = valid_drives(p["drives"])
    ro_binds = [d["path"] for d in drives]
    bits = [("WineD3D" if p["renderer"] == "wined3d" else "DXVK") if engine == "proton" else
            ("Wine " + p["wine_arch"] if engine == "wine" else "DOSBox")]
    if p["gpu"] != "auto":
        bits.append("GPU " + ("discrete" if p["gpu"] == "discrete" else p["gpu"]))
    for flag, text in ((p["virtual_desktop"], "virtual desktop"), (p["mangohud"], "MangoHud"),
                       (p["gamescope"], "gamescope"), (p["fps_limit"] > 0, f"{p['fps_limit']} fps cap")):
        if flag:
            bits.append(text)
    return {"env": env, "wrap": wrap, "args": args, "engine": engine, "runner": runner,
            "prefix": out_prefix, "drives": drives, "ro_binds": ro_binds, "notes": notes,
            "summary": ", ".join(bits)}


def shell_code(res, proton_in, prefix_in):
    """Shell statements for `eval` in proton-launch.sh."""
    if res.get("cancel"):
        return "echo 'Launch cancelled.' >&2; exit 1\n"
    lines = []
    if res["runner"] and res["runner"] != proton_in:
        lines.append(f"PROTON={shlex.quote(res['runner'])}")
    if res["prefix"] and res["prefix"] != prefix_in:
        lines.append(f"WINEPREFIX={shlex.quote(res['prefix'])}")
    for k, v in res["env"].items():
        lines.append(f"export {k}={shlex.quote(v)}")
    lines.append("export PROTON_LAUNCH=" + shlex.quote(json.dumps(
        {"engine": res["engine"], "args": res["args"], "wrap": res["wrap"]})))
    lines.append("export PROTON_EXTRA_RO=" + shlex.quote(json.dumps(res["ro_binds"])))
    lines.append("export PROTON_PROFILE_ENV=" + shlex.quote(json.dumps(res["env"])))
    lines.append("export PROTON_PROFILE_SUMMARY=" + shlex.quote(res["summary"]))
    lines.append("export PROTON_PROFILE_NOTES=" + shlex.quote("\n".join(res["notes"])))
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# log scanner
# --------------------------------------------------------------------------

_VCRUN = re.compile(r"(msvcp|vcruntime|msvcr|ucrtbase|concrt|vcomp)", re.I)
RULES = [
    (re.compile(r"Library (\S+\.dll) \(which is needed by", re.I | re.M), "missing_dll"),
    (re.compile(r"Bad EXE format|is not a valid Win32 application|err:process:.*(16-bit|NE)", re.I),
     "Not a 32/64-bit Windows program (DOS or 16-bit Windows). Run it in DOSBox, or with plain Wine and a 32-bit prefix."),
    (re.compile(r"could not load kernel32\.dll|c0000135.*kernel32", re.I),
     "The prefix looks broken (kernel32 would not load). Tools tab > Prefixes > Reset, then launch again."),
    (re.compile(r"err:virtual:.*(out of memory|alloc)|Not enough memory|NtAllocateVirtualMemory.*c0000017", re.I),
     "The game ran out of address space. Turn on Large address aware (Compatibility tab)."),
    (re.compile(r"vkCreateInstance failed|Failed to create Vulkan instance|No Vulkan|VK_ERROR_INCOMPATIBLE_DRIVER|"
                r"err:.*Vulkan.*not (available|supported)", re.I),
     "Vulkan is not working. Check your Vulkan driver, or switch the renderer to WineD3D (Graphics tab)."),
    (re.compile(r"Failed to create D3D12 device|DXGI_ERROR_UNSUPPORTED|VKD3D.*(feature level|unsupported)", re.I),
     "Your GPU/driver lacks features this D3D12 game needs. Update the driver, or try a newer Proton / VKD3D-Proton."),
    (re.compile(r"Unhandled (page fault|exception: page fault)", re.I),
     "The game crashed (page fault). Try WineD3D, Large address aware, or a different Proton version."),
    (re.compile(r"unimplemented function (\S+)", re.I),
     "The game called a Windows function Wine does not implement. A newer or GE Proton version may have it."),
    (re.compile(r"esync:.*(too many open files|Too many)", re.I),
     "esync ran out of file descriptors. Set Sync to 'no esync/fsync' (Graphics tab) or raise your open-files limit."),
    (re.compile(r"cannot open display|Can't open display|X Error of failed request", re.I),
     "The game could not use the display. In sandboxed runs check that Xwayland is installed."),
    (re.compile(r"OSError: \[Errno 30\] Read-only file system", re.I),
     "The runner tried to write somewhere read-only. Run 'proton_sandbox.py check' and read the overlayfs line."),
]
DLL_HINTS = [
    (_VCRUN, "Install the Visual C++ runtime: winetricks vcrun2022 (or vcrun2019 / vcrun2015 / vcrun2010 / vcrun2008 / vcrun2005 for older games)."),
    (re.compile(r"d3dx(9|10|11)_\d+", re.I), "Install DirectX helper DLLs: winetricks d3dx9 (or d3dx10 / d3dx11)."),
    (re.compile(r"d3dcompiler", re.I), "Install the shader compiler: winetricks d3dcompiler_47 (or d3dcompiler_43)."),
    (re.compile(r"xaudio2|x3daudio|xapofx|xact", re.I), "Install audio runtimes: winetricks xact (and xact_x64)."),
    (re.compile(r"mfc\d+|mfcm", re.I), "Install MFC: winetricks mfc42 (older) or vcrun2022 (newer)."),
    (re.compile(r"mscoree|mscorlib|clr", re.I), "A .NET runtime is missing: winetricks dotnet48 (or dotnet40 / dotnet35)."),
    (re.compile(r"quartz|wmvcore|wmp|mf\.dll|mfplat", re.I), "Video/codec libraries are missing; cutscenes may need a GE Proton build with media codecs."),
]


def scan_log(text):
    """-> list of short human hints, most useful first, de-duplicated."""
    hints = []
    seen_dlls = set()
    text = "\n".join(l for l in text.splitlines() if not l.startswith("[profile]"))     # our own notes are not evidence
    for rx, what in RULES:
        if what == "missing_dll":
            for m in rx.finditer(text):
                dll = m.group(1).lower()
                if dll in seen_dlls:
                    continue
                seen_dlls.add(dll)
                tip = next((t for r, t in DLL_HINTS if r.search(dll)), None)
                hints.append(f"Missing DLL {dll}. " + (tip or "Search for which runtime provides it, then install it with Winetricks."))
        elif rx.search(text):
            hints.append(what)
    out = []
    for h in hints:
        if h not in out:
            out.append(h)
    return out




# --------------------------------------------------------------------------
# menu shortcuts (.desktop files for library programs)
# --------------------------------------------------------------------------

APPS_DIR = Path(os.environ.get("XDG_DATA_HOME", HOME / ".local/share")) / "applications"
SC_PREFIX, SC_KEY = "proton-launch-", "X-Proton-Launch-Exe"


def _exec_arg(a):
    a = a.replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`").replace("$", "\\$").replace("%", "%%")
    return f'"{a}"'


ICON_DIR = Path(os.environ.get("XDG_DATA_HOME", HOME / ".local/share")) / "proton-launcher/icons"


def icon_path(exe):
    return ICON_DIR / (hashlib.md5(os.path.realpath(exe).encode()).hexdigest()[:10] + ".png")


def pe_icon(exe):
    """Best icon of a Windows exe: ('png', bytes) or ('ico', bytes of a one-image .ico), or None.
    Pure Python: reads the PE resource tree, no icoutils needed."""
    try:
        data = Path(exe).read_bytes()
        if data[:2] != b"MZ":
            return None
        u16 = lambda o: struct.unpack_from("<H", data, o)[0]
        u32 = lambda o: struct.unpack_from("<I", data, o)[0]
        pe = u32(0x3C)
        if data[pe:pe + 4] != b"PE\0\0":
            return None
        nsec, optsz = u16(pe + 6), u16(pe + 20)
        opt = pe + 24
        magic = u16(opt)
        res_rva = u32(opt + (96 if magic == 0x10B else 112) + 16)
        if not res_rva:
            return None
        secs = []
        for i in range(nsec):
            o = opt + optsz + i * 40
            secs.append((u32(o + 12), max(u32(o + 8), u32(o + 16)), u32(o + 20)))   # rva, size, raw offset

        def off(rva):
            for va, size, raw in secs:
                if va <= rva < va + size:
                    return raw + rva - va
            raise ValueError("rva")
        base = off(res_rva)

        def entries(o):
            n = u16(o + 12) + u16(o + 14)
            for i in range(n):
                ident, target = u32(o + 16 + i * 8), u32(o + 20 + i * 8)
                yield ident, target

        def leaf(o):                      # descend to the first data entry below directory at o
            for _, t in entries(o):
                while t & 0x80000000:
                    nxt = base + (t & 0x7FFFFFFF)
                    t = next(entries(nxt))[1]
                d = base + t
                return data[off(u32(d)):off(u32(d)) + u32(d + 4)]
            return None

        def sub(o, ident):
            for i, t in entries(o):
                if i == ident and t & 0x80000000:
                    return base + (t & 0x7FFFFFFF)
            return None
        root = base
        groups, icons = sub(root, 14), sub(root, 3)
        if not groups or not icons:
            return None
        # first group icon resource
        first = next(entries(groups))[1]
        gdir = base + (first & 0x7FFFFFFF)
        grp = leaf(gdir)
        count = struct.unpack_from("<H", grp, 4)[0]
        best = None
        for i in range(count):
            w, h, _c, _r, planes, bits, size, iid = struct.unpack_from("<BBBBHHIH", grp, 6 + i * 14)
            w, h = w or 256, h or 256
            key = (min(w, 256), bits)
            if best is None or key > best[0]:
                best = (key, w, h, planes, bits, iid)
        _, w, h, planes, bits, iid = best
        idir = sub(icons, iid)
        img = leaf(idir) if idir else None
        if not img:
            return None
        if img[:8] == b"\x89PNG\r\n\x1a\n":
            return ("png", img)
        hdr = struct.pack("<HHH", 0, 1, 1) + struct.pack("<BBBBHHII", w % 256, h % 256, 0, 0, planes or 1, bits, len(img), 22)
        return ("ico", hdr + img)
    except (OSError, ValueError, struct.error, StopIteration, IndexError):
        return None


def shortcut_path(exe):
    return APPS_DIR / (SC_PREFIX + hashlib.md5(os.path.realpath(exe).encode()).hexdigest()[:10] + ".desktop")


def create_shortcut(name, exe, prefix, sandbox, script_dir, icon=None, terminal=True):
    exe = os.path.realpath(exe)
    f = shortcut_path(exe)
    launcher = str(Path(script_dir) / "proton-launch.sh")
    args = [launcher, "--shortcut", str(f)] + (["--sandbox"] if sandbox else []) + ([] if terminal else ["--no-terminal"]) + [exe]
    if prefix:
        args = ["env", "PROTON_PREFIX_FORCE=" + prefix] + args
    clean = re.sub(r"[\r\n]", " ", name) or Path(exe).stem
    text = ("[Desktop Entry]\nType=Application\n" f"Name={clean}\nComment=Windows program ({'sandboxed, ' if sandbox else ''}Proton)\n"
            f"Exec={' '.join(_exec_arg(a) for a in args)}\nIcon={icon if icon and os.path.isfile(icon) else 'applications-games'}\nCategories=Game;\nTerminal=false\n"
            f"{SC_KEY}={exe}\nX-Proton-Launch-Sandbox={'true' if sandbox else 'false'}\n")
    APPS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(text)
    tmp.chmod(0o755)
    tmp.replace(f)
    return str(f)


def _ours(path):
    """Only files this program created, inside the applications folder, are ever touched."""
    p = Path(os.path.realpath(path))
    if p.parent != Path(os.path.realpath(APPS_DIR)) or not p.name.startswith(SC_PREFIX) or p.suffix != ".desktop":
        return None
    try:
        for line in p.read_text(errors="replace").splitlines():
            if line.startswith(SC_KEY + "="):
                return line.split("=", 1)[1]
    except OSError:
        pass
    return None


def list_shortcuts():
    out = []
    if APPS_DIR.is_dir():
        for f in sorted(APPS_DIR.glob(SC_PREFIX + "*.desktop")):
            exe = _ours(f)
            if exe:
                out.append((str(f), exe))
    return out


def remove_shortcut(path, forget=False):
    """Delete one of our shortcuts. With forget=True the program also leaves the library and recent list."""
    exe = _ours(path)
    if exe is None:
        return False
    Path(path).unlink(missing_ok=True)
    icon_path(exe).unlink(missing_ok=True)       # the cached icon goes with the shortcut
    if forget:
        store = load_store()
        store["library"] = [e for e in store["library"] if e.get("exe") != exe]
        store["recent"] = [e for e in store["recent"] if e != exe]
        save_store(store)
    return True


def prune_shortcuts():
    """Remove shortcuts whose program no longer exists (uninstalled). Returns their exe paths."""
    gone = [(f, e) for f, e in list_shortcuts() if not os.path.exists(e)]
    for f, _ in gone:
        remove_shortcut(f, forget=True)
    return [e for _, e in gone]

# --------------------------------------------------------------------------
# terminal, recent programs, preflight
# --------------------------------------------------------------------------

# name -> arguments that make it run the command that follows
TERMINALS = {"konsole": "-e", "gnome-terminal": "--", "kitty": "", "alacritty": "-e", "foot": "", "wezterm": "start --",
             "xfce4-terminal": "-x", "tilix": "-e", "terminator": "-x", "lxterminal": "-e", "xterm": "-e",
             "urxvt": "-e", "st": "-e", "ptyxis": "--", "kgx": "-e", "ghostty": "-e", "mate-terminal": "-x",
             "qterminal": "-e", "cool-retro-term": "-e"}


def terminal_argv(spec):
    """argv prefix that runs a command in the terminal described by `spec` (a name, or a full command), or None."""
    try:
        parts = shlex.split(spec or "")
    except ValueError:
        return None
    if not parts or not which(parts[0]):
        return None
    if len(parts) == 1:
        name = os.path.basename(parts[0])
        parts += TERMINALS.get(name, "-e").split()
    return parts


def installed_terminals():
    return [n for n in TERMINALS if which(n)]


def resolve_terminal(configured=""):
    """Configured terminal, else xdg-terminal-exec, else $TERMINAL, else the first known one installed."""
    if configured.strip():
        return terminal_argv(configured)
    if which("xdg-terminal-exec"):
        return ["xdg-terminal-exec"]
    env = os.environ.get("TERMINAL", "")
    r = terminal_argv(env) if env else None
    if r:
        return r
    for n in TERMINALS:
        if which(n):
            return terminal_argv(n)
    return None


def record_recent(exe, limit=15):
    store = load_store()
    exe = os.path.realpath(exe)
    store["recent"] = [exe] + [e for e in store.get("recent", []) if e != exe]
    store["recent"] = store["recent"][:limit]
    save_store(store)


def preflight(runner="", terminal=""):
    """[(level, text)] level: 'error' stops launching, 'warn' disables a feature, 'info' is optional."""
    out = []
    if resolve_terminal(terminal) is None:
        out.append(("error", "No terminal found" + (f" for '{terminal}'" if terminal else "") +
                    ". Pick one in the General tab."))
    if not runner or not Path(runner).is_file():
        out.append(("warn", "No Proton runner selected, or the selected one is missing. Pick one in the General tab or "
                            "download GE-Proton in Tools."))
    for tool, why in (("bwrap", "sandboxed launching (install bubblewrap)"), ("unshare", "sandboxed launching (util-linux)"),
                      ("systemd-run", "sandbox resource limits (systemd)"), ("nft", "the sandbox network prompt (nftables)")):
        if not which(tool):
            out.append(("warn", f"'{tool}' not found: needed for {why}."))
    if not any(which(w) for w in ("openbox", "icewm", "fluxbox", "marco", "metacity", "matchbox-window-manager", "twm")):
        out.append(("warn", "No window manager found for the sandbox display: windows inside the sandbox get no title "
                            "bars and cannot be moved or closed. Install openbox (or icewm / fluxbox)."))
    for tool, why in (("gamescope", "gamescope"), ("mangohud", "the MangoHud overlay"), ("gamemoderun", "GameMode"),
                      ("winetricks", "Winetricks"), ("dosbox", "DOSBox for DOS programs"), ("wine", "the plain Wine runner"),
                      ("zstd", "installing VKD3D-Proton from a download")):
        if not which(tool) and not (tool == "dosbox" and dosbox_binary()):
            out.append(("info", f"'{tool}' not found: only needed for {why}."))
    return out


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv):
    if len(argv) >= 3 and argv[1] == "env":
        exe = argv[2]
        sandbox = "--sandbox" in argv[3:]
        dry = bool(os.environ.get("PROTON_DRYRUN"))       # describing a launch: change nothing, ask nothing
        try:
            if not dry:
                record_recent(exe)
        except OSError:
            pass
        proton, prefix = os.environ.get("PROTON", ""), os.environ.get("WINEPREFIX", "")
        res = build(effective(exe), exe, sandbox, proton, prefix, os.environ.get("WINEDLLOVERRIDES", ""), interactive=not dry)
        if not res.get("cancel"):
            notes = apply_drives(res["prefix"], res["drives"]) if (res["prefix"] and not dry) else []
            if notes:
                res["notes"] += notes
            try:
                import proton_assist as pa
                res["notes"] += pa.sanity(effective(exe))
                import proton_smart
                res["notes"] += proton_smart.system_warnings(exe, effective(exe))
                sug = pa.suggestion_for(exe)
                if sug:
                    res["notes"].append(f"Looks like it could use the '{sug[0]}' preset ({sug[1]}). "
                                        "Open settings for this program to apply it.")
            except Exception:                       # advice must never stop a launch
                pass
        sys.stdout.write(shell_code(res, proton, prefix))
        return 0
    if len(argv) == 3 and argv[1] == "shortcut-gone":
        remove_shortcut(argv[2], forget=True)
        return 0
    if len(argv) == 2 and argv[1] == "terminal":
        t = resolve_terminal(os.environ.get("PROTON_TERMINAL", ""))
        if not t:
            return 1
        print(shlex.join(t))
        return 0
    if len(argv) == 2 and argv[1] == "terminals":
        print("\n".join(installed_terminals()))
        return 0
    if len(argv) == 3 and argv[1] == "kind":
        print(exe_kind(argv[2]))
        return 0
    if len(argv) == 3 and argv[1] == "scan":
        try:
            text = Path(argv[2]).read_text(errors="replace")
        except OSError as e:
            print(f"cannot read {argv[2]}: {e}")
            return 1
        hints = scan_log(text)
        print("\n".join(hints) or "Nothing recognisable found.")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
