#!/usr/bin/env python3
"""
URL-scheme bridge: Windows programs register protocols such as sgup:// inside their Wine registry, which the
Linux browser cannot see. This finds those registrations and creates native x-scheme-handler entries that start
the right program, in the right prefix, with the link as its argument.

    proton_schemes.py scan PREFIX            list protocols registered inside the prefix
    proton_schemes.py resolve SCHEME URI     shell code for proton-launch.sh (TARGET, prefix, program arguments)

Only .desktop files that carry our marker are ever created, changed or deleted.
"""
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

HOME = Path.home()
APPS_DIR = Path(os.environ.get("XDG_DATA_HOME", HOME / ".local/share")) / "applications"
FILE_PREFIX, KEY_SCHEME, KEY_PREFIX = "proton-scheme-", "X-Proton-Launch-Scheme", "X-Proton-Launch-Prefix"

# Never taken over, whatever a Windows program asks for: these belong to the Linux desktop.
PROTECTED = {"http", "https", "ftp", "ftps", "file", "mailto", "tel", "sms", "data", "javascript", "about", "blob",
             "ws", "wss", "ssh", "sftp", "smb", "nfs", "irc", "ircs", "magnet", "webcal", "steam", "xdg", "x-scheme-handler",
             "vscode", "zoommtg", "slack", "discord", "tg", "spotify", "sip", "sips", "geo", "maps", "news", "nntp", "telnet"}
SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.\-]{1,31}$")
# Wine's own default registrations, which only hand the link to the host browser.
WINE_BUILTIN = {"winebrowser.exe"}


# -- Wine registry files ------------------------------------------------------------------------------------------
def _unescape(s):
    return re.sub(r"\\(.)", r"\1", s)


def _reg_files(prefix):
    root = Path(prefix)
    base = root / "pfx" if (root / "pfx").is_dir() else root
    return base, [base / "system.reg", base / "user.reg"]


def _read_registry(path):
    """-> {lower-case key path: {value name: string}} for the Classes branches only."""
    out, key = {}, None
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return out
    for line in text.splitlines():
        if line.startswith("["):
            m = re.match(r"\[(.*?)\](?: \d+)?\s*$", line)
            key = _unescape(m.group(1)).lower() if m else None
            if key and "classes\\" not in key:
                key = None
            if key:
                out.setdefault(key, {})
        elif key:
            m = re.match(r'^(@|"(?:[^"\\]|\\.)*")=(?:"((?:[^"\\]|\\.)*)")\s*$', line)
            if m:
                name = "@" if m.group(1) == "@" else _unescape(m.group(1)[1:-1]).lower()
                out[key][name] = _unescape(m.group(2))
    return out


def _case_find(parent, name):
    p = parent / name
    if p.exists() or not parent.is_dir():
        return p
    low = name.lower()
    for c in parent.iterdir():
        if c.name.lower() == low:
            return c
    return p


def win_to_linux(base, winpath):
    m = re.match(r"^([A-Za-z]):[\\/](.*)$", winpath)
    if not m:
        return None
    letter, rest = m.group(1).lower(), m.group(2)
    top = base / "drive_c" if letter == "c" else Path(os.path.realpath(base / "dosdevices" / f"{letter}:"))
    p = top
    for seg in re.split(r"[\\/]+", rest):
        if seg:
            p = _case_find(p, seg)
    return p


def split_command(cmd):
    """'"C:\\x\\a.exe" "%1"' -> ('C:\\x\\a.exe', ['%1'])"""
    toks = [a or b for a, b in re.findall(r'"([^"]*)"|(\S+)', cmd)]
    return (toks[0], toks[1:]) if toks else ("", [])


def scan(prefix):
    """[{scheme, exe, exe_win, args, description}] for URL protocols registered inside the prefix."""
    base, files = _reg_files(prefix)
    reg = {}
    for f in files:
        reg.update(_read_registry(f))
    found = {}
    for key, vals in reg.items():
        m = re.search(r"classes\\([^\\]+)\\shell\\open\\command$", key)
        if not m or "@" not in vals:
            continue
        scheme = m.group(1)
        head = reg.get(key.rsplit("\\shell\\open\\command", 1)[0], {})
        if "url protocol" not in head or not SCHEME_RE.match(scheme):
            continue
        exe_win, args = split_command(vals["@"])
        if not exe_win or os.path.basename(exe_win.replace("\\", "/")).lower() in WINE_BUILTIN:
            continue
        exe = win_to_linux(base, exe_win)
        found[scheme] = {"scheme": scheme, "exe": str(exe) if exe else "", "exe_win": exe_win, "args": args,
                         "description": head.get("@", ""), "exists": bool(exe and exe.is_file()),
                         "protected": scheme in PROTECTED}
    return sorted(found.values(), key=lambda d: d["scheme"])


# -- native side -------------------------------------------------------------------------------------------------
def desktop_path(scheme):
    return APPS_DIR / f"{FILE_PREFIX}{scheme}.desktop"


def _ours(path):
    p = Path(path)
    if p.parent != APPS_DIR or not p.name.startswith(FILE_PREFIX) or p.suffix != ".desktop":
        return None
    try:
        info = dict(l.split("=", 1) for l in p.read_text(errors="replace").splitlines() if "=" in l)
    except OSError:
        return None
    return info if KEY_SCHEME in info else None


def registered():
    """{scheme: prefix} for every handler we created."""
    out = {}
    if APPS_DIR.is_dir():
        for f in APPS_DIR.glob(FILE_PREFIX + "*.desktop"):
            info = _ours(f)
            if info:
                out[info[KEY_SCHEME]] = info.get(KEY_PREFIX, "")
    return out


def _exec_arg(a):
    a = a.replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`").replace("$", "\\$").replace("%", "%%")
    return f'"{a}"'


def _refresh_desktop_db():
    for cmd in (["update-desktop-database", str(APPS_DIR)],):
        if shutil.which(cmd[0]):
            subprocess.run(cmd, capture_output=True)


def register(scheme, prefix, script_dir, label=""):
    if not SCHEME_RE.match(scheme):
        raise ValueError(f"'{scheme}' is not a valid URL scheme")
    if scheme in PROTECTED:
        raise ValueError(f"{scheme}:// belongs to the Linux desktop and is never taken over")
    if not any(d["scheme"] == scheme for d in scan(prefix)):
        raise ValueError(f"{scheme}:// is not registered inside that prefix")
    launcher = str(Path(script_dir) / "proton-launch.sh")
    args = ["env", "PROTON_PREFIX_FORCE=" + prefix, launcher, "--no-terminal", "--scheme", scheme]
    text = ("[Desktop Entry]\nType=Application\n"
            f"Name={(label or scheme).replace(chr(10), ' ')} link handler\n"
            f"Comment=Opens {scheme}:// links in the Windows program, through Proton\n"
            f"Exec={' '.join(_exec_arg(a) for a in args)} %u\n"
            f"MimeType=x-scheme-handler/{scheme};\nNoDisplay=true\nTerminal=false\n"
            f"{KEY_SCHEME}={scheme}\n{KEY_PREFIX}={prefix}\n")
    APPS_DIR.mkdir(parents=True, exist_ok=True)
    f = desktop_path(scheme)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(text)
    tmp.replace(f)
    _refresh_desktop_db()
    if shutil.which("xdg-mime"):
        subprocess.run(["xdg-mime", "default", f.name, f"x-scheme-handler/{scheme}"], capture_output=True)
    return str(f)


def unregister(scheme):
    f = desktop_path(scheme)
    if _ours(f):
        f.unlink()
        _refresh_desktop_db()
        return True
    return False


def handler_state(scheme):
    """'ours' | 'other:<desktop file>' | 'none'; whoever the system currently asks to open the scheme."""
    if not shutil.which("xdg-mime"):
        return "ours" if scheme in registered() else "none"
    r = subprocess.run(["xdg-mime", "query", "default", f"x-scheme-handler/{scheme}"], capture_output=True, text=True)
    cur = r.stdout.strip()
    if not cur:
        return "none"
    return "ours" if cur == desktop_path(scheme).name else f"other:{cur}"


# -- launcher side -----------------------------------------------------------------------------------------------
def resolve(scheme, uri):
    """Shell code that sets TARGET, PROTON_PREFIX_FORCE and PROTON_EXE_ARGS. Errors go to stderr, exit 1."""
    prefix = registered().get(scheme)
    if not prefix:
        sys.exit(f"No link handler set up for {scheme}://")
    if not uri.lower().startswith(scheme + ":"):
        sys.exit(f"That is not a {scheme}:// link")
    hit = next((d for d in scan(prefix) if d["scheme"] == scheme), None)
    if not hit or not hit["exists"]:
        sys.exit(f"The program that handles {scheme}:// was not found in its prefix any more")
    args = [uri if re.fullmatch(r"%[1lL]", a) else a.replace("%1", uri) for a in hit["args"]]
    if not any(uri in a for a in args):
        args.append(uri)
    return (f"TARGET={shlex.quote(hit['exe'])}\nexport PROTON_PREFIX_FORCE={shlex.quote(prefix)}\n"
            f"export PROTON_EXE_ARGS={shlex.quote(json.dumps(args))}\n")


def main(argv):
    if len(argv) >= 2 and argv[0] == "scan":
        print(json.dumps(scan(argv[1]), indent=1))
    elif len(argv) == 3 and argv[0] == "resolve":
        sys.stdout.write(resolve(argv[1], argv[2]))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
