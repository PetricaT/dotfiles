#!/usr/bin/env python3
"""
Prefix manager, installer flow and program library. No Qt, stdlib only.

Everything destructive is limited to prefixes under ~/.local/share/proton-prefixes.
"""
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import time
from pathlib import Path

import proton_profile as pp

BASE = pp.PREFIXES_BASE
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$")
SKIP_EXE = re.compile(r"(unins|uninstall|vc_?redist|vcredist|dxsetup|dotnet|crash|setup|install|updater|"
                      r"oalinst|redist|helper|webview|cef|notification)", re.I)


class PrefixError(Exception):
    pass


def safe_child(path):
    """Resolved prefix path, only if it lives strictly inside BASE."""
    p = Path(os.path.realpath(path))
    base = Path(os.path.realpath(BASE))
    if base not in p.parents:
        raise PrefixError(f"{path} is not inside {BASE}; refusing to touch it")
    return p


def in_use(path):
    """True if one of your processes has this prefix in its environment (Wine/Proton running)."""
    want = (f"WINEPREFIX={path}".encode(), f"STEAM_COMPAT_DATA_PATH={path}".encode())
    me = os.getuid()
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            if os.stat(f"/proc/{pid}").st_uid != me:
                continue
            env = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
        except OSError:
            continue
        if any(e in want for e in env):
            return True
    return False


def du(path):
    try:
        out = subprocess.run(["du", "-sb", str(path)], capture_output=True, text=True, timeout=120).stdout
        return int(out.split()[0])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return 0


def list_prefixes():
    out = []
    if BASE.is_dir():
        for d in sorted(BASE.iterdir()):
            if d.is_dir():
                kind = "proton" if (d / "pfx").is_dir() else ("wine" if (d / "drive_c").is_dir() else "empty")
                out.append({"name": d.name, "path": str(d), "kind": kind})
    return out


def _check_name(name):
    if not NAME_RE.match(name):
        raise PrefixError("Use letters, digits, dot, dash or underscore (max 48 characters).")
    if (BASE / name).exists():
        raise PrefixError(f"A prefix named {name} already exists.")


def create(name, kind="proton", wine_bin=None, log=None):
    """kind: proton (initialised by Proton on first launch) | wine32 | wine64 (initialised now)."""
    _check_name(name)
    dest = BASE / name
    dest.mkdir(parents=True)
    if kind in ("wine32", "wine64"):
        wine = wine_bin or pp.which("wine")
        if not wine:
            shutil.rmtree(dest, ignore_errors=True)
            raise PrefixError("No wine binary found. Install Wine, or pick a Wine build in the Compatibility tab.")
        env = dict(os.environ, WINEPREFIX=str(dest), WINEARCH="win32" if kind == "wine32" else "win64",
                   WINEDEBUG="-all")
        r = subprocess.run([wine, "wineboot", "-i"], env=env, capture_output=True, text=True, timeout=600)
        if log:
            log(r.stdout + r.stderr)
        if r.returncode != 0 or not (dest / "drive_c").is_dir():
            raise PrefixError("wineboot failed to create the prefix:\n" + (r.stderr or r.stdout)[-600:])
    return str(dest)


def clone(src, name):
    _check_name(name)
    src = Path(src)
    if not src.is_dir():
        raise PrefixError(f"{src} is not a folder")
    if in_use(str(src)):
        raise PrefixError("That prefix is in use. Close the program first.")
    dest = BASE / name
    r = subprocess.run(["cp", "-a", "--reflink=auto", str(src), str(dest)], capture_output=True, text=True)
    if r.returncode != 0:
        shutil.rmtree(dest, ignore_errors=True)
        raise PrefixError("Copy failed: " + r.stderr.strip()[-300:])
    return str(dest)


def reset(path):
    p = safe_child(path)
    if in_use(str(p)):
        raise PrefixError("That prefix is in use. Close the program first.")
    for child in p.iterdir():
        if child.is_symlink() or child.is_file():
            child.unlink()
        else:
            shutil.rmtree(child)
    return str(p)


def delete(path):
    p = safe_child(path)
    if in_use(str(p)):
        raise PrefixError("That prefix is in use. Close the program first.")
    shutil.rmtree(p)


def backup(path, dest_file):
    """Whole-prefix archive (.tar.gz)."""
    p = Path(path)
    if not p.is_dir():
        raise PrefixError(f"{path} is not a folder")
    with tarfile.open(dest_file, "w:gz") as t:
        t.add(p, arcname=p.name)
    return str(dest_file)


def restore(archive, name):
    """Extract a backup() archive as a new prefix. Regular files first, then links, so a link inside
    the archive can never redirect a later write outside the prefix."""
    _check_name(name)
    dest = BASE / name
    with tarfile.open(archive) as t:
        members = t.getmembers()
        tops = {m.name.split("/")[0] for m in members}
        if len(tops) != 1:
            raise PrefixError("Not a prefix backup (expected a single top-level folder).")
        for m in members:
            n = os.path.normpath(m.name)
            if n.startswith("/") or n.startswith("..") or "/../" in "/" + n:
                raise PrefixError(f"Unsafe path in archive: {m.name}")
            if m.isdev():
                raise PrefixError(f"Device file in archive: {m.name}")
        dest.mkdir(parents=True)
        try:
            for m in members:
                rel = Path(*Path(m.name).parts[1:])
                if not rel.parts:
                    continue
                target = dest / rel
                if m.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif m.isreg():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with t.extractfile(m) as src, open(target, "wb") as out:
                        shutil.copyfileobj(src, out)
                    os.chmod(target, m.mode & 0o777)
            for m in members:
                if m.issym():
                    rel = Path(*Path(m.name).parts[1:])
                    target = dest / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if target.is_symlink() or target.exists():
                        target.unlink()
                    os.symlink(m.linkname, target)
        except Exception:
            shutil.rmtree(dest, ignore_errors=True)
            raise
    return str(dest)


# --------------------------------------------------------------------------
# installer flow
# --------------------------------------------------------------------------

def snapshot_exes(prefix):
    """All .exe files under drive_c except Windows' own folder."""
    root = pp.prefix_root(prefix) / "drive_c"
    found = set()
    if not root.is_dir():
        return found
    for dirpath, dirs, files in os.walk(root):
        rel = os.path.relpath(dirpath, root)
        if rel == ".":
            dirs[:] = [d for d in dirs if d.lower() != "windows"]
        for f in files:
            if f.lower().endswith(".exe"):
                found.add(os.path.join(dirpath, f))
    return found


def new_programs(before, after):
    """Executables that appeared during an install, without uninstallers, redistributables and helpers."""
    return sorted(p for p in after - before if not SKIP_EXE.search(os.path.basename(p)))


def add_library(name, exe, prefix, sandbox, terminal=None):
    """Add or replace a library entry. `terminal` (open the monitor terminal) keeps its old value when not given."""
    store = pp.load_store()
    old = next((e for e in store["library"] if e.get("exe") == exe), {})
    if terminal is None:
        terminal = old.get("terminal", True)
    store["library"] = [e for e in store["library"] if e.get("exe") != exe]
    store["library"].append({"name": name, "exe": exe, "prefix": prefix, "sandbox": bool(sandbox), "terminal": bool(terminal)})
    pp.save_store(store)


def set_library(exe, **fields):
    store = pp.load_store()
    for e in store["library"]:
        if e.get("exe") == exe:
            e.update(fields)
    pp.save_store(store)


def remove_library(exe):
    store = pp.load_store()
    store["library"] = [e for e in store["library"] if e.get("exe") != exe]
    pp.save_store(store)


def launch_command(script_dir, exe, prefix, sandbox, terminal=True):
    """argv, env additions to start a program through proton-launch.sh, pinned to its prefix."""
    cmd = [str(Path(script_dir) / "proton-launch.sh")] + (["--sandbox"] if sandbox else []) + ([] if terminal else ["--no-terminal"]) + [exe]
    return cmd, {"PROTON_PREFIX_FORCE": prefix}
