#!/usr/bin/env python3
"""
Downloadable components: GE-Proton runners, and DLL packs installed into a prefix
(DXVK, VKD3D-Proton, dgVoodoo2, cnc-ddraw). No Qt, stdlib only.

Downloads come from GitHub releases over HTTPS. GE-Proton publishes a SHA-512 file and it is
checked; the other projects publish none, so for those you rely on HTTPS and GitHub itself.
Set PROTON_LAUNCH_GITHUB_API to point at another API root (used by the tests).
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

import proton_profile as pp

API = os.environ.get("PROTON_LAUNCH_GITHUB_API", "https://api.github.com")
HOME = Path.home()

COMPONENTS = {
    "ge-proton": {"label": "GE-Proton (runner)", "repo": "GloriousEggroll/proton-ge-custom",
                  "asset": r"^GE-Proton[\w.\-]*\.tar\.gz$", "kind": "runner"},
    "dxvk": {"label": "DXVK (D3D8/9/10/11 to Vulkan)", "repo": "doitsujin/dxvk",
             "asset": r"^dxvk-[\d.]+\.tar\.gz$", "kind": "dll"},
    "vkd3d-proton": {"label": "VKD3D-Proton (D3D12 to Vulkan)", "repo": "HansKristian-Work/vkd3d-proton",
                     "asset": r"^vkd3d-proton-[\d.]+\.tar\.zst$", "kind": "dll"},
    "dgvoodoo2": {"label": "dgVoodoo2 (DirectDraw / D3D1-8 wrapper)", "repo": "dege-diox/dgVoodoo2",
                  "asset": r"^dgVoodoo2.*\.zip$", "kind": "dll"},
    "cnc-ddraw": {"label": "cnc-ddraw (2D DirectDraw wrapper)", "repo": "FunkyFr3sh/cnc-ddraw",
                  "asset": r"^cnc-ddraw\.zip$", "kind": "dll"},
}


class ComponentError(Exception):
    pass


# --------------------------------------------------------------------------
# network
# --------------------------------------------------------------------------

def _open(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "proton-launch", "Accept": "application/vnd.github+json"})
    return urllib.request.urlopen(req, timeout=timeout)


def list_releases(key, count=10):
    c = COMPONENTS[key]
    try:
        with _open(f"{API}/repos/{c['repo']}/releases?per_page={count}") as r:
            data = json.loads(r.read())
    except (OSError, ValueError) as e:
        raise ComponentError(f"Could not fetch the release list for {c['repo']}: {e}")
    out = []
    for rel in data if isinstance(data, list) else []:
        assets = [{"name": a.get("name", ""), "url": a.get("browser_download_url", ""), "size": a.get("size", 0)}
                  for a in rel.get("assets", [])]
        out.append({"tag": rel.get("tag_name", ""), "name": rel.get("name") or rel.get("tag_name", ""),
                    "assets": assets})
    return out


def pick_asset(release, key):
    rx = re.compile(COMPONENTS[key]["asset"])
    for a in release["assets"]:
        if rx.match(a["name"]):
            return a
    return None


def checksum_asset(release, asset):
    stem = re.sub(r"\.(tar\.gz|tar\.zst|tar\.xz|zip)$", "", asset["name"])
    wanted = {asset["name"] + ".sha512sum", asset["name"] + ".sha512", stem + ".sha512sum", stem + ".sha512"}
    for a in release["assets"]:
        if a["name"] in wanted:
            return a
    return None


def download(url, dest, progress=None):
    with _open(url, timeout=60) as r, open(dest, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        while True:
            chunk = r.read(1 << 16)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
    return dest


def verify_sha512(path, checksum_text):
    want = checksum_text.split()[0].strip().lower() if checksum_text.strip() else ""
    h = hashlib.sha512()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest() == want


def fetch(key, release, dest_dir, progress=None):
    """Download the right asset of `release` (and verify it when a checksum is published)."""
    asset = pick_asset(release, key)
    if not asset:
        names = ", ".join(a["name"] for a in release["assets"]) or "none"
        raise ComponentError(f"No matching download in {release['tag']} (assets: {names}). "
                             "Download it by hand and use 'Install from file'.")
    dest = Path(dest_dir) / asset["name"]
    download(asset["url"], dest, progress)
    cs = checksum_asset(release, asset)
    verified = None
    if cs:
        with _open(cs["url"]) as r:
            verified = verify_sha512(dest, r.read().decode(errors="replace"))
        if not verified:
            dest.unlink(missing_ok=True)
            raise ComponentError("Checksum mismatch, the download was discarded.")
    return str(dest), verified


# --------------------------------------------------------------------------
# archives (path-traversal safe)
# --------------------------------------------------------------------------

def _bad(name):
    n = os.path.normpath(name)
    return n.startswith("/") or n == ".." or n.startswith("../")


def extract(archive, dest):
    """Extract .tar.* / .zip / .tar.zst into dest. Absolute paths, '..' and links that leave dest are refused."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    a = str(archive)
    if a.endswith(".zip"):
        with zipfile.ZipFile(a) as z:
            for n in z.namelist():
                if _bad(n):
                    raise ComponentError(f"Unsafe path in archive: {n}")
            z.extractall(dest)
        return
    if a.endswith(".zst"):
        if not (shutil.which("tar") and shutil.which("zstd")):
            raise ComponentError("Extracting .tar.zst needs the 'zstd' tool installed.")
        lst = subprocess.run(["tar", "--zstd", "-tf", a], capture_output=True, text=True)
        if lst.returncode != 0:
            raise ComponentError("Could not read the archive: " + lst.stderr.strip()[-200:])
        for n in lst.stdout.splitlines():
            if _bad(n):
                raise ComponentError(f"Unsafe path in archive: {n}")
        r = subprocess.run(["tar", "--zstd", "-xf", a, "-C", str(dest), "--no-same-owner"], capture_output=True, text=True)
        if r.returncode != 0:
            raise ComponentError("Extraction failed: " + r.stderr.strip()[-200:])
        return
    with tarfile.open(a) as t:
        members = t.getmembers()
        for m in members:
            if _bad(m.name) or m.isdev():
                raise ComponentError(f"Unsafe entry in archive: {m.name}")
            if m.issym() or m.islnk():
                target = os.path.normpath(os.path.join(os.path.dirname(m.name), m.linkname))
                if m.issym() and (os.path.isabs(m.linkname) or _bad(target)):
                    raise ComponentError(f"Link leaves the archive: {m.name} -> {m.linkname}")
                if m.islnk() and _bad(m.linkname):
                    raise ComponentError(f"Link leaves the archive: {m.name} -> {m.linkname}")
        # regular files and dirs first, links last: a link can never redirect a later write
        for m in members:
            if m.isdir() or m.isreg():
                try:
                    t.extract(m, dest, filter="data")
                except TypeError:  # Python without extraction filters
                    t.extract(m, dest)
        for m in members:
            if m.issym():
                link = dest / m.name
                link.parent.mkdir(parents=True, exist_ok=True)
                if link.is_symlink() or link.exists():
                    link.unlink()
                os.symlink(m.linkname, link)


# --------------------------------------------------------------------------
# runners
# --------------------------------------------------------------------------

def compat_tools_dir():
    for d in (HOME / ".steam/steam/compatibilitytools.d", HOME / ".local/share/Steam/compatibilitytools.d"):
        if d.is_dir():
            return d
    d = HOME / ".local/share/Steam/compatibilitytools.d"
    d.mkdir(parents=True, exist_ok=True)
    return d


def install_runner(archive, dest_dir=None):
    dest = Path(dest_dir) if dest_dir else compat_tools_dir()
    with tempfile.TemporaryDirectory(dir=dest) as tmp:
        extract(archive, tmp)
        tops = [p for p in Path(tmp).iterdir()]
        if len(tops) != 1 or not (tops[0] / "proton").is_file():
            raise ComponentError("That archive does not look like a Proton build (no 'proton' script at its top).")
        final = dest / tops[0].name
        if final.exists():
            raise ComponentError(f"{final.name} is already installed.")
        tops[0].rename(final)
    return str(final / "proton")


# --------------------------------------------------------------------------
# DLL packs into a prefix
# --------------------------------------------------------------------------
# key -> (list of (source dir relative to the extracted pack, "64"|"32"), dll file names or None for all,
#         override names)
PACKS = {
    "dxvk": ([("x64", "64"), ("x32", "32")], None, ["d3d8", "d3d9", "d3d10core", "d3d11", "dxgi"]),
    "vkd3d-proton": ([("x64", "64"), ("x86", "32")], ["d3d12.dll", "d3d12core.dll"], ["d3d12", "d3d12core"]),
    "dgvoodoo2": ([("MS/x86", "32")], ["ddraw.dll", "d3dimm.dll", "d3d8.dll"], ["ddraw", "d3dimm", "d3d8"]),
    "cnc-ddraw": ([("", "32")], ["ddraw.dll"], ["ddraw"]),
}
EXTRAS = {"dgvoodoo2": ["dgVoodooCpl.exe", "dgVoodoo.conf"]}


def _find_pack_root(extracted, key):
    """The folder that contains the pack's arch folders (archives usually wrap them in one folder)."""
    extracted = Path(extracted)
    want = PACKS[key][0][0][0] or "."
    cands = [extracted] + [p for p in extracted.iterdir() if p.is_dir()]
    for c in cands:
        if (c / want).is_dir() or (want == "." and any(c.glob("*.dll"))):
            return c
    # dgVoodoo2 and friends sometimes ship the DLLs case-insensitively different
    for c in cands:
        for sub in c.rglob("*"):
            if sub.is_dir() and str(sub.relative_to(c)).lower() == want.lower():
                return c
    return None


def _ci(dirpath, name):
    """Case-insensitive file lookup (Windows DLLs ship as DDraw.dll, D3DImm.dll ...)."""
    for p in Path(dirpath).iterdir():
        if p.name.lower() == name.lower():
            return p
    return None


def _manifest_path(prefix):
    return Path(prefix) / ".proton-launch-components.json"


def _load_manifest(prefix):
    try:
        return json.loads(_manifest_path(prefix).read_text())
    except (OSError, ValueError):
        return {}


def install_dlls(prefix, key, archive):
    """Install pack `key` from `archive` into the prefix. Returns (override entries, notes)."""
    if key not in PACKS:
        raise ComponentError(f"Unknown component {key}")
    root = pp.prefix_root(prefix)
    sys64, sys32 = root / "drive_c/windows/system32", root / "drive_c/windows/syswow64"
    if not sys64.is_dir():
        raise ComponentError("This prefix has not been created yet. Launch something in it once first.")
    is64 = sys32.is_dir()
    mf = _load_manifest(prefix)
    if key in mf:
        raise ComponentError(f"{key} is already installed in this prefix. Uninstall it first.")
    backup_root = Path(prefix) / ".proton-launch-backup" / key
    placed, notes = [], []
    with tempfile.TemporaryDirectory() as tmp:
        extract(archive, tmp)
        pack_root = _find_pack_root(tmp, key)
        if pack_root is None:
            raise ComponentError("The archive does not have the layout this component expects.")
        dirs, names, overrides = PACKS[key]
        for sub, arch in dirs:
            src_dir = pack_root / sub if sub else pack_root
            if not src_dir.is_dir():
                if arch == "64" and not is64:
                    continue
                continue
            if arch == "64" and not is64:
                continue
            target = sys64 if (arch == "64" or not is64) else sys32
            files = [p for p in src_dir.iterdir() if p.is_file() and p.suffix.lower() == ".dll"] if names is None \
                else [p for n in names if (p := _ci(src_dir, n))]
            for src in files:
                dst = target / src.name.lower()
                rel = os.path.relpath(dst, prefix)
                bk = backup_root / rel
                bk.parent.mkdir(parents=True, exist_ok=True)
                if dst.exists() or dst.is_symlink():
                    if not bk.exists():
                        shutil.copy2(dst, bk, follow_symlinks=False)
                    dst.unlink()
                else:
                    (bk.parent / (bk.name + ".absent")).write_text("")
                shutil.copy2(src, dst)
                placed.append(rel)
        if not placed:
            raise ComponentError("No DLLs were found to install for this prefix.")
        extras = []
        for n in EXTRAS.get(key, []):
            src = _ci(pack_root, n)
            if src:
                d = root / "drive_c" / key
                d.mkdir(exist_ok=True)
                shutil.copy2(src, d / src.name)
                extras.append(os.path.relpath(d / src.name, prefix))
        if extras:
            notes.append(f"Configuration tool copied to C:\\{key}\\ (run it with 'Run a program' from the Tools tab).")
    mf[key] = {"files": placed, "extras": extras, "overrides": overrides}
    _manifest_path(prefix).write_text(json.dumps(mf, indent=2))
    entries = [f"{o}=n,b" for o in overrides]
    if key == "dgvoodoo2":
        notes.append("dgVoodoo2 applies to every program in this prefix; use a separate prefix per game for old games.")
    return entries, notes


def uninstall_dlls(prefix, key):
    mf = _load_manifest(prefix)
    if key not in mf:
        raise ComponentError(f"{key} is not installed in this prefix.")
    backup_root = Path(prefix) / ".proton-launch-backup" / key
    for rel in mf[key]["files"]:
        dst = Path(prefix) / rel
        bk = backup_root / rel
        if dst.exists() or dst.is_symlink():
            dst.unlink()
        if bk.exists() or bk.is_symlink():
            shutil.copy2(bk, dst, follow_symlinks=False)
    for rel in mf[key].get("extras", []):
        (Path(prefix) / rel).unlink(missing_ok=True)
    shutil.rmtree(backup_root, ignore_errors=True)
    overrides = mf[key]["overrides"]
    del mf[key]
    _manifest_path(prefix).write_text(json.dumps(mf, indent=2))
    return overrides


def installed(prefix):
    return sorted(_load_manifest(prefix))
