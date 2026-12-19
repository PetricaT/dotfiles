#!/usr/bin/env python3
"""
Qt settings dialog for proton-launch.sh.

Writes ~/.config/proton-launch/config.sh, which proton-launch.sh sources.
Requires: PySide6 (pacman -S pyside6)
Optional: winetricks, protontricks on PATH for the tool buttons.
"""
import glob
import json
import os
import re
import shlex
import shutil
import subprocess
import time
import sys
from pathlib import Path

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QGuiApplication, QIcon, QRegularExpressionValidator
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
    QAbstractSpinBox, QFileDialog, QSizePolicy, QFrame, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMessageBox, QPushButton, QScrollArea, QSpinBox, QTabWidget, QToolButton, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget,
)

import proton_gamepads
import proton_assist as pa
import proton_smart as sm
import proton_profile as pp
from proton_launch_procs import ProcsPanel
from proton_launch_panels import NoComboWheel, ProfilePanels, RowList, SizePicker, apply_icons, tab_icons
from proton_launch_tools import ToolsPanel

HOME = Path.home()
CONFIG = Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config")) / "proton-launch" / "config.sh"
SANDBOX_CONFIG = CONFIG.parent / "sandbox.json"
GAMES_CONFIG = CONFIG.parent / "sandbox-games.json"      # per-program settings, keyed by exe path
LIMIT_DEFAULTS = {"memory": "80%", "no_swap": True, "cpu": None, "tasks": 4096}
SANDBOX_DEFAULTS = {"network": "gated", "audio": True, "game_dir": "ro", "window_manager": "auto",
                    "resolution": "native", "fullscreen": False,
                    "limits": dict(LIMIT_DEFAULTS),
                    "gamepads": {"enabled": False, "devices": [], "hidraw": False}}
PREFIXES_BASE = HOME / ".local/share/proton-prefixes"
SHARED = PREFIXES_BASE / "shared"
STEAM_ROOTS = [
    HOME / ".steam/steam",
    HOME / ".local/share/Steam",
    HOME / ".var/app/com.valvesoftware.Steam/.local/share/Steam",
]

# (wine flags, label). Order inside the flags is the fallback order.
MODES = [
    ("n,b", "n,b  (native, then builtin)"),
    ("n", "n  (native only)"),
    ("b,n", "b,n  (builtin, then native)"),
    ("b", "b  (builtin only)"),
    ("", "disabled"),
]


# ---------------------------------------------------------------------------
# discovery
# ---------------------------------------------------------------------------

def steam_libraries():
    libs = {}
    for root in STEAM_ROOTS:
        paths = [root]
        vdf = root / "steamapps/libraryfolders.vdf"
        if vdf.is_file():
            paths += [Path(p) for p in re.findall(r'"path"\s+"([^"]+)"', vdf.read_text(errors="replace"))]
        for p in paths:
            if (p / "steamapps").is_dir():
                libs[p.resolve()] = True
    return list(libs)


def find_runners(libs):
    sources = []
    for lib in libs:
        sources.append((f"{lib}/steamapps/common/Proton*/proton", "Steam"))
        sources.append((f"{lib}/compatibilitytools.d/*/proton", "Custom"))
    sources += [
        ("/usr/share/steam/compatibilitytools.d/*/proton", "System"),
        ("/usr/local/share/steam/compatibilitytools.d/*/proton", "System"),
        (f"{HOME}/.config/heroic/tools/proton/*/proton", "Heroic"),
        (f"{HOME}/.local/share/lutris/runners/proton/*/proton", "Lutris"),
    ]
    seen, out = set(), []
    for pattern, tag in sources:
        for path in sorted(glob.glob(pattern)):
            real = os.path.realpath(path)
            if real in seen:
                continue
            seen.add(real)
            out.append((f"{Path(path).parent.name}  [{tag}]", path))
    return out


def find_prefixes(libs):
    out = [("Shared  (" + str(SHARED) + ")", SHARED)]
    if PREFIXES_BASE.is_dir():
        for d in sorted(PREFIXES_BASE.iterdir()):
            if d.is_dir() and d != SHARED:
                out.append((f"Custom: {d.name}", d))

    names = {}
    for lib in libs:
        for acf in (lib / "steamapps").glob("appmanifest_*.acf"):
            text = acf.read_text(errors="replace")
            appid = re.search(r'"appid"\s+"(\d+)"', text)
            name = re.search(r'"name"\s+"([^"]*)"', text)
            if appid and name:
                names[appid.group(1)] = name.group(1)

    steam, seen = [], set()
    for lib in libs:
        for d in (lib / "steamapps/compatdata").glob("*"):
            if d.name in seen or not (d / "pfx").is_dir():
                continue
            seen.add(d.name)
            steam.append((f"Steam: {names.get(d.name, 'unknown')} ({d.name})", d))
    out += sorted(steam, key=lambda t: t[0].lower())
    return out


# ---------------------------------------------------------------------------
# config file (shell-sourceable, one assignment per line)
# ---------------------------------------------------------------------------

def load_config():
    cfg = {}
    if not CONFIG.is_file():
        return cfg
    for line in CONFIG.read_text().splitlines():
        m = re.match(r"^([A-Z_]+)=(.*)$", line)
        if not m:
            continue
        key, val = m.groups()
        if val.startswith("(") and val.endswith(")"):
            cfg[key] = shlex.split(val[1:-1])
        else:
            parts = shlex.split(val)
            cfg[key] = parts[0] if parts else ""
    return cfg


def write_config(shared, proton, prefix, enabled, disabled, terminal=""):
    q = lambda items: " ".join(shlex.quote(i) for i in items)
    text = (
        "# Generated by proton-launch-config.py - edit through the GUI\n"
        f"SHARED_PREFIX={'true' if shared else 'false'}\n"
        f"PROTON={shlex.quote(proton)}\n"
        f"PREFIX={shlex.quote(prefix)}\n"
        f"TERMINAL_CMD={shlex.quote(terminal)}\n"
        f"DLL_OVERRIDES=({q(enabled)})\n"
        f"DLL_OVERRIDES_OFF=({q(disabled)})\n"
    )
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG.with_suffix(".tmp")
    tmp.write_text(text)
    tmp.replace(CONFIG)


def load_sandbox():
    cfg = json.loads(json.dumps(SANDBOX_DEFAULTS))
    try:
        user = json.loads(SANDBOX_CONFIG.read_text())
    except (OSError, ValueError):
        user = {}
    for k, v in (user.items() if isinstance(user, dict) else []):
        if k in ("limits", "gamepads") and isinstance(v, dict):
            cfg[k].update(v)
        elif k in cfg:
            cfg[k] = v
    return cfg


def load_games():
    try:
        d = json.loads(GAMES_CONFIG.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def write_games(d):
    GAMES_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    tmp = GAMES_CONFIG.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=2, sort_keys=True))
    tmp.replace(GAMES_CONFIG)


def write_sandbox(cfg):
    SANDBOX_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    tmp = SANDBOX_CONFIG.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2))
    tmp.replace(SANDBOX_CONFIG)


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------

class LimitsEditor(QWidget):
    """RAM / swap / CPU / task limits. Unchecked = unlimited."""

    def __init__(self, limits):
        super().__init__()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)

        row = QHBoxLayout()
        self.mem_on = QCheckBox("Limit RAM to")
        self.mem = QLineEdit()
        self.mem.setPlaceholderText("80%  or  8G")
        self.mem.setMaximumWidth(110)
        self.mem.setValidator(QRegularExpressionValidator(r"((100|[1-9]\d?)%)|(\d+(\.\d+)?[KMGTkmgt])"))
        self.mem.setToolTip("Percent of installed RAM (80%) or an absolute size (8G, 512M)")
        row.addWidget(self.mem_on)
        row.addWidget(self.mem)
        row.addStretch()
        lay.addLayout(row)
        self.swap = QCheckBox("Never use swap  (otherwise a runaway program can thrash your disk)")
        lay.addWidget(self.swap)

        row = QHBoxLayout()
        self.cpu_on = QCheckBox("Limit CPU to")
        self.cpu = QDoubleSpinBox()
        self.cpu.setRange(0.1, 256)
        self.cpu.setDecimals(1)
        self.cpu.setSingleStep(0.5)
        self.cpu.setSuffix(" cores")
        row.addWidget(self.cpu_on)
        row.addWidget(self.cpu)
        row.addStretch()
        lay.addLayout(row)

        row = QHBoxLayout()
        self.tasks_on = QCheckBox("Limit processes + threads to")
        self.tasks = QSpinBox()
        self.tasks.setRange(16, 1000000)
        self.tasks.setToolTip("Stops fork bombs. Games use a few hundred threads.")
        row.addWidget(self.tasks_on)
        row.addWidget(self.tasks)
        row.addStretch()
        lay.addLayout(row)

        self.mem_on.toggled.connect(self._sync)
        self.cpu_on.toggled.connect(self._sync)
        self.tasks_on.toggled.connect(self._sync)
        self.set_values(limits)

    def _sync(self):
        self.mem.setEnabled(self.mem_on.isChecked())
        self.swap.setEnabled(self.mem_on.isChecked())
        self.cpu.setEnabled(self.cpu_on.isChecked())
        self.tasks.setEnabled(self.tasks_on.isChecked())

    def set_values(self, lim):
        self.mem_on.setChecked(bool(lim.get("memory")))
        self.mem.setText(lim.get("memory") or "80%")
        self.swap.setChecked(bool(lim.get("no_swap", True)))
        self.cpu_on.setChecked(bool(lim.get("cpu")))
        self.cpu.setValue((lim.get("cpu") or 400) / 100)
        self.tasks_on.setChecked(bool(lim.get("tasks")))
        self.tasks.setValue(lim.get("tasks") or 4096)
        self._sync()

    def values(self):
        mem = None
        if self.mem_on.isChecked():
            if not self.mem.hasAcceptableInput():
                raise ValueError("The RAM limit must look like 80% or 8G.")
            mem = self.mem.text().upper()
        return {"memory": mem, "no_swap": self.swap.isChecked(),
                "cpu": round(self.cpu.value() * 100) if self.cpu_on.isChecked() else None,
                "tasks": self.tasks.value() if self.tasks_on.isChecked() else None}


class GamepadBox(QGroupBox):
    """Global: which gamepads sandboxed programs may use (kept by identity, not /dev/input/eventN)."""

    def __init__(self, cfg):
        super().__init__("Gamepads  (all sandboxed programs)")
        lay = QVBoxLayout(self)
        self.enabled = QCheckBox("Expose the checked gamepads to sandboxed programs")
        self.enabled.setChecked(bool(cfg["enabled"]))
        self.list = QListWidget()
        self.list.setMaximumHeight(120)
        self.hid = QCheckBox("Also expose raw HID (hidraw): needed for some DualSense / Switch Pro features")
        self.hid.setChecked(bool(cfg["hidraw"]))
        note = QLabel("Devices are fixed when a program starts, so connect the pad first. "
                      "Keyboards, and pads that also act as a keyboard, are never exposed.")
        note.setWordWrap(True)
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self.refresh)
        for w in (self.enabled, self.list, self.hid, note):
            lay.addWidget(w)
        lay.addWidget(refresh, 0, Qt.AlignLeft)
        self.list.setEnabled(self.enabled.isChecked())
        self.hid.setEnabled(self.enabled.isChecked())
        self.enabled.toggled.connect(self.list.setEnabled)
        self.enabled.toggled.connect(self.hid.setEnabled)
        self._remembered = [(d["name"], d["vendor"], d["product"]) for d in cfg["devices"]]
        self.refresh(first=True)

    def _checked(self):
        out = []
        for i in range(self.list.count()):
            it = self.list.item(i)
            if it.checkState() == Qt.Checked:
                out.append(it.data(Qt.UserRole))
        return out

    def refresh(self, first=False):
        wanted = set(self._remembered if first else self._checked())
        self.list.clear()
        seen = set()
        for d in proton_gamepads.discover():
            ident = (d["name"], d["vendor"], d["product"])
            if ident in seen:               # two identical pads are exposed together
                continue
            seen.add(ident)
            it = QListWidgetItem(f"{d['name']}  ({d['vendor']}:{d['product']})")
            it.setData(Qt.UserRole, ident)
            if d["keyboard_like"]:
                it.setText(it.text() + "  - also acts as a keyboard, cannot be exposed")
                it.setFlags(it.flags() & ~(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable))
            else:
                it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
                it.setCheckState(Qt.Checked if ident in wanted else Qt.Unchecked)
            self.list.addItem(it)
        for ident in sorted(wanted - seen):  # selected earlier but not plugged in right now
            it = QListWidgetItem(f"{ident[0]}  ({ident[1]}:{ident[2]})  - not connected")
            it.setData(Qt.UserRole, ident)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Checked)
            self.list.addItem(it)

    def values(self):
        return {"enabled": self.enabled.isChecked(), "hidraw": self.hid.isChecked(),
                "devices": [{"name": n, "vendor": v, "product": p} for n, v, p in self._checked()]}


class NetRulesDialog(QDialog):
    """Per-program network rules the sandbox prompt saved ("always allow/deny")."""

    def __init__(self, parent=None):
        super().__init__(parent)
        import proton_netgate          # same folder; no Qt dependency
        self.gate = proton_netgate
        self.setWindowTitle("Sandbox network rules")
        self.resize(520, 420)
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("Saved answers from the sandbox's network prompt, per program."))
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Program / destination", "Rule"])
        self.tree.setColumnWidth(0, 380)
        lay.addWidget(self.tree, 1)
        row = QHBoxLayout()
        rm = QPushButton("Remove selected")
        rm.clicked.connect(self.remove_selected)
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        row.addWidget(rm)
        row.addStretch()
        row.addWidget(close)
        lay.addLayout(row)
        self.reload()

    def reload(self):
        self.tree.clear()
        for exe, rules in sorted(self.gate.load_rules().items()):
            top = QTreeWidgetItem([exe, ""])
            top.setFlags(top.flags() & ~Qt.ItemIsSelectable)
            self.tree.addTopLevelItem(top)
            for kind in ("allow", "deny"):
                for key in rules.get(kind, []):
                    child = QTreeWidgetItem([key, kind])
                    child.setData(0, Qt.UserRole, (exe, kind, key))
                    top.addChild(child)
            top.setExpanded(True)

    def remove_selected(self):
        for item in self.tree.selectedItems():
            data = item.data(0, Qt.UserRole)
            if data:
                self.gate.remove_rule(*data)
        self.reload()


class DllRow(QWidget):
    def __init__(self, name, flags, enabled, on_remove):
        super().__init__()
        self.name = name
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)

        self.check = QCheckBox(name)
        self.check.setChecked(enabled)
        self.mode = QComboBox()
        for f, label in MODES:
            self.mode.addItem(label, f)
        idx = self.mode.findData(flags)
        if idx < 0:  # flags from a hand-edited config
            self.mode.addItem(flags, flags)
            idx = self.mode.count() - 1
        self.mode.setCurrentIndex(idx)

        rm = QToolButton()
        rm.setIcon(QIcon.fromTheme("list-remove"))
        rm.setText("-")
        rm.setToolTip("Remove")
        rm.clicked.connect(lambda: on_remove(self))

        lay.addWidget(self.check, 1)
        lay.addWidget(self.mode)
        lay.addWidget(rm)

    def entry(self):
        return f"{self.name}={self.mode.currentData()}"


class ElidedLabel(QLabel):
    """One line, never wraps and never changes the layout: long text is cut with … and shown in full as a tooltip."""

    def __init__(self, text=""):
        super().__init__()
        self._full = ""
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.setMinimumWidth(40)
        self.setText(text)

    def setText(self, text):
        self._full = text
        self.setToolTip(text)
        self._elide()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._elide()

    def _elide(self):
        QLabel.setText(self, self.fontMetrics().elidedText(self._full, Qt.ElideRight, max(10, self.width())))


class ConfigDialog(QDialog):
    def __init__(self, exe=None):
        super().__init__()
        self.setWindowTitle("Proton Launch Settings")
        self.setAcceptDrops(True)
        self.resize(600, 820)
        self.exe = os.path.realpath(exe) if exe else None

        cfg = load_config()
        libs = steam_libraries()

        # two tabs, each scrolls; Save/Cancel stay pinned at the bottom
        outer = QVBoxLayout(self)
        self.tabs = QTabWidget()
        outer.addWidget(self.tabs, 1)

        def tab(title):
            page = QScrollArea()
            page.setWidgetResizable(True)
            page.setFrameShape(QFrame.NoFrame)
            page.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)       # a scrollbar that comes and goes would shift everything
            page.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            content = QWidget()
            page.setWidget(content)
            self.tabs.addTab(page, title)
            lay = QVBoxLayout(content)
            lay.setContentsMargins(10, 10, 10, 10)
            lay.setSpacing(10)
            return lay

        # settings that follow a program (Graphics / Performance / Compatibility) have a scope bar
        self.store = pp.load_store()
        self.def_prof = pp.defaults_profile(self.store)
        self.prog_diff = pp.sanitize(self.store["programs"].get(self.exe, {})) if self.exe else {}
        self.scope = "defaults"
        self.pp = ProfilePanels(find_runners(libs), [(l, str(pth)) for l, pth in find_prefixes(libs)])
        self._build_search()
        self.bar = self._scope_bar()                  # one permanent header row: search | scope | preset
        outer.insertWidget(0, self.bar)
        self._hint_bar()
        general = tab("General")
        for page, title in ((self.pp.graphics[0], "Graphics"), (self.pp.performance[0], "Performance"),
                            (self.pp.compat[0], "Compatibility")):
            self.tabs.addTab(page, title)
        if not self.exe:
            self.pp.load(self.def_prof)
        sandbox = tab("Sandbox")
        root = general

        # --- runner -------------------------------------------------------
        box = QGroupBox("Proton runner")
        lay = QVBoxLayout(box)
        self.runner = QComboBox()
        for label, path in find_runners(libs):
            self.runner.addItem(label, path)
        self._select(self.runner, cfg.get("PROTON"), "Custom", real=True,
                     default_text="Proton - Experimental")
        lay.addWidget(self.runner)
        root.addWidget(box)

        # --- prefix -------------------------------------------------------
        box = QGroupBox("Prefix")
        lay = QVBoxLayout(box)
        self.shared = QCheckBox("Shared prefix (off = separate prefix per game)")
        self.shared.setChecked(cfg.get("SHARED_PREFIX", "true") == "true")
        self.prefix = QComboBox()
        for label, path in find_prefixes(libs):
            self.prefix.addItem(label, str(path))
        self._select(self.prefix, cfg.get("PREFIX"), "Other")
        for combo in (self.runner, self.prefix):      # long paths must not widen the whole tab
            combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(20)
        self.shared.toggled.connect(self.prefix.setEnabled)
        self.prefix.setEnabled(self.shared.isChecked())

        lay.addWidget(self.shared)
        lay.addWidget(self.prefix)
        root.addWidget(box)

        # --- terminal -----------------------------------------------------
        box = QGroupBox("Terminal  (shows the launch monitor)")
        lay = QVBoxLayout(box)
        self.term = QComboBox()
        self.term.addItem("Automatic (system default terminal)", "")
        for name in pp.installed_terminals():
            self.term.addItem(name, name)
        self.term.addItem("Custom command...", "custom")
        self.term_edit = QLineEdit()
        self.term_edit.setPlaceholderText("e.g. kitty   or   alacritty -e")
        self.term_edit.setProperty("searchName", "Custom terminal command")
        cur = cfg.get("TERMINAL_CMD", "")
        i = self.term.findData(cur)
        if cur and i < 0:
            self.term.setCurrentIndex(self.term.findData("custom"))
            self.term_edit.setText(cur)
        else:
            self.term.setCurrentIndex(max(0, i))
        self.term.currentIndexChanged.connect(self._term_changed)
        self.term_edit.textChanged.connect(self._refresh_check)
        lay.addWidget(self.term)
        lay.addWidget(self.term_edit)
        lay.addWidget(QLabel("A bare name gets the right 'run this command' flag added for known terminals."))
        root.addWidget(box)
        self.check_box = QGroupBox("System check")
        lay = QVBoxLayout(self.check_box)
        self.check_label = QLabel()
        self.check_label.setWordWrap(True)
        self.check_label.setTextFormat(Qt.RichText)
        chk = QScrollArea()
        chk.setWidgetResizable(True)
        chk.setFrameShape(QFrame.NoFrame)
        chk.setFixedHeight(96)                          # the same height whether there are 0 or 8 messages
        chk.setWidget(self.check_label)
        self.check_label.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        lay.addWidget(chk)
        root.addWidget(self.check_box)
        self.runner.currentIndexChanged.connect(self._refresh_check)
        self._term_changed()

        # --- sandbox tab --------------------------------------------------
        root = sandbox
        intro = QLabel("These settings apply only to Run with Proton (Sandboxed).")
        intro.setWordWrap(True)
        root.addWidget(intro)
        sb = load_sandbox()
        box = QGroupBox("Isolation and display")
        lay = QVBoxLayout(box)
        self.sb_net = QComboBox()
        self.sb_net.addItem("Network: ask before every new destination", "gated")
        self.sb_net.addItem("Network: none at all", "off")
        self.sb_net.setCurrentIndex(max(0, self.sb_net.findData(sb["network"])))
        self.sb_dir = QComboBox()
        self.sb_dir.addItem("Program's own folder: read-only", "ro")
        self.sb_dir.addItem("Program's own folder: writes diverted into the sandbox", "divert")
        self.sb_dir.addItem("Program's own folder: read-write (writes the real folder)", "rw")
        self.sb_dir.setCurrentIndex(max(0, self.sb_dir.findData(sb["game_dir"])))
        self.sb_audio = QCheckBox("Audio  (the program could also record from your microphone)")
        self.sb_audio.setChecked(bool(sb["audio"]))
        self.sb_wm = QComboBox()
        self.sb_wm.addItem("Window borders: automatic (openbox, icewm, fluxbox...)", "auto")
        self.sb_wm.addItem("Window borders: none", "none")
        for wm in ("openbox", "icewm", "fluxbox", "marco", "metacity", "matchbox-window-manager", "twm"):
            if shutil.which(wm):
                self.sb_wm.addItem(f"Window borders: {wm}", wm)
        i = self.sb_wm.findData(sb.get("window_manager", "auto"))
        if i < 0:
            self.sb_wm.addItem(f"Window borders: {sb['window_manager']}", sb["window_manager"])
            i = self.sb_wm.count() - 1
        self.sb_wm.setCurrentIndex(i)
        self.sb_wm.setToolTip("A small window manager inside the sandbox's private screen, so windows the program opens "
                              "(a browser, say) get title bars and can be moved and closed.")
        disp = QHBoxLayout()
        disp.addWidget(QLabel("Game resolution"))
        screens = [(round(s.size().width() * s.devicePixelRatio()), round(s.size().height() * s.devicePixelRatio()))
                   for s in QGuiApplication.screens()]
        big = max(screens, key=lambda z: z[0] * z[1]) if screens else None
        self.sb_res = QComboBox()
        self.sb_res.addItem(f"Native: biggest monitor ({big[0]}x{big[1]})" if big
                            else "Native: biggest monitor", "native")
        presets = ("3840x2160", "2560x1440", "1920x1080", "1600x900", "1280x720")
        for r in presets:
            self.sb_res.addItem(r, r)
        self.sb_res.addItem("Custom...", "custom")
        self.sb_res.setToolTip("The size of the private screen the game sees. Native is re-detected on "
                               "every launch, so it follows monitor changes.")
        self.sb_size = QLineEdit()
        self.sb_size.setPlaceholderText("WIDTHxHEIGHT")
        self.sb_size.setValidator(QRegularExpressionValidator(r"\d{3,5}x\d{3,5}"))
        self.sb_size.setMaximumWidth(110)
        self.sb_size.setProperty("searchSkip", True)
        self.sb_res.setProperty("searchName", "Game resolution (sandbox)")
        cur = sb["resolution"]
        if cur == "native" or not re.fullmatch(r"\d{3,5}x\d{3,5}", str(cur)):
            self.sb_res.setCurrentIndex(0)
        elif cur in presets:
            self.sb_res.setCurrentIndex(self.sb_res.findData(cur))
        else:
            self.sb_res.setCurrentIndex(self.sb_res.findData("custom"))
            self.sb_size.setText(cur)
        self.sb_size.setVisible(self.sb_res.currentData() == "custom")
        self.sb_res.currentIndexChanged.connect(
            lambda: self.sb_size.setVisible(self.sb_res.currentData() == "custom"))
        self.sb_full = QCheckBox("Fullscreen")
        self.sb_full.setChecked(bool(sb["fullscreen"]))
        disp.addWidget(self.sb_res)
        disp.addWidget(self.sb_size)
        disp.addWidget(self.sb_full)
        disp.addStretch()
        rules = QPushButton("Network rules...")
        rules.clicked.connect(lambda: NetRulesDialog(self).exec())
        for w in (self.sb_net, self.sb_dir, self.sb_audio, self.sb_wm):
            lay.addWidget(w)
        lay.addLayout(disp)
        lay.addWidget(rules, 0, Qt.AlignLeft)
        root.addWidget(box)

        self.pads = GamepadBox(sb["gamepads"])
        root.addWidget(self.pads)

        box = QGroupBox("Resource limits  (defaults for all sandboxed programs)")
        lay = QVBoxLayout(box)
        self.limits = LimitsEditor(sb["limits"])
        lay.addWidget(self.limits)
        lay.addWidget(QLabel("Enforced with systemd. If it can't be enforced, the program is not launched."))
        root.addWidget(box)

        self.game_box = QGroupBox()
        lay = QVBoxLayout(self.game_box)
        self.game_path = QLabel()
        self.game_path.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.game_path.setWordWrap(True)
        lay.addWidget(self.game_path)
        self.game_custom = QCheckBox("Use custom resource limits for this program")
        self.game_limits = LimitsEditor(dict(sb["limits"]))
        self.game_custom.toggled.connect(self.game_limits.setEnabled)
        lay.addWidget(self.game_custom)
        lay.addWidget(self.game_limits)
        root.addWidget(self.game_box)
        self._sb_limits = sb["limits"]
        self._fill_game_box()

        sandbox.addStretch(1)

        # --- dll overrides (general tab) ----------------------------------
        root = general
        box = QGroupBox("Wine DLL overrides")
        lay = QVBoxLayout(box)
        self.rows_layout = QVBoxLayout()
        self.rows_layout.setContentsMargins(4, 4, 4, 4)
        self.rows_layout.addStretch()
        holder = QWidget()
        holder.setLayout(self.rows_layout)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setMinimumHeight(150)
        scroll.setWidget(holder)
        lay.addWidget(scroll, 1)

        add = QHBoxLayout()
        self.dll_edit = QLineEdit()
        self.dll_edit.setPlaceholderText("DLL name, e.g. winhttp")
        self.dll_edit.returnPressed.connect(self.add_from_edit)
        add_btn = QToolButton()
        add_btn.setIcon(QIcon.fromTheme("list-add"))
        add_btn.setText("+")
        add_btn.clicked.connect(self.add_from_edit)
        add.addWidget(self.dll_edit, 1)
        add.addWidget(add_btn)
        lay.addLayout(add)
        root.addWidget(box, 1)

        self.rows = []
        if "DLL_OVERRIDES" in cfg or "DLL_OVERRIDES_OFF" in cfg:
            for e in cfg.get("DLL_OVERRIDES", []):
                self.add_row(*e.partition("=")[::2], True)
            for e in cfg.get("DLL_OVERRIDES_OFF", []):
                self.add_row(*e.partition("=")[::2], False)
        else:
            self.add_row("winhttp", "n,b", True)

        self.tools = ToolsPanel(self._tools_ctx)
        self.tabs.insertTab(1, self.tools.library_page, "Library")      # next to General, not buried in Tools
        self.tabs.addTab(self.tools, "Tools")
        self.procs = ProcsPanel(self._tools_ctx)
        self.tabs.addTab(self.procs, "Running")
        self.tabs.currentChanged.connect(self._tab_changed)
        self._tab_changed()

        # --- bottom bar: live-save status, launch, close -------------------------
        self.status = ElidedLabel("✔ Changes are saved automatically" if self.exe else
                                  "Editing the defaults for all programs. Pick a program, or drop an .exe here, for its own settings.")
        self.launch_btn = QPushButton("Launch")
        self.launch_btn.setToolTip("Starts the program now, using the settings shown here")
        self.launch_btn.clicked.connect(lambda: self.launch_now(False))
        self.launch_sb_btn = QPushButton("Launch sandboxed")
        self.launch_sb_btn.clicked.connect(lambda: self.launch_now(True))
        close = QPushButton("Close")
        close.setToolTip("Nothing to save: every change is already written")
        close.clicked.connect(self.accept)
        bar = QHBoxLayout()
        bar.addWidget(self.status, 1)
        self.launch_row = QWidget()
        lr = QHBoxLayout(self.launch_row)
        lr.setContentsMargins(0, 0, 0, 0)
        lr.addWidget(self.launch_btn)
        lr.addWidget(self.launch_sb_btn)
        self.launch_row.setEnabled(bool(self.exe))
        self.launch_row.setToolTip("" if self.exe else "Open the settings for a program, or drop an exe on this window, to launch it from here.")
        bar.addWidget(self.launch_row)
        bar.addWidget(close)
        outer.addLayout(bar)
        tab_icons(self.tabs)
        tab_icons(self.tools.tabs)
        apply_icons(self)
        self.pp.changed.connect(self._refresh_check)
        self._restore_ui()
        self._saved_fp = json.dumps(self._collect(), sort_keys=True, default=str)
        self._autosave = QTimer(self)
        self._autosave.timeout.connect(self.flush)
        self._autosave.start(500)
        self.finished.connect(self._save_ui)

    # -- helpers -----------------------------------------------------------

    @staticmethod
    def _select(combo, wanted, tag, real=False, default_text=None):
        """Select `wanted` in combo; append it as an extra item if unknown."""
        norm = os.path.realpath if real else (lambda p: p)
        if wanted:
            for i in range(combo.count()):
                if norm(combo.itemData(i)) == norm(wanted):
                    combo.setCurrentIndex(i)
                    return
            combo.addItem(f"{tag}: {wanted}", wanted)
            combo.setCurrentIndex(combo.count() - 1)
        elif default_text:
            for i in range(combo.count()):
                if default_text in combo.itemText(i):
                    combo.setCurrentIndex(i)
                    return

    def add_row(self, name, flags, enabled):
        row = DllRow(name, flags, enabled, self.remove_row)
        self.rows.append(row)
        apply_icons(row)
        self.rows_layout.insertWidget(self.rows_layout.count() - 1, row)

    def remove_row(self, row):
        self.rows.remove(row)
        row.setParent(None)
        row.deleteLater()

    def add_from_edit(self):
        name = re.sub(r"\.dll$", "", self.dll_edit.text().strip(), flags=re.I)
        if not name:
            return
        if any(r.name == name for r in self.rows):
            QMessageBox.information(self, "Already listed", f"'{name}' is already in the list.")
            return
        self.add_row(name, "n,b", True)
        self.dll_edit.clear()

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        for u in e.mimeData().urls():
            if u.isLocalFile():
                path = u.toLocalFile()
                if os.path.isfile(path) and self.tabs.tabText(self.tabs.currentIndex()) not in ("Library", "Tools"):
                    self.retarget(path)
                else:
                    self.tools.dropped(path)
                break

    # -- terminal / system check -------------------------------------------

    def _terminal_value(self):
        v = self.term.currentData()
        return self.term_edit.text().strip() if v == "custom" else v

    def _term_changed(self):
        self.term_edit.setVisible(self.term.currentData() == "custom")
        self._refresh_check()

    def _refresh_check(self, *_):
        items = pp.preflight(self.runner.currentData() or "", self._terminal_value())
        try:
            prof = {**pp.DEFAULTS, **self.pp.dump()}
            res = getattr(self, "sb_res", None)
            rv = res.currentData() if res else "native"
            if rv == "custom":
                rv = self.sb_size.text()
            items += [("warn", t) for t in pa.sanity(prof, rv)]
        except (ValueError, AttributeError, KeyError):
            pass
        shown = [(l, t) for l, t in items if l != "info"]
        icon = {"error": "⛔", "warn": "⚠"}
        html = "<br>".join(f"{icon[l]} {t}" for l, t in shown)
        opt = [t for l, t in items if l == "info"]
        if opt:
            self.check_label.setToolTip("Optional tools:\n" + "\n".join(opt))
            html += ("<br>" if html else "") + f"<i>{len(opt)} optional tool(s) not installed (hover for the list)</i>"
        self.check_label.setText(html or "✔ Everything needed is installed.")

    # -- remembered window state ---------------------------------------------

    UI_FILE = pp.CONF / "ui.json"

    def _restore_ui(self):
        try:
            d = json.loads(self.UI_FILE.read_text())
        except (OSError, ValueError):
            return
        if isinstance(d.get("size"), list) and len(d["size"]) == 2:
            w, h = (int(x) for x in d["size"])
            self.resize(max(500, w), max(400, h))
        for i in range(self.tabs.count()):
            if self.tabs.tabText(i) == d.get("tab"):
                self.tabs.setCurrentIndex(i)
        for i in range(self.tools.tabs.count()):
            if self.tools.tabs.tabText(i) == d.get("tools_tab"):
                self.tools.tabs.setCurrentIndex(i)

    def _save_ui(self, *_):
        try:
            self.UI_FILE.parent.mkdir(parents=True, exist_ok=True)
            self.UI_FILE.write_text(json.dumps({"size": [self.width(), self.height()],
                                               "tab": self.tabs.tabText(self.tabs.currentIndex()),
                                               "tools_tab": self.tools.tabs.tabText(self.tools.tabs.currentIndex())}))
        except OSError:
            pass

    # -- settings search --------------------------------------------------------

    def _build_search(self):
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search settings...  (e.g. frame rate, locale, network)")
        self.search.setClearButtonEnabled(True)
        self.search.addAction(QIcon.fromTheme("edit-find"), QLineEdit.LeadingPosition)
        self.search.textChanged.connect(self._search)
        self.results = QListWidget(self)             # floats over the window: showing it moves nothing
        self.results.setFrameShape(QFrame.StyledPanel)
        self.results.setAutoFillBackground(True)
        self.results.hide()
        self.results.itemActivated.connect(self._goto)
        self.results.itemClicked.connect(self._goto)
        self.search.returnPressed.connect(lambda: self._goto(self.results.item(0)) if self.results.count() else None)
        self._index = None

    @staticmethod
    def _layout_of(layout, widget):
        """The (possibly nested) layout that directly holds `widget`, or None."""
        for i in range(layout.count()):
            it = layout.itemAt(i)
            if it.widget() is widget:
                return layout
            if it.layout():
                r = ConfigDialog._layout_of(it.layout(), widget)
                if r:
                    return r
        return None

    def _label_before(self, w):
        """Text of the QLabel placed directly before `w` in its row, if any."""
        host = w.parentWidget()
        lay = host.layout() if host else None
        found = self._layout_of(lay, w) if lay else None
        if found:
            for i in range(found.count()):
                if found.itemAt(i).widget() is w and i > 0:
                    prev = found.itemAt(i - 1).widget()
                    if isinstance(prev, QLabel) and prev.text().strip():
                        return prev.text().strip()
        return None

    def _build_index(self):
        """Only controls that can actually be changed: (path, name, widget, tab index)."""
        clean = lambda t: re.sub(r"<[^>]+>", "", t).replace("&", "").strip()
        title_of = lambda g: re.sub(r"\s*\(.*\)\s*$", "", g.title()).strip()
        compound = (RowList, LimitsEditor, GamepadBox, SizePicker)
        out, seen = [], set()
        for i in range(self.tabs.count()):
            tab = self.tabs.tabText(i)
            if tab in ("Library", "Tools"):
                continue
            page = self.tabs.widget(i)
            for w in page.findChildren(QWidget):
                is_field = isinstance(w, (QCheckBox, QComboBox, QLineEdit, QAbstractSpinBox)) or isinstance(w, compound)
                if not is_field:
                    continue
                if isinstance(w, QLineEdit) and isinstance(w.parentWidget(), (QComboBox, QAbstractSpinBox)):
                    continue                                     # the inner edit of a combo or spin box
                if w is self.search:
                    continue
                groups, inside, p = [], False, w.parentWidget()
                while p is not None and p is not page:
                    if isinstance(p, compound):
                        inside = True
                    if isinstance(p, QGroupBox):
                        groups.insert(0, p)
                    p = p.parentWidget()
                if inside:
                    continue                                     # parts of a list / editor are covered by the whole
                if w.property("searchSkip"):
                    continue
                name = clean(w.property("searchName") or "")
                explicit = bool(name)
                if not name and isinstance(w, QCheckBox):
                    name = clean(w.text())
                if not name and isinstance(w, GamepadBox):
                    name = title_of(w)
                if not name:
                    name = clean(self._label_before(w) or "")
                if not name and isinstance(w, QComboBox) and ":" in w.itemText(0):
                    name = w.itemText(0).split(":")[0].strip()
                if not name and groups:                          # unlabeled single control: the section is its name
                    name = title_of(groups[-1])
                    groups = groups[:-1]
                elif not name:
                    continue
                if isinstance(w, (RowList, LimitsEditor)) and not explicit and groups:
                    name = title_of(groups[-1])
                    groups = groups[:-1]
                gtitles = [t for t in (title_of(g) for g in groups) if t and t != name]
                path = "  ›  ".join([tab] + gtitles)
                if len(name) < 2 or (path, name) in seen:
                    continue
                seen.add((path, name))
                out.append((path, name, w, i))
        self._index = out

    def _search(self, q):
        q = q.strip().lower()
        self.results.clear()
        if len(q) < 2:
            self.results.hide()
            return
        if self._index is None:
            self._build_index()
        words = q.split()
        hits = [e for e in self._index if all(x in e[1].lower() for x in words)]
        hits.sort(key=lambda e: not any(t.startswith(words[0]) for t in re.split(r"\W+", e[1].lower())))
        if not hits:                                             # the section name, only when no field name matches
            hits = [e for e in self._index if all(x in e[0].lower() for x in words)]
        if not hits and len(q) >= 4:                             # typo tolerance, tight
            import difflib
            hits = [e for e in self._index
                    if any(difflib.SequenceMatcher(None, q, t).ratio() >= 0.8 for t in re.split(r"\W+", e[1].lower()) if t)]
        for path, name, w, i in hits[:25]:
            it = QListWidgetItem(f"{path}  ›  {name}")
            it.setData(Qt.UserRole, (i, w))
            self.results.addItem(it)
        self._place_results()

    def _place_results(self):
        n = self.results.count()
        if n == 0:
            self.results.hide()
            return
        top = self.search.mapTo(self, QPoint(0, self.search.height() + 2))
        row = max(20, self.results.sizeHintForRow(0))
        self.results.setGeometry(top.x(), top.y(), max(self.search.width(), 460), min(8, n) * row + 8)
        self.results.raise_()
        self.results.show()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if self.results.isVisible():
            self._place_results()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape and self.results.isVisible():      # first Esc only closes the results
            self.results.hide()
            return
        super().keyPressEvent(e)

    def _goto(self, item):
        if item is None:
            return
        i, w = item.data(Qt.UserRole)
        self.tabs.setCurrentIndex(i)
        p = w.parent()
        while p is not None:
            if isinstance(p, QScrollArea):
                p.ensureWidgetVisible(w, 0, 80)
            p = p.parent()
        old = w.styleSheet()
        w.setStyleSheet(old + f" {w.metaObject().className()} {{ background: rgba(255, 200, 0, 90); }}")
        QTimer.singleShot(1500, lambda: w.setStyleSheet(old))
        self.results.hide()

    # -- scope / presets ---------------------------------------------------

    def _scope_bar(self):
        bar = QWidget()
        h = QHBoxLayout(bar)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(8)
        h.addWidget(self.search, 3)
        self.scope_label = QLabel("Settings for")
        h.addWidget(self.scope_label)
        self.scope_box = QComboBox()
        self.scope_box.addItem("All programs (defaults)", "defaults")
        if self.exe:
            self.scope_box.addItem(os.path.basename(self.exe), "program")
            self.scope_box.setCurrentIndex(1)
        self.scope_box.currentIndexChanged.connect(self._scope_changed)
        self.scope_box.setMinimumContentsLength(14)
        self.scope_box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        h.addWidget(self.scope_box, 2)
        self.pick_btn = QPushButton("Program…")
        self.pick_btn.setToolTip("Choose a Windows program to edit settings for, and to launch from here. "
                                 "You can also drop an .exe on this window.")
        self.pick_btn.clicked.connect(self._pick_program)
        h.addWidget(self.pick_btn)
        self.preset_box = QComboBox()
        self.preset_box.setMinimumContentsLength(12)
        self.preset_box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        for name, (desc, _) in pp.PRESETS.items():
            self.preset_box.addItem(name, name)
            self.preset_box.setItemData(self.preset_box.count() - 1, desc, Qt.ToolTipRole)
        self.apply_btn = apply_ = QPushButton("Apply preset")
        apply_.clicked.connect(self._apply_preset)
        h.addWidget(self.preset_box, 2)
        h.addWidget(apply_)
        if self.exe:
            self.scope = "program"
            base = {**pp.DEFAULTS, **pp.sanitize(self.def_prof)}
            self.pp.load({**base, **self.prog_diff})
        return bar

    def _dump_scope(self):
        cur = self.pp.dump()
        if self.scope == "defaults":
            self.def_prof = {**pp.DEFAULTS, **cur}
        else:
            self.prog_diff = pp.diff(cur, self.def_prof)

    def _scope_changed(self):
        try:
            self._dump_scope()
        except ValueError as e:
            QMessageBox.warning(self, "Invalid setting", str(e))
            self.scope_box.blockSignals(True)
            self.scope_box.setCurrentIndex(self.scope_box.findData(self.scope))
            self.scope_box.blockSignals(False)
            return
        self.scope = self.scope_box.currentData()
        self.pp.load(self.def_prof if self.scope == "defaults" else {**self.def_prof, **self.prog_diff})
        self._tab_changed()

    def _hint_bar(self):
        self._hint_dismissed = False
        self._suggestion = pa.suggestion_for(self.exe) if self.exe else None

    def _apply_preset(self, quiet=False):
        name = self.preset_box.currentData()
        try:
            cur = self.pp.dump()
        except ValueError as e:
            return QMessageBox.warning(self, "Invalid setting", str(e))
        _, vals = pp.PRESETS[name]
        self.pp.load({**cur, **vals} if name != "Default" else dict(pp.DEFAULTS))
        if not quiet:
            QMessageBox.information(self, name, pp.PRESETS[name][0] + "\n\nReview the tabs, then press Save.")

    def _tab_changed(self, *_):
        """Nothing appears or disappears here. Controls that don't apply to this tab are greyed out, and the
        notice row only changes its text."""
        on = self.tabs.currentWidget() in (self.pp.graphics[0], self.pp.performance[0], self.pp.compat[0])
        for w in (self.scope_label, self.scope_box, self.preset_box, self.apply_btn):
            w.setEnabled(on)
        why = "" if on else "Scope and presets apply to the Graphics, Performance and Compatibility tabs."
        for w in (self.scope_label, self.scope_box, self.preset_box, self.apply_btn):
            w.setToolTip(why if w is not self.preset_box else (why or w.toolTip()))
        # a suggested preset is marked inside the preset list itself: no extra row, nothing moves
        sug = self._suggestion[0] if (self._suggestion and self.scope == "program") else None
        for i in range(self.preset_box.count()):
            name = self.preset_box.itemData(i)
            self.preset_box.setItemText(i, f"{name}  (suggested)" if name == sug else name)
        if sug and on:
            self.preset_box.setToolTip(f"Suggested for this program: {sug} ({self._suggestion[1]})")

    def _tools_ctx(self):
        return {"exe": self.exe, "runner": self.runner.currentData() or "", "wine_bin": self.pp.get["wine_bin"](),
                "prefix": self.prefix.currentData(), "prefixes": [(self.prefix.itemText(i), self.prefix.itemData(i)) for i in range(self.prefix.count())],
                "add_overrides": self._add_overrides, "edit": self.retarget,
                "patch": self._patch_profile, "unpatch": self._unpatch_profile}

    def _add_overrides(self, entries):
        have = {r.value().partition("=")[0] for r in self.pp.overrides.rows if r.value()}
        for e in entries:
            if e.partition("=")[0] not in have:
                self.pp.overrides.add(e)

    # -- save --------------------------------------------------------------

    # -- saving: every change is written as it happens ---------------------

    def _fill_game_box(self):
        self.game_box.setVisible(bool(self.exe))
        if not self.exe:
            return
        over = (load_games().get(self.exe) or {}).get("limits")
        self.game_box.setTitle(f"This program: {os.path.basename(self.exe)}")
        self.game_path.setText(self.exe)
        self.game_custom.setChecked(isinstance(over, dict))
        self.game_limits.set_values({**self._sb_limits, **(over if isinstance(over, dict) else {})})
        self.game_limits.setEnabled(self.game_custom.isChecked())

    def _collect(self):
        """Everything that gets written, as plain data. Raises ValueError for a value that can't be saved."""
        limits = self.limits.values()
        game = self.game_limits.values() if self.exe and self.game_custom.isChecked() else None
        self._dump_scope()
        res = self.sb_res.currentData()
        if res == "custom":
            res = self.sb_size.text() if self.sb_size.hasAcceptableInput() else "native"
        return {
            "cfg": [self.shared.isChecked(), self.runner.currentData(), self.prefix.currentData(),
                    [r.entry() for r in self.rows if r.check.isChecked()],
                    [r.entry() for r in self.rows if not r.check.isChecked()], self._terminal_value()],
            "sb": {"network": self.sb_net.currentData(), "audio": self.sb_audio.isChecked(),
                   "game_dir": self.sb_dir.currentData(), "window_manager": self.sb_wm.currentData(), "resolution": res,
                   "fullscreen": self.sb_full.isChecked(), "limits": limits, "gamepads": self.pads.values()},
            "defaults": pp.diff(self.def_prof, pp.DEFAULTS),
            "program": self.prog_diff if self.exe else None,
            "game": game,
        }

    def _write(self, d):
        write_config(*d["cfg"])
        write_sandbox(d["sb"])
        store = pp.load_store()
        store["defaults"] = d["defaults"]
        if self.exe:
            base = {**pp.DEFAULTS, **store["defaults"]}
            diff = pp.diff({**base, **d["program"]}, base)
            if diff:
                store["programs"][self.exe] = diff
            else:
                store["programs"].pop(self.exe, None)
        pp.save_store(store)
        if self.exe:
            games = load_games()
            entry = games.setdefault(self.exe, {})
            if d["game"] is not None:
                entry["limits"] = d["game"]
            else:
                entry.pop("limits", None)
            if not entry:
                del games[self.exe]
            write_games(games)

    def flush(self):
        """Write now if anything changed since the last write. Returns False when a value is invalid."""
        try:
            d = self._collect()
        except ValueError as e:
            self.status.setText(f"⚠ Not saved yet: {e}")
            self.status.setStyleSheet("color: #c0392b;")
            return False
        fp = json.dumps(d, sort_keys=True, default=str)
        if fp != self._saved_fp:
            try:
                self._write(d)
            except OSError as e:
                self.status.setText(f"⚠ Could not save: {e}")
                self.status.setStyleSheet("color: #c0392b;")
                return False
            self._saved_fp = fp
            self.status.setText("✔ Saved automatically at " + time.strftime("%H:%M:%S"))
            self.status.setStyleSheet("")
        elif self.status.styleSheet():          # an earlier error is gone
            self.status.setText("✔ All changes saved")
            self.status.setStyleSheet("")
        return True

    def _library_entry(self):
        return next((e for e in pp.load_store()["library"] if e.get("exe") == self.exe), None)

    def launch_now(self, sandbox):
        if not self.exe or not self.flush():
            return
        e = self._library_entry() or {}
        self.tools.launch(self.exe, e.get("prefix", ""), sandbox, e.get("terminal", True))
        self.status.setText(f"▶ Launched {os.path.basename(self.exe)}{' (sandboxed)' if sandbox else ''} "
                            "with the settings shown here")
        self.status.setStyleSheet("")

    def _patch_profile(self, exe, patch, fid=""):
        """A one-click fix from the crash helper: saved first, applied to the store, and shown here if it is the open program."""
        self.flush()
        prev = sm.apply_patch(exe, patch, fid)
        self._reload_program(exe)
        return prev

    def _unpatch_profile(self, exe):
        self.flush()
        h = sm.undo_last(exe)
        self._reload_program(exe)
        return h

    def _reload_program(self, exe):
        if self.exe and os.path.realpath(exe) == self.exe:
            self.prog_diff = pp.sanitize(pp.load_store()["programs"].get(self.exe, {}))
            if self.scope == "program":
                self.pp.load({**self.def_prof, **self.prog_diff})
            self._saved_fp = json.dumps(self._collect(), sort_keys=True, default=str)

    def _pick_program(self):
        start = os.path.dirname(self.exe) if self.exe else str(Path.home())
        f = QFileDialog.getOpenFileName(self, "Choose a program", start, "Windows programs (*.exe *.msi *.bat *.lnk);;All files (*)")[0]
        if f:
            self.retarget(f)

    def retarget(self, path):
        """A program was dropped on the window: edit its settings here (the previous one is already saved)."""
        path = os.path.realpath(path)
        if not self.flush() or path == self.exe:
            return
        store = pp.load_store()
        self.exe = path
        self.prog_diff = pp.sanitize(store["programs"].get(path, {}))
        self.scope = "program"
        if self.scope_box.count() == 1:
            self.scope_box.addItem(os.path.basename(path), "program")
        else:
            self.scope_box.setItemText(1, os.path.basename(path))
        self.scope_box.blockSignals(True)
        self.scope_box.setCurrentIndex(1)
        self.scope_box.blockSignals(False)
        self.pp.load({**self.def_prof, **self.prog_diff})
        self._suggestion = pa.suggestion_for(path)
        self._tab_changed()
        self._fill_game_box()
        self.launch_row.setEnabled(True)
        self.launch_row.setToolTip("")
        self._saved_fp = json.dumps(self._collect(), sort_keys=True, default=str)
        self._tab_changed()
        self.status.setText(f"Now editing {os.path.basename(path)}. Changes are saved as you make them; "
                            "press Launch to run it with these settings.")
        self.status.setStyleSheet("")

    def done(self, r):                          # Close / Esc / window X: nothing is left unsaved
        self.flush()
        super().done(r)


if __name__ == "__main__":
    app = QApplication(sys.argv)
    nowheel = NoComboWheel(app)
    app.installEventFilter(nowheel)
    sys.exit(0 if ConfigDialog(sys.argv[1] if len(sys.argv) > 1 else None).exec() else 1)
