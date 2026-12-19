#!/usr/bin/env python3
"""
Gamepad discovery for the Proton sandbox (no Qt, sysfs only).

A device counts as a gamepad if it reports joystick/gamepad buttons (BTN_JOYSTICK..BTN_THUMBR)
and has absolute axes. Devices that ALSO look like a keyboard are listed but never exposed:
handing the sandbox a keyboard-capable event device would let it read your keystrokes.

Selections are stored by identity (name + vendor:product), not by /dev/input/eventN, because
those numbers change between boots and replugs.
"""
import ctypes
import re
from pathlib import Path

SYS_INPUT = Path("/sys/class/input")
SYS_HIDRAW = Path("/sys/class/hidraw")
DEV = Path("/dev")                 # where nodes are looked up
GUEST_DEV = Path("/dev")           # where they appear inside the sandbox

_WORD = ctypes.sizeof(ctypes.c_ulong) * 8


def _read(p):
    try:
        return Path(p).read_text().strip()
    except OSError:
        return ""


def _bits(text):
    """sysfs capability bitmaps: space separated hex words, most significant first."""
    n = 0
    for w in text.split():
        n = (n << _WORD) | int(w, 16)
    return n


def _has(bits, n):
    return (bits >> n) & 1


def discover(sys_input=None, sys_hidraw=None, dev=None):
    sys_input, dev = Path(sys_input or SYS_INPUT), Path(dev or DEV)
    out = []
    for inp in sorted(sys_input.glob("input[0-9]*")):
        key = _bits(_read(inp / "capabilities/key") or "0")
        absb = _bits(_read(inp / "capabilities/abs") or "0")
        if not (any(_has(key, b) for b in range(0x120, 0x13F)) and absb):
            continue
        nodes = []
        for pat in ("event[0-9]*", "js[0-9]*"):
            for n in sorted(p.name for p in inp.glob(pat)):
                if (dev / "input" / n).exists():
                    nodes.append((dev / "input" / n, GUEST_DEV / "input" / n))
        out.append({
            "name": _read(inp / "name"),
            "vendor": _read(inp / "id/vendor"),
            "product": _read(inp / "id/product"),
            "keyboard_like": sum(_has(key, b) for b in range(1, 0x80)) >= 10,
            "nodes": nodes,
        })
    return out


def hidraw_nodes(vendor, product, sys_hidraw=None, dev=None):
    sys_hidraw, dev = Path(sys_hidraw or SYS_HIDRAW), Path(dev or DEV)
    out = []
    try:
        want = (int(vendor, 16), int(product, 16))
    except ValueError:
        return out
    for h in sorted(sys_hidraw.glob("hidraw[0-9]*")):
        m = re.search(r"HID_ID=[0-9A-Fa-f]+:([0-9A-Fa-f]+):([0-9A-Fa-f]+)", _read(h / "device/uevent"))
        if m and (int(m[1], 16), int(m[2], 16)) == want and (dev / h.name).exists():
            out.append((dev / h.name, GUEST_DEV / h.name))
    return out


def resolve(selected, hidraw=False, sys_input=None, sys_hidraw=None, dev=None):
    """selected: [{"name","vendor","product"}]. -> ([(host_node, sandbox_node)], [notes])."""
    present = discover(sys_input, sys_hidraw, dev)
    pairs, notes = [], []
    for want in selected:
        ident = (want.get("name"), want.get("vendor"), want.get("product"))
        hits = [d for d in present if (d["name"], d["vendor"], d["product"]) == ident]
        if not hits:
            notes.append(f"'{want.get('name')}' is not connected, skipped (connect it before launching)")
            continue
        for d in hits:
            if d["keyboard_like"]:
                notes.append(f"'{d['name']}' also looks like a keyboard, refusing to expose it")
                continue
            pairs += d["nodes"]
            if hidraw:
                pairs += hidraw_nodes(d["vendor"], d["product"], sys_hidraw, dev)
            notes.append(f"exposing '{d['name']}' ({', '.join(g.name for _, g in d['nodes'])})")
    seen, uniq = set(), []
    for p in pairs:
        if p[1] not in seen:
            seen.add(p[1])
            uniq.append(p)
    return uniq, notes
