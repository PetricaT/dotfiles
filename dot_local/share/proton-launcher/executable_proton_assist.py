#!/usr/bin/env python3
"""
Helpers that make the launcher smarter without asking the user anything:
preset suggestion from an exe's imports, one-click fixes for crash messages, last-run record,
sanity warnings, cache cleanup. Stdlib only.
"""
import functools
import json
import os
import re
import shutil
import struct
import sys
import subprocess
import time
from pathlib import Path

import proton_profile as pp

# --------------------------------------------------------------------------
# 1. preset suggestion
# --------------------------------------------------------------------------

def pe_imports(exe):
    """Lowercase DLL names an exe imports (static import table). Empty set when unreadable."""
    try:
        data = Path(exe).read_bytes()
        if data[:2] != b"MZ":
            return set()
        u16 = lambda o: struct.unpack_from("<H", data, o)[0]
        u32 = lambda o: struct.unpack_from("<I", data, o)[0]
        pe = u32(0x3C)
        if data[pe:pe + 4] != b"PE\0\0":
            return set()
        nsec, optsz = u16(pe + 6), u16(pe + 20)
        opt = pe + 24
        imp_rva = u32(opt + (96 if u16(opt) == 0x10B else 112) + 8)
        secs = []
        for i in range(nsec):
            o = opt + optsz + i * 40
            secs.append((u32(o + 12), max(u32(o + 8), u32(o + 16)), u32(o + 20)))

        def off(rva):
            for va, size, raw in secs:
                if va <= rva < va + size:
                    return raw + rva - va
            raise ValueError
        names, o = set(), off(imp_rva)
        while True:
            name_rva = u32(o + 12)
            if not name_rva:
                break
            n = off(name_rva)
            names.add(data[n:data.index(b"\0", n)].decode("ascii", "replace").lower())
            o += 20
        return names
    except (OSError, ValueError, struct.error):
        return set()


def suggest_preset(exe):
    """(preset name, reason) or None. Static imports first, then a raw scan for libraries loaded at run time."""
    kind = pp.exe_kind(exe)
    if kind in ("dos", "win16"):
        return None
    imports = pe_imports(exe)
    try:
        raw = Path(exe).read_bytes().lower() if os.path.getsize(exe) < 400 * 1024 * 1024 else b""
    except OSError:
        raw = b""
    has = lambda dll: dll in imports or (dll.encode() in raw)
    if has("d3d12.dll"):
        return ("Modern (D3D11 / D3D12 / Vulkan)", "it uses Direct3D 12")
    if has("vulkan-1.dll") or has("d3d11.dll") or has("dxgi.dll"):
        return ("Modern (D3D11 / D3D12 / Vulkan)", "it uses Direct3D 11 or Vulkan")
    if has("d3d9.dll") or has("d3d8.dll") or has("d3dx9_43.dll"):
        return ("DirectX 8 / 9 era (2001-2012)", "it uses Direct3D 8/9")
    if has("ddraw.dll") or has("d3dim.dll") or has("d3dim700.dll"):
        return ("DirectDraw / Direct3D 7 and older", "it uses DirectDraw / early Direct3D")
    return None


def suggestion_for(exe, store=None):
    """Suggestion only for programs with no saved settings yet and a suggestion that differs from the defaults."""
    store = store or pp.load_store()
    if os.path.realpath(exe) in store["programs"]:
        return None
    s = suggest_preset(exe)
    if not s or s[0] not in pp.PRESETS:
        return None
    vals = pp.PRESETS[s[0]][1]
    base = pp.defaults_profile(store)
    if all(base.get(k) == v for k, v in vals.items()):
        return None
    return s


# --------------------------------------------------------------------------
# 2. one-click fixes from a crash log
# --------------------------------------------------------------------------

_VC = [("msvcp140|vcruntime140|concrt140|vcomp140", "vcrun2022"), ("msvcp120|msvcr120|vcomp120", "vcrun2013"),
       ("msvcp110|msvcr110|vcomp110", "vcrun2012"), ("msvcp100|msvcr100|vcomp100", "vcrun2010"),
       ("msvcp90|msvcr90|vcomp90", "vcrun2008"), ("msvcp80|msvcr80|vcomp80", "vcrun2005"),
       ("msvcp71|msvcr71", "vcrun2003"), ("ucrtbase|api-ms-win-crt", "vcrun2022")]
_OTHER = [(r"d3dx9_\d+", ["d3dx9"], "DirectX 9 helper DLLs"), (r"d3dx10_\d+", ["d3dx10"], "DirectX 10 helper DLLs"),
          (r"d3dx11_\d+", ["d3dx11_43"], "DirectX 11 helper DLLs"), (r"d3dcompiler_47", ["d3dcompiler_47"], "the shader compiler"),
          (r"d3dcompiler_43", ["d3dcompiler_43"], "the shader compiler"),
          (r"xaudio2|x3daudio|xapofx|xact", ["xact", "xact_x64"], "audio runtimes"), (r"mfc42", ["mfc42"], "MFC 4.2"),
          (r"mfc1[0-4]\d|mfcm", ["vcrun2022"], "the Visual C++ runtime (MFC)"),
          (r"mscoree|mscorlib", ["dotnet48"], ".NET Framework 4.8 (a long install)")]


def fixes_for_log(text):
    """[{'label', 'verbs'}] winetricks installs that would fix the missing DLLs seen in a log. De-duplicated."""
    out, seen = [], set()
    for m in pp.RULES[0][0].finditer(text):
        dll = m.group(1).lower().rsplit(".", 1)[0]
        verbs, what = None, None
        for rx, verb in _VC:
            if re.search(rx, dll):
                verbs, what = [verb], "the Visual C++ runtime"
                break
        else:
            for rx, vs, w in _OTHER:
                if re.search(rx, dll):
                    verbs, what = list(vs), w
                    break
        if verbs and tuple(verbs) not in seen:
            seen.add(tuple(verbs))
            out.append({"label": f"Install {what} ({' + '.join(verbs)}), missing {m.group(1).lower()}", "verbs": verbs})
    return out


def run_winetricks(prefix, wine, verbs, timeout=1800):
    """Run `winetricks -q verbs` in the prefix. Returns (ok, last lines of output)."""
    exe = pp.which("winetricks")
    if not exe:
        return False, "winetricks is not installed."
    w = Path(wine)
    env = dict(os.environ, WINEPREFIX=str(pp.prefix_root(prefix)), WINE=str(w), WINESERVER=str(w.with_name("wineserver")),
               PATH=f"{w.parent}:{os.environ.get('PATH', '')}", WINETRICKS_SUPER_QUIET="1")
    try:
        r = subprocess.run([exe, "-q"] + list(verbs), env=env, capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    return r.returncode == 0, "\n".join((r.stdout + r.stderr).strip().splitlines()[-12:])


# --------------------------------------------------------------------------
# 4. last-run record and short-run detection
# --------------------------------------------------------------------------

LAST = pp.STATE / "last-run.json"
SHORT_RUN_SECONDS = 10


def write_last_run(**fields):
    try:
        old = json.loads(LAST.read_text()) if fields.get("update") else {}
    except (OSError, ValueError):
        old = {}
    is_update = bool(fields.pop("update", None))
    old.update(fields)
    try:
        import proton_smart
        if not is_update and old.get("exe"):
            old["profile"] = proton_smart.snapshot(old["exe"])          # what this run starts with, for "what changed since it worked"
    except Exception:
        pass
    try:
        LAST.parent.mkdir(parents=True, exist_ok=True)
        LAST.write_text(json.dumps(old))
    except OSError:
        pass
    if is_update and fields.get("exit") is not None:
        try:
            import proton_smart
            proton_smart.record_outcome(old)
        except Exception:
            pass


def read_last_run():
    try:
        d = json.loads(LAST.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def finish_message(exe, code, seconds, hints):
    """Notification text for a run that ended badly or suspiciously fast; None when everything looks normal."""
    name = os.path.basename(exe)
    if code != 0:
        body = f"{name} exited with code {code}."
    elif seconds < SHORT_RUN_SECONDS:
        body = f"{name} closed after {seconds:.0f} s. It probably failed to start."
    else:
        return None
    if hints:
        body += " Possible cause: " + hints[0]
    else:
        body += " Open the crash helper in Tools for the log."
    return body


# --------------------------------------------------------------------------
# 9. sanity warnings
# --------------------------------------------------------------------------

@functools.lru_cache(maxsize=1)
def _gpu_names():
    exe = pp.which("vulkaninfo")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "--summary"], capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return [l.split("=", 1)[1].strip() for l in out.splitlines() if l.strip().startswith("deviceName")] or None


_native_cache = [0.0, None]


def _native():
    if time.time() - _native_cache[0] > 60:
        _native_cache[:] = [time.time(), pp.native_resolution()]
    return _native_cache[1]


def sanity(profile, sandbox_resolution="native"):
    """Warnings for settings that no longer fit this machine. Cheap checks only, no prompts."""
    w = []
    native = _native()

    def too_big(size):
        if native and re.fullmatch(r"\d{3,5}x\d{3,5}", str(size)):
            a, b = (int(x) for x in size.split("x"))
            return a > native[0] or b > native[1]
        return False
    if profile.get("virtual_desktop") and too_big(profile.get("vd_size", "")):
        w.append(f"Virtual desktop {profile['vd_size']} is bigger than your biggest monitor ({native[0]}x{native[1]}).")
    if too_big(sandbox_resolution):
        w.append(f"Sandbox resolution {sandbox_resolution} is bigger than your biggest monitor ({native[0]}x{native[1]}).")
    if profile.get("gs_game_size") and too_big(profile.get("gs_out_size", "")):
        w.append("The gamescope output size is bigger than your biggest monitor.")
    for key, what in (("runner", "Proton runner"), ("wine_bin", "Wine binary")):
        v = profile.get(key)
        if v and not Path(v).is_file():
            w.append(f"The {what} set for this program no longer exists: {v}")
    if profile.get("prefix") and not Path(profile["prefix"]).is_dir():
        w.append(f"The prefix set for this program does not exist: {profile['prefix']}")
    for d in pp.valid_drives(profile.get("drives", [])):
        if not os.path.exists(d["path"]):
            w.append(f"Drive {d['letter']}: points at {d['path']}, which is missing.")
    if profile.get("gpu") == "name" and profile.get("gpu_name", "").strip():
        names = _gpu_names()
        if names is not None and not any(profile["gpu_name"].strip().lower() in n.lower() for n in names):
            w.append(f"No graphics card matches '{profile['gpu_name']}' any more (found: {', '.join(names)}).")
    return w


# --------------------------------------------------------------------------
# 7. cache cleanup (only ever our own cache folders)
# --------------------------------------------------------------------------

def cache_dirs(prefix):
    p = str(prefix)
    return [d for d in (Path(p) / "shader-cache", pp.CACHE / "shaders" / __import__("hashlib").md5(p.encode()).hexdigest()[:10])
            if d.is_dir()]


def _size(path):
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def cache_size(prefix):
    return sum(_size(d) for d in cache_dirs(prefix))


def clear_cache(prefix):
    """Delete the shader caches of one prefix. Returns bytes freed."""
    freed = 0
    for d in cache_dirs(prefix):
        real = Path(os.path.realpath(d))
        base = Path(os.path.realpath(pp.PREFIXES_BASE))
        allowed = (Path(os.path.realpath(pp.CACHE / "shaders")),) + \
            ((Path(os.path.realpath(prefix)),) if base in Path(os.path.realpath(prefix)).parents else ())
        if not any(a in real.parents for a in allowed):
            continue
        freed += _size(real)
        shutil.rmtree(real, ignore_errors=True)
    return freed


# --------------------------------------------------------------------------
# launch plan: everything a launch would do, resolved by the real launcher (proton-launch.sh --dry-run)
# --------------------------------------------------------------------------

def plan_text(target, proton_arg, env=None):
    env = os.environ if env is None else env
    sandbox = bool(env.get("PROTON_SANDBOX"))
    try:
        launch = json.loads(env.get("PROTON_LAUNCH") or "{}")
    except ValueError:
        launch = {}
    try:
        extra = json.loads(env.get("PROTON_PROFILE_ENV") or "{}")
    except ValueError:
        extra = {}
    runner = env.get("PROTON_REAL") if sandbox else proton_arg
    prefix = env.get("WINEPREFIX", "")
    engine = launch.get("engine", "proton")
    out = []

    def sec(title):
        out.append("")
        out.append(title.upper())

    out.append(f"Program   {target}")
    out.append(f"Type      {pp.exe_kind(target)}    Mode: {'SANDBOXED' if sandbox else 'normal (not sandboxed)'}")
    sec("Runner")
    out.append(f"Engine    {engine}")
    out.append(f"Path      {runner or '(none)'}" + ("" if runner and Path(runner).exists() else "    <-- NOT FOUND"))
    sec("Prefix")
    init = (pp.prefix_root(prefix) / "drive_c").is_dir() if prefix else False
    out.append(f"Path      {prefix}")
    out.append(f"State     {'initialised' if init else 'does not exist yet, it is created on this launch'}")
    out.append(f"Location  {'Steam compatdata' if '/compatdata/' in prefix else 'Run with Proton prefix folder'}")
    sec("Working directory")
    folder = os.path.dirname(os.path.realpath(target))
    out.append(folder + ("    (sandbox: mounted from your real folder, see the Sandbox tab)" if sandbox else ""))
    sec("Command line")
    wrap = [str(x) for x in launch.get("wrap", [])]
    args = [str(x) for x in launch.get("args", ["run", target])]
    import shlex
    if sandbox:
        out.append("host:     " + shlex.join([proton_arg, "run", target]))
        out.append("inside:   " + shlex.join(wrap + [runner or ""] + args))
    else:
        out.append(shlex.join(wrap + [runner or ""] + args))
    sec("Environment set by this launcher")
    fixed = {"STEAM_COMPAT_DATA_PATH": prefix, "WINEPREFIX": prefix,
             "STEAM_COMPAT_CLIENT_INSTALL_PATH": env.get("STEAM_COMPAT_CLIENT_INSTALL_PATH", "")}
    for k, v in {**fixed, **extra}.items():
        out.append(f"{k}={v}")
    sec("Wine DLL overrides (WINEDLLOVERRIDES)")
    ov = pp.parse_overrides(env.get("WINEDLLOVERRIDES", ""))
    if ov:
        for n, f in ov.items():
            out.append(f"{n:<16}{f or '(disabled)'}")
        out.append("These come from the General tab's global list plus this program's own overrides. "
                   "Steam applies none of them.")
    else:
        out.append("(none)")
    try:
        ro = [str(x) for x in json.loads(env.get("PROTON_EXTRA_RO") or "[]")]
    except ValueError:
        ro = []
    if ro:
        sec("Extra read-only folders (sandbox)")
        out += ro
    sec("Profile")
    out.append(env.get("PROTON_PROFILE_SUMMARY") or "(all defaults)")
    for n in filter(None, env.get("PROTON_PROFILE_NOTES", "").split("\n")):
        out.append("note: " + n)
    sec("Terminal")
    if env.get("NO_TERMINAL") == "true":
        out.append("none (silent launch)")
    else:
        t = pp.resolve_terminal(env.get("PROTON_TERMINAL", ""))
        out.append(shlex.join(t) if t else "NONE FOUND")
    sec("Differences from launching the same game from Steam")
    diffs = []
    if "/compatdata/" not in prefix:
        diffs.append("Steam gives every game its own fresh prefix. This launch uses the prefix above, which may hold "
                     "settings or DLLs from earlier programs.")
    if ov:
        diffs.append("A DLL override list is active (see above). Steam sets none, and a native 'n' override can break a game.")
    diffs.append("Steam starts Proton with 'waitforexitandrun' inside the Steam Linux Runtime container, with its own "
                 "library set and SteamAppId/SteamGameId set. This launcher calls 'run' directly, with your system libraries.")
    if engine == "proton" and wrap:
        diffs.append("A wrapper command is in front of the game: " + " ".join(wrap))
    for d in diffs:
        out.append("- " + d)
    return "\n".join(out).lstrip("\n") + "\n"


def main(argv):
    if len(argv) >= 4 and argv[1] == "plan":
        sys.stdout.write(plan_text(argv[2], argv[3]))
        return 0
    print("usage: proton_assist.py plan EXE PROTON")
    return 2


if __name__ == "__main__":
    import sys
    sys.exit(main(sys.argv))
