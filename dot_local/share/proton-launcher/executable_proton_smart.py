#!/usr/bin/env python3
"""
Smarter troubleshooting for Run with Proton.

  * diagnose(): turns a log into concrete fixes (a settings change, a cache clear, a winetricks install), not just advice,
    and never offers one that is already applied.
  * apply_patch()/undo_last(): changes are per program, remembered, and reversible.
  * outcomes: remembers the settings of the last run that worked, so a crash can say what changed since.
  * system_warnings(): the classic reasons a game dies instantly before it starts (vm.max_map_count, open-file limit,
    no Vulkan driver, missing 32-bit drivers, a full disk).
  * clean_stale(): ends a leftover Wine session of a *different* runner in the same prefix (version mismatch).
  * offer: a notification with a "Fix and relaunch" button for the top fix.

CLI (used by the launcher):  clean-stale PREFIX PROTON   |   offer EXE FIXJSON SANDBOX
"""
import glob
import json
import os
import re
import resource
import shutil
import struct
import subprocess
import sys
import time
from pathlib import Path

import proton_assist as pa
import proton_profile as pp

OUT = pp.STATE / "outcomes.json"
HIST = pp.STATE / "fix-history.json"
VOLATILE = {"proton_log", "wine_debug", "wine_debug_custom", "dxvk_log", "dxvk_hud"}   # diagnostics, not behaviour
WORKED_SECONDS = 600


def _load(path, default):
    try:
        d = json.loads(path.read_text())
        return d if isinstance(d, type(default)) else default
    except (OSError, ValueError):
        return default


def _save(path, data):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(path)
    except OSError:
        pass


# -- executable facts ----------------------------------------------------------------------------------------------
def pe_machine(exe):
    """'x86' | 'x64' | '' for a Windows executable."""
    try:
        with open(exe, "rb") as f:
            head = f.read(4096)
        pe = struct.unpack_from("<I", head, 0x3C)[0]
        if pe + 6 > len(head):
            with open(exe, "rb") as f:
                f.seek(pe)
                head, pe = f.read(8), 0
        m = struct.unpack_from("<H", head, pe + 4)[0]
        return {0x14C: "x86", 0x8664: "x64"}.get(m, "")
    except (OSError, struct.error):
        return ""


# -- fixes ---------------------------------------------------------------------------------------------------------
def _rx(p):
    return re.compile(p, re.I)


# (log pattern, fix). A profile fix is a change to this program's settings only.
FIX_RULES = [
    (_rx(r"vkCreateInstance failed|Failed to create Vulkan instance|VK_ERROR_INCOMPATIBLE_DRIVER|No Vulkan|"
         r"Failed to create D3D12 device|DXGI_ERROR_UNSUPPORTED|VKD3D.*(feature level|unsupported)"),
     {"id": "wined3d", "kind": "profile", "patch": {"renderer": "wined3d"}, "label": "Use the WineD3D renderer",
      "why": "DXVK and VKD3D need a working Vulkan driver with enough features; WineD3D draws with OpenGL instead."}),
    (_rx(r"Unhandled (page fault|exception)|err:virtual:.*(out of memory|alloc)|Not enough memory|NtAllocateVirtualMemory.*c0000017"),
     {"id": "laa", "kind": "profile", "patch": {"large_address_aware": True}, "label": "Turn on Large address aware",
      "why": "The game ran out of its 2 GB address space. This lets 32-bit programs use 4 GB."}),
    (_rx(r"esync:.*(too many open files|Too many)|wineserver.*too many open files"),
     {"id": "nosync", "kind": "profile", "patch": {"sync": "no_esync_fsync"}, "label": "Turn off esync and fsync",
      "why": "esync ran out of file descriptors. Plain server-side sync always works."}),
    (_rx(r"futex_waitv|fsync:.*(not supported|failed)"),
     {"id": "nofsync", "kind": "profile", "patch": {"sync": "no_fsync"}, "label": "Turn off fsync",
      "why": "This kernel or runner has trouble with fsync. esync is the fallback."}),
    (_rx(r"(dxvk|vkd3d)\S*:?.*(state cache|pipeline cache|shader cache).*(corrupt|invalid|fail|version)"),
     {"id": "cache", "kind": "cache", "label": "Clear the shader cache",
      "why": "A damaged or outdated shader cache can crash a game at start. It is rebuilt as you play."}),
]
# Things no setting can fix, said plainly so nobody spends an evening on them.
NOTE_RULES = [
    (_rx(r"EasyAntiCheat|easyanticheat|BEService|BattlEye|XIGNCODE|vgc\.exe|Riot Vanguard"),
     "This game uses an anti-cheat. Many of them refuse to run under Proton unless the publisher enabled Linux support, "
     "so it may simply not be playable online. Check the game's page on protondb.com."),
    (_rx(r"SteamAPI_Init\(\) failed|Steam must be running|steam_api(64)?\.dll.*(failed|not found)"),
     "The game wants the Steam client. Add it to Steam as a non-Steam game, or use a Steam-free version."),
    (_rx(r"libvulkan\.so\.1: cannot open|libGL\.so\.1: cannot open|libX11\.so\.6: cannot open"),
     "A 32-bit system library is missing (this is a 32-bit game). Install your distribution's 32-bit Vulkan/Mesa packages, "
     "for example lib32-vulkan-icd-loader and lib32-mesa on Arch."),
    (_rx(r"pressure-vessel.*(failed|error)|bwrap: .*(Operation not permitted|Permission denied)"),
     "The Steam Linux Runtime container could not start. Try a GE-Proton runner, which does not need it."),
]


def effective_ok(profile, patch):
    return all(profile.get(k) == v for k, v in patch.items())


def diagnose(text, exe=None, failed=True):
    """-> {'fixes': [...], 'notes': [...], 'changes': {...}}, most useful fix first."""
    text = "\n".join(l for l in text.splitlines() if not l.startswith("[profile]"))     # our own notes are not evidence
    prof = pp.effective(exe) if exe else dict(pp.DEFAULTS)
    tried = recent_patches(exe) if exe else []
    fixes, notes = [], []
    reg = regression(exe) if exe else {}
    if reg and exe and recent_ids(exe) & {"revert"}:
        reg = {}                              # already tried going back; do not bounce between that and each experiment
    if reg:
        fixes.append({"id": "revert", "kind": "profile", "patch": {k: v[0] for k, v in reg.items()},
                      "label": "Go back to the settings that last worked",
                      "why": "Changed since then: " + ", ".join(f"{k}: {_show(v[0])} → {_show(v[1])}" for k, v in reg.items())})
    fixes = [f for f in fixes if f["patch"] not in tried]
    for rx, fix in FIX_RULES:
        if rx.search(text) and not (fix["kind"] == "profile" and (effective_ok(prof, fix["patch"]) or fix["patch"] in tried)):
            if fix["id"] not in {f["id"] for f in fixes}:
                fixes.append(dict(fix))
    for t in pa.fixes_for_log(text):
        fixes.append({"id": "tricks:" + "+".join(t["verbs"]), "kind": "winetricks", "verbs": t["verbs"],
                      "label": t["label"], "why": "Installs the runtime library the program asked for."})
    for rx, note in NOTE_RULES:
        if rx.search(text):
            notes.append(note)
    if failed and not fixes and not notes and not pp.scan_log(text):
        # nothing recognisable: the usual suspects, cheapest first
        generic = []
        if exe and pe_machine(exe) == "x86":
            generic.append(("laa", {"large_address_aware": True}, "Turn on Large address aware",
                            "Most crashes of old 32-bit games at start are address-space problems."))
        generic.append(("wined3d", {"renderer": "wined3d"}, "Try the WineD3D renderer", "Rules out DXVK/Vulkan problems."))
        generic.append(("nosync", {"sync": "no_esync_fsync"}, "Turn off esync and fsync", "Rules out synchronisation problems."))
        for fid, patch, label, why in generic:
            if not effective_ok(prof, patch) and patch not in tried:
                fixes.append({"id": fid, "kind": "profile", "patch": patch, "label": label, "why": why, "generic": True})
        fixes = fixes[:2]
    return {"fixes": fixes, "notes": notes, "changes": reg}


def _show(v):
    return "(default)" if v in ("", None) else str(v)


def apply_patch(exe, patch, fid=""):
    """Change this program's settings. Returns what was there before, for undo."""
    exe = os.path.realpath(exe)
    store = pp.load_store()
    cur = dict(store["programs"].get(exe, {}))
    prev = {k: cur.get(k) for k in patch}
    cur.update(patch)
    store["programs"][exe] = pp.sanitize(cur)
    pp.save_store(store)
    hist = _load(HIST, [])
    hist.append({"exe": exe, "patch": patch, "prev": prev, "id": fid, "at": time.time()})
    _save(HIST, hist[-60:])
    return prev


def recent_patches(exe, hours=6):
    """Fixes already tried on this program lately. They did not cure the crash, so they are not offered again."""
    exe = os.path.realpath(exe)
    return [h["patch"] for h in _load(HIST, []) if h.get("exe") == exe and time.time() - h.get("at", 0) < hours * 3600]


def recent_ids(exe, hours=6):
    exe = os.path.realpath(exe)
    return {h.get("id") for h in _load(HIST, []) if h.get("exe") == exe and time.time() - h.get("at", 0) < hours * 3600}


def last_fix(exe):
    exe = os.path.realpath(exe)
    return next((h for h in reversed(_load(HIST, [])) if h.get("exe") == exe), None)


def undo_last(exe):
    exe = os.path.realpath(exe)
    hist = _load(HIST, [])
    for i in range(len(hist) - 1, -1, -1):
        if hist[i].get("exe") == exe:
            h = hist.pop(i)
            store = pp.load_store()
            cur = dict(store["programs"].get(exe, {}))
            for k, v in h["prev"].items():
                if v is None:
                    cur.pop(k, None)
                else:
                    cur[k] = v
            if cur:
                store["programs"][exe] = pp.sanitize(cur)
            else:
                store["programs"].pop(exe, None)
            pp.save_store(store)
            _save(HIST, hist)
            return h
    return None


# -- outcome memory ------------------------------------------------------------------------------------------------
def snapshot(exe):
    return {k: v for k, v in pp.effective(exe).items() if k not in VOLATILE}


def record_outcome(last):
    """Called when a run ends. `last` is the last-run record (with the profile it started with)."""
    exe, code, secs = last.get("exe"), last.get("exit"), last.get("seconds")
    if not exe or code is None or secs is None:
        return
    d = _load(OUT, {})
    e = d.setdefault(os.path.realpath(exe), {"fails": 0})
    if secs >= WORKED_SECONDS or (code == 0 and secs >= pa.SHORT_RUN_SECONDS):
        prof = last.get("profile") or snapshot(exe)
        e["good"] = {"profile": {k: v for k, v in prof.items() if k not in VOLATILE}, "at": time.time()}
        e["fails"] = 0
    else:
        e["fails"] = e.get("fails", 0) + 1
    _save(OUT, d)


def regression(exe):
    """{setting: (worked_with, now)} for settings that differ from the last run that worked."""
    good = _load(OUT, {}).get(os.path.realpath(exe or ""), {}).get("good")
    if not good:
        return {}
    cur = snapshot(exe)
    return {k: (good["profile"].get(k), cur.get(k)) for k in cur
            if k in good["profile"] and good["profile"][k] != cur[k]}


# -- system checks -------------------------------------------------------------------------------------------------
def _read(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return ""


def nofile_hard():
    try:
        return resource.getrlimit(resource.RLIMIT_NOFILE)[1]
    except (ValueError, OSError):
        return 1 << 30


def vulkan_icds():
    pats = ["/usr/share/vulkan/icd.d/*.json", "/etc/vulkan/icd.d/*.json", "/usr/local/share/vulkan/icd.d/*.json",
            str(Path.home() / ".local/share/vulkan/icd.d/*.json")]
    return [f for p in pats for f in glob.glob(p)]


def lib32_vulkan():
    return any(os.path.exists(p) for p in ("/usr/lib32/libvulkan.so.1", "/usr/lib/i386-linux-gnu/libvulkan.so.1",
                                           "/lib32/libvulkan.so.1", "/usr/lib/libvulkan.so.1.i386"))


def system_warnings(exe=None, profile=None):
    w = []
    mm = _read("/proc/sys/vm/max_map_count")
    if mm.isdigit() and int(mm) < 1048576:
        w.append(f"vm.max_map_count is {mm}. Many games crash at start below 1048576. Fix once with: "
                 "echo 'vm.max_map_count=2147483642' | sudo tee /etc/sysctl.d/99-games.conf && sudo sysctl --system")
    if (profile or {}).get("sync", "default") == "default" and nofile_hard() < 524288:
        w.append(f"The open-files limit is {nofile_hard()}, too low for esync, so esync is switched off for this run "
                 "(fsync or server sync are used instead).")
    if (profile or {}).get("renderer", "dxvk") == "dxvk" and not vulkan_icds():
        w.append("No Vulkan driver was found, so DXVK cannot work. Install your GPU's Vulkan driver "
                 "(vulkan-radeon, vulkan-intel or nvidia-utils), or switch the renderer to WineD3D.")
    if exe and pe_machine(exe) == "x86" and (profile or {}).get("renderer", "dxvk") == "dxvk" and not lib32_vulkan():
        w.append("This is a 32-bit program and no 32-bit Vulkan loader was found. Install the 32-bit Vulkan/Mesa packages "
                 "(lib32-vulkan-icd-loader and your lib32 driver), or use the WineD3D renderer.")
    base = pp.PREFIXES_BASE
    while not base.exists() and base != base.parent:
        base = base.parent
    try:
        free = shutil.disk_usage(base).free
        if free < 2 * 1024 ** 3:
            w.append(f"Only {free / 1024 ** 3:.1f} GB is free where prefixes live. Wine and shader caches need room; "
                     "a full disk looks like random crashes.")
    except OSError:
        pass
    names = pa._gpu_names() or []
    if (profile or {}).get("gpu", "auto") == "auto" and len(names) > 1:
        w.append("This machine has more than one graphics card and the choice is on Auto. If the game runs poorly, "
                 "set Graphics > Graphics card to Discrete.")
    return w


# -- leftover Wine session -----------------------------------------------------------------------------------------
def runner_wineserver(proton):
    d = Path(proton).parent if proton else None
    for c in ((d / "files/bin/wineserver"), (d / "dist/bin/wineserver")) if d else ():
        if c.is_file():
            return os.path.realpath(c)
    return ""


def clean_stale(prefix, proton):
    """End a Wine session in this prefix that belongs to a different Wine than the runner about to start, and has no
    program in it any more. Running one prefix under two Wine versions fails with 'version mismatch'."""
    import psutil
    import proton_procs as pr
    want = runner_wineserver(proton)
    if not want:
        return ""
    me = psutil.Process(os.getpid())
    skip = {me.pid} | {a.pid for a in me.parents()}
    mine = []
    for p in psutil.process_iter():
        if p.pid in skip:
            continue
        try:
            if pr.env_matches(p.environ(), prefix):
                mine.append(p)
        except (psutil.Error, OSError):
            pass
    if not mine or any(not pr.is_background(p.name()) for p in mine):
        return ""
    servers = [p for p in mine if p.name() == "wineserver"]
    try:
        if not servers or all(os.path.realpath(p.exe()) == want for p in servers):
            return ""
    except (psutil.Error, OSError):
        return ""
    for p in mine:
        try:
            p.terminate()
        except psutil.Error:
            pass
    psutil.wait_procs(mine, timeout=3)
    for p in mine:
        try:
            if p.is_running():
                p.kill()
        except psutil.Error:
            pass
    return "Ended a leftover Wine session from a different Wine version in this prefix."


# -- after a run ---------------------------------------------------------------------------------------------------
def after_run(exe, code, seconds, text):
    """-> {'extra': str, 'fix': dict|None}: what to add to the notification and the one fix worth offering."""
    failed = code != 0 or seconds < pa.SHORT_RUN_SECONDS
    if not failed:
        return {"extra": "", "fix": None}
    d = diagnose(text, exe, failed=True)
    fix = next((f for f in d["fixes"] if f["kind"] in ("profile", "cache")), None)
    extra = d["notes"][0] if d["notes"] else ""
    if fix:
        extra = (extra + " " if extra else "") + f"Suggested: {fix['label']}."
    return {"extra": extra, "fix": fix}


def notify(body, exe=None, fix=None, sandbox=False):
    """Desktop notification. With a fix, a button applies it and starts the program again."""
    if not shutil.which("notify-send"):
        return
    if fix and exe:
        here = Path(__file__).resolve()
        subprocess.Popen([sys.executable, str(here), "offer", exe, json.dumps(fix), "1" if sandbox else "0", body],
                         start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        subprocess.run(["notify-send", "-u", "critical", "Run with Proton", body])


def _offer(exe, fix, sandbox, body):
    r = subprocess.run(["timeout", "600", "notify-send", "-u", "critical", "-w", "-A", f"fix=Fix and relaunch: {fix['label']}",
                        "Run with Proton", body], capture_output=True, text=True)
    if r.returncode != 0 and "fix" not in r.stdout:          # old libnotify without actions: plain message
        subprocess.run(["notify-send", "-u", "critical", "Run with Proton", body])
        return
    if "fix" not in r.stdout:
        return
    last = pa.read_last_run()
    if fix["kind"] == "profile":
        apply_patch(exe, fix["patch"], fix.get("id", ""))
    elif fix["kind"] == "cache" and last.get("prefix"):
        pa.clear_cache(last["prefix"])
    argv = [str(Path(__file__).resolve().parent / "proton-launch.sh"), "--no-terminal"] + (["--sandbox"] if sandbox else []) + [exe]
    env = dict(os.environ)
    if last.get("prefix") and os.path.realpath(last.get("exe", "")) == os.path.realpath(exe):
        env["PROTON_PREFIX_FORCE"] = last["prefix"]
    subprocess.Popen(argv, env=env, start_new_session=True)


def main(argv):
    if len(argv) == 3 and argv[0] == "clean-stale":
        msg = clean_stale(argv[1], argv[2])
        if msg:
            print(msg, file=sys.stderr)
    elif len(argv) == 5 and argv[0] == "offer":
        _offer(argv[1], json.loads(argv[2]), argv[3] == "1", argv[4])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Exception as e:              # advice and cleanup must never stop a launch
        print(f"proton_smart: {e}", file=sys.stderr)
