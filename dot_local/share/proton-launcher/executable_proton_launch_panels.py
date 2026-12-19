#!/usr/bin/env python3
"""
Qt panels for the per-program settings (Graphics, Performance, Compatibility tabs).
Every control is bound to one key of proton_profile.DEFAULTS.
"""
import re

from PySide6.QtCore import QEvent, QObject, Qt, Signal
from PySide6.QtGui import QIcon, QRegularExpressionValidator
from PySide6.QtWidgets import (
    QAbstractButton, QCheckBox, QComboBox, QFileDialog, QFrame, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QScrollArea, QSpinBox, QToolButton, QVBoxLayout, QWidget,
)

import proton_profile as pp


class NoComboWheel(QObject):
    """App-wide: the mouse wheel never changes a combo box. The wheel event is handed to the parent instead,
    so the page scrolls as the user intended. Clicking or using the keyboard still works."""

    def eventFilter(self, obj, ev):
        if ev.type() == QEvent.Wheel and isinstance(obj, QComboBox):
            parent = obj.parentWidget()
            if parent is not None:
                from PySide6.QtWidgets import QApplication
                QApplication.sendEvent(parent, ev)
            return True
        return False

SIZE_PRESETS = ("3840x2160", "2560x1440", "1920x1080", "1600x900", "1280x960", "1280x720", "1024x768", "800x600", "640x480")
MODES = [("n,b", "native, then builtin"), ("n", "native only"), ("b,n", "builtin, then native"),
         ("b", "builtin only"), ("", "disabled")]
LOCALES = ["", "en_US.UTF-8", "ja_JP.UTF-8", "zh_CN.UTF-8", "zh_TW.UTF-8", "ko_KR.UTF-8", "ru_RU.UTF-8", "de_DE.UTF-8",
           "fr_FR.UTF-8", "es_ES.UTF-8", "pt_BR.UTF-8"]


# ---------------------------------------------------------------------------
# icons: names from the desktop's own icon theme (KDE Breeze etc.), first one that exists wins
# ---------------------------------------------------------------------------

TAB_ICONS = {
    "General": ("preferences-system", "configure"), "Library": ("applications-games", "view-list-details"),
    "Graphics": ("preferences-desktop-display", "video-display"), "Performance": ("speedometer", "utilities-system-monitor"),
    "Compatibility": ("preferences-system-windows", "wine", "application-x-executable"),
    "Sandbox": ("security-high", "security-medium", "lock"), "Running": ("utilities-system-monitor", "system-monitor", "speedometer"), "Tools": ("tools", "configure", "applications-utilities"),
    "Prefixes": ("folder", "drive-harddisk"), "Components": ("package", "download", "system-software-install"),
    "Install": ("system-software-install", "run-build-install"), "Wine tools": ("applications-utilities", "tools"),
    "Crash helper": ("tools-report-bug", "dialog-warning"),
}

# (lowercase part of the button text, icon names); the first matching row wins, so specific rows come first
BUTTON_ICONS = [
    ("relaunch", ("view-refresh", "media-playback-start")), ("copy launch command", ("edit-copy", "edit-paste")),
    ("game folder", ("folder-open", "document-open-folder")), ("prefix folder", ("folder-open", "document-open-folder")),
    ("clear", ("edit-clear", "edit-delete")), ("install ", ("system-software-install", "go-down")),
    ("launch sandboxed", ("security-high", "media-playback-start")), ("launch", ("media-playback-start", "system-run")),
    ("run sandboxed", ("security-high", "media-playback-start")), ("run installer", ("media-playback-start", "system-run")),
    ("run a program", ("system-run", "media-playback-start")),
    ("remove menu shortcut", ("edit-delete", "list-remove")), ("create menu shortcut", ("insert-link", "emblem-link", "document-new")),
    ("add to library", ("list-add", "bookmark-new")), ("find the new programs", ("edit-find", "system-search")),
    ("download and install", ("download", "go-down")), ("install from file", ("document-open", "document-import")),
    ("uninstall programs", ("list-remove", "edit-delete")), ("uninstall", ("edit-delete", "list-remove")),
    ("check versions", ("view-refresh", "reload")), ("refresh", ("view-refresh", "reload")),
    ("settings", ("configure", "preferences-system")), ("apply preset", ("dialog-ok-apply", "dialog-ok")),
    ("network rules", ("network-firewall", "security-medium", "network-wired")), ("scan", ("edit-find", "system-search")),
    ("open log folder", ("folder-open", "document-open-folder")), ("open folder", ("folder-open", "document-open-folder")),
    ("back up", ("document-save", "document-export")), ("restore", ("document-revert", "document-import", "document-open")),
    ("clone", ("edit-copy", "document-duplicate")), ("reset", ("edit-undo", "document-revert", "view-refresh")),
    ("delete", ("edit-delete", "list-remove")), ("remove", ("edit-delete", "list-remove")), ("✕", ("edit-delete", "list-remove")),
    ("close", ("window-close", "dialog-close")), ("cancel", ("dialog-cancel", "window-close")), ("save", ("document-save", "dialog-ok-apply")),
    ("new", ("document-new", "list-add")), ("add", ("list-add",)), ("browse", ("document-open", "folder-open")),
    ("wine configuration", ("configure", "preferences-system")), ("registry", ("document-edit", "accessories-text-editor", "view-list-details", "configure")),
    ("control panel", ("preferences-system", "configure")), ("task manager", ("utilities-system-monitor", "ksysguard")),
    ("file explorer", ("system-file-manager", "folder")), ("restart prefix", ("system-reboot", "view-refresh")),
    ("stop everything", ("process-stop", "media-playback-stop")), ("winetricks", ("applications-utilities", "tools")),
    ("protontricks", ("applications-utilities", "tools")), ("…", ("document-open", "folder-open")), ("...", ("document-open", "folder-open")),
]


def themed(names):
    for n in names:
        ic = QIcon.fromTheme(n)
        if not ic.isNull():
            return ic
    return QIcon()


def apply_icons(root):
    """Give every button under `root` a themed icon chosen by its label. Missing theme icons are skipped silently."""
    for b in root.findChildren(QAbstractButton):
        if isinstance(b, QCheckBox) or not b.icon().isNull():
            continue
        text = b.text().replace("&", "").strip().lower()
        if text in ("+", "-"):
            ic = themed(("list-add",) if text == "+" else ("list-remove", "edit-delete"))
            if not ic.isNull():
                b.setIcon(ic)
                b.setText("")
            continue
        for key, names in BUTTON_ICONS:
            if key in text:
                ic = themed(names)
                if not ic.isNull():
                    b.setIcon(ic)
                    if text == "✕":
                        b.setText("")
                break


def tab_icons(tabs):
    for i in range(tabs.count()):
        ic = themed(TAB_ICONS.get(tabs.tabText(i), ()))
        if not ic.isNull():
            tabs.setTabIcon(i, ic)


# names for controls that have no label of their own (used by the settings search)
SEARCH_NAMES = {
    "renderer": "Renderer", "sync": "Synchronization (esync / fsync)", "gpu": "Graphics card", "gpu_name": "Graphics card name",
    "mangohud_config": "MangoHud options", "engine": "Runner type (Proton or Wine)", "runner": "Proton runner",
    "wine_bin": "Wine binary", "wine_arch": "Wine prefix type (32 / 64-bit)", "prefix": "Prefix",
    "vd_size": "Virtual desktop size", "gs_game_size": "Gamescope game resolution", "gs_out_size": "Gamescope output resolution",
    "wine_debug": "Wine debug messages", "wine_debug_custom": "Wine debug channels",
}


def scroll_page():
    page = QScrollArea()
    page.setWidgetResizable(True)
    page.setFrameShape(QFrame.NoFrame)
    page.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)       # a scrollbar that comes and goes would shift everything
    page.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    content = QWidget()
    page.setWidget(content)
    lay = QVBoxLayout(content)
    lay.setContentsMargins(10, 10, 10, 10)
    lay.setSpacing(10)
    return page, lay


def note(text):
    l = QLabel(text)
    l.setWordWrap(True)
    l.setStyleSheet("color: palette(placeholder-text);")
    return l


class SizePicker(QWidget):
    """WIDTHxHEIGHT chooser. `first` = (value, label) of the leading entry ('native' or '' for unset)."""

    def __init__(self, first, presets=SIZE_PRESETS):
        super().__init__()
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.combo = QComboBox()
        self.combo.addItem(first[1], first[0])
        for p in presets:
            self.combo.addItem(p, p)
        self.combo.addItem("Custom...", "custom")
        self.edit = QLineEdit()
        self.edit.setPlaceholderText("WIDTHxHEIGHT")
        self.edit.setValidator(QRegularExpressionValidator(r"\d{3,5}x\d{3,5}"))
        self.edit.setMaximumWidth(110)
        self.edit.hide()
        lay.addWidget(self.combo)
        lay.addWidget(self.edit)
        lay.addStretch()
        self.combo.currentIndexChanged.connect(lambda: self.edit.setVisible(self.combo.currentData() == "custom"))

    def get(self):
        v = self.combo.currentData()
        if v == "custom":
            if not self.edit.hasAcceptableInput():
                raise ValueError("Enter a size as WIDTHxHEIGHT, for example 1280x960.")
            return self.edit.text()
        return v

    def set(self, value):
        i = self.combo.findData(value)
        if i >= 0:
            self.combo.setCurrentIndex(i)
        elif re.fullmatch(r"\d{3,5}x\d{3,5}", str(value)):
            self.combo.setCurrentIndex(self.combo.findData("custom"))
            self.edit.setText(value)
        else:
            self.combo.setCurrentIndex(0)


class RowList(QWidget):
    """Add/remove list of rows. `make(data)` returns a QWidget with .value() and a .remove signal."""

    def __init__(self, make, add_text="Add"):
        super().__init__()
        self._make = make
        self.rows = []
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.box = QVBoxLayout()
        self.box.setContentsMargins(0, 0, 0, 0)
        lay.addLayout(self.box)
        btn = QPushButton(add_text)
        btn.clicked.connect(lambda: self.add(None))
        lay.addWidget(btn, 0, Qt.AlignLeft)

    def add(self, data):
        row = self._make(data)
        apply_icons(row)
        row.remove.connect(lambda r=row: self._drop(r))
        self.rows.append(row)
        self.box.addWidget(row)
        return row

    def _drop(self, row):
        self.rows.remove(row)
        row.setParent(None)
        row.deleteLater()

    def clear(self):
        for r in list(self.rows):
            self._drop(r)

    def values(self):
        return [r.value() for r in self.rows]


class _Row(QWidget):
    remove = Signal()

    def _x(self, lay):
        b = QToolButton()
        b.setText("✕")
        b.clicked.connect(self.remove.emit)
        lay.addWidget(b)


class OverrideRow(_Row):
    def __init__(self, data):
        super().__init__()
        name, _, flags = (data or "=n,b").partition("=")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.name = QLineEdit(name)
        self.name.setPlaceholderText("dll name, e.g. ddraw")
        self.mode = QComboBox()
        for f, label in MODES:
            self.mode.addItem(label, f)
        self.mode.setCurrentIndex(max(0, self.mode.findData(flags)))
        lay.addWidget(self.name, 1)
        lay.addWidget(self.mode)
        self._x(lay)

    def value(self):
        n = re.sub(r"\.dll$", "", self.name.text().strip(), flags=re.I)
        if not n:
            return None
        if not re.fullmatch(r"[A-Za-z0-9_.\-*]+", n):
            raise ValueError(f"'{n}' is not a valid DLL name.")
        return f"{n}={self.mode.currentData()}"


class EnvRow(_Row):
    def __init__(self, data):
        super().__init__()
        k, v = data or ("", "")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.k = QLineEdit(k)
        self.k.setPlaceholderText("NAME")
        self.v = QLineEdit(v)
        self.v.setPlaceholderText("value")
        lay.addWidget(self.k, 1)
        lay.addWidget(QLabel("="))
        lay.addWidget(self.v, 2)
        self._x(lay)

    def value(self):
        k = self.k.text().strip()
        if not k and not self.v.text():
            return None
        if not pp.ENVNAME_RE.match(k):
            raise ValueError(f"'{k}' is not a valid environment variable name.")
        return (k, self.v.text())


class DriveRow(_Row):
    def __init__(self, data):
        super().__init__()
        d = data or {"letter": "D", "path": "", "kind": "folder"}
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.letter = QComboBox()
        for c in "DEFGHIJKLMNOPQRSTUVWXY":
            self.letter.addItem(c + ":", c)
        self.letter.setCurrentIndex(max(0, self.letter.findData(str(d["letter"]).upper())))
        self.kind = QComboBox()
        self.kind.addItem("Folder", "folder")
        self.kind.addItem("CD/DVD image (.iso, .cue)", "iso")
        self.kind.setCurrentIndex(max(0, self.kind.findData(d.get("kind", "folder"))))
        self.path = QLineEdit(d["path"])
        self.path.setPlaceholderText("path")
        browse = QToolButton()
        browse.setText("…")
        browse.clicked.connect(self._browse)
        lay.addWidget(self.letter)
        lay.addWidget(self.kind)
        lay.addWidget(self.path, 1)
        lay.addWidget(browse)
        self._x(lay)

    def _browse(self):
        if self.kind.currentData() == "iso":
            p, _ = QFileDialog.getOpenFileName(self, "Disc image", "", "Disc images (*.iso *.cue *.img *.bin);;All files (*)")
        else:
            p = QFileDialog.getExistingDirectory(self, "Folder")
        if p:
            self.path.setText(p)

    def value(self):
        p = self.path.text().strip()
        if not p:
            return None
        return {"letter": self.letter.currentData(), "path": p, "kind": self.kind.currentData()}


class ProfilePanels(QObject):
    """Builds the three pages and moves a profile dict in and out of them."""
    changed = Signal()

    def __init__(self, runners, prefixes):
        super().__init__()
        self.get, self.set = {}, {}          # key -> getter / setter
        self.widgets = {}                    # key -> the control (for the settings search)
        self.graphics, self.performance, self.compat = (scroll_page() for _ in range(3))
        self._runners, self._prefixes = runners, prefixes
        self._graphics()
        self._performance()
        self._compat()
        for _, lay in (self.graphics, self.performance, self.compat):
            lay.addStretch(1)
        self.widgets.update({"gs_game_size": self.gs_game, "gs_out_size": self.gs_out, "vd_size": self.vd, "locale": self.w_locale})
        for key, name in SEARCH_NAMES.items():
            if key in self.widgets:
                self.widgets[key].setProperty("searchName", name)
        self._update_states()

    # -- binding helpers ---------------------------------------------------
    def _check(self, key, text, tip=""):
        w = QCheckBox(text)
        w.setToolTip(tip)
        self.get[key], self.set[key] = w.isChecked, w.setChecked
        self.widgets[key] = w
        w.toggled.connect(self._update_states)
        return w

    def _combo(self, key, items, tip=""):
        w = QComboBox()
        for data, label in items:
            w.addItem(label, data)
        w.setToolTip(tip)
        self.get[key] = w.currentData
        self.widgets[key] = w
        self.set[key] = lambda v: w.setCurrentIndex(max(0, w.findData(v)))
        w.currentIndexChanged.connect(self._update_states)
        return w

    def _text(self, key, placeholder="", tip=""):
        w = QLineEdit()
        w.setPlaceholderText(placeholder)
        w.setToolTip(tip)
        self.get[key], self.set[key] = (lambda: w.text().strip()), w.setText
        self.widgets[key] = w
        return w

    def _spin(self, key, lo, hi, suffix="", special="Off"):
        w = QSpinBox()
        w.setRange(lo, hi)
        w.setSuffix(suffix)
        w.setSpecialValueText(special)
        self.get[key], self.set[key] = w.value, w.setValue
        self.widgets[key] = w
        return w

    @staticmethod
    def _row(label, widget):
        h = QHBoxLayout()
        h.addWidget(QLabel(label))
        h.addWidget(widget, 1)
        return h

    # -- graphics ----------------------------------------------------------
    def _graphics(self):
        _, root = self.graphics
        box = QGroupBox("Renderer")
        lay = QVBoxLayout(box)
        self.w_renderer = self._combo("renderer", [("dxvk", "DXVK  (Direct3D 8/9/10/11 on Vulkan, fastest)"),
                                                   ("wined3d", "WineD3D  (Direct3D on OpenGL, for very old games and GPUs without Vulkan)")])
        lay.addWidget(self.w_renderer)
        lay.addWidget(self._check("no_d3d11", "Disable Direct3D 11", "Forces games that can fall back to Direct3D 9/10 to do so."))
        lay.addWidget(self._check("no_d3d12", "Disable Direct3D 12", "Forces games that can fall back to Direct3D 11 to do so."))
        lay.addWidget(self._check("nvapi", "Expose NVIDIA features (NVAPI, DLSS)", "Only does anything on NVIDIA GPUs."))
        root.addWidget(box)

        box = QGroupBox("Synchronization")
        lay = QVBoxLayout(box)
        lay.addWidget(self._combo("sync", [("default", "Default (fsync / esync when available)"), ("no_fsync", "Disable fsync"),
                                           ("no_esync_fsync", "Disable esync and fsync"), ("ntsync", "NTSync (needs a recent kernel and Proton)")]))
        lay.addWidget(note("Disabling these only helps when a game hangs or crashes at startup."))
        root.addWidget(box)

        box = QGroupBox("Graphics card")
        lay = QVBoxLayout(box)
        self.w_gpu = self._combo("gpu", [("auto", "Automatic"), ("integrated", "Integrated GPU"), ("discrete", "Discrete GPU"),
                                         ("name", "Pick by name")])
        self.w_gpu_name = self._text("gpu_name", "part of the GPU name, e.g. RTX 4070", "Matched against the Vulkan device name.")
        lay.addWidget(self.w_gpu)
        lay.addWidget(self.w_gpu_name)
        root.addWidget(box)

        box = QGroupBox("Shaders and display")
        lay = QVBoxLayout(box)
        lay.addWidget(self._check("shader_cache", "Keep a persistent shader cache for this prefix",
                                  "Avoids stutter on the second run. In a sandbox it is stored inside the prefix."))
        lay.addWidget(self._check("wayland", "Native Wayland (experimental, Proton 9+)", "Ignored in sandboxed launches."))
        lay.addWidget(self._check("hdr", "HDR (needs Wayland and a Proton with HDR support)", "Ignored in sandboxed launches."))
        root.addWidget(box)

    # -- performance -------------------------------------------------------
    def _performance(self):
        _, root = self.performance
        box = QGroupBox("Frame rate and overlay")
        lay = QVBoxLayout(box)
        lay.addLayout(self._row("Frame rate limit", self._spin("fps_limit", 0, 1000, " fps")))
        lay.addWidget(self._check("mangohud", "MangoHud overlay  (needs MangoHud installed)"))
        self.w_mango_cfg = self._text("mangohud_config", "fps,gpu_stats,cpu_stats", "Comma separated MangoHud options.")
        lay.addWidget(self.w_mango_cfg)
        root.addWidget(box)

        box = QGroupBox("System")
        lay = QVBoxLayout(box)
        lay.addWidget(self._check("gamemode", "Feral GameMode  (needs gamemode installed)", "Ignored in sandboxed launches."))
        lay.addLayout(self._row("CPU cores", self._text("cpu_affinity", "all  (or 0-7, or 0,2,4)",
                                                        "Pins the game to these cores. Useful for very old games that break on many cores.")))
        lay.addLayout(self._row("Audio latency", self._spin("audio_latency_ms", 0, 500, " ms", "Default")))
        root.addWidget(box)

        self.gs_box = box = QGroupBox("Gamescope  (needs gamescope installed)")
        lay = QVBoxLayout(box)
        lay.addWidget(self._check("gamescope", "Run inside gamescope",
                                  "A micro-compositor: upscaling (FSR/NIS), fixed resolution, VRR, frame limit."))
        self.gs_inner = QWidget()
        g = QVBoxLayout(self.gs_inner)
        g.setContentsMargins(0, 0, 0, 0)
        self.gs_game = SizePicker(("", "Game resolution: same as output"))
        self.gs_out = SizePicker(("", "Output resolution: same as monitor"))
        self.get["gs_game_size"], self.set["gs_game_size"] = self.gs_game.get, self.gs_game.set
        self.get["gs_out_size"], self.set["gs_out_size"] = self.gs_out.get, self.gs_out.set
        g.addWidget(self.gs_game)
        g.addWidget(self.gs_out)
        g.addLayout(self._row("Upscaler", self._combo("gs_filter", [("none", "None"), ("fsr", "AMD FSR"), ("nis", "NVIDIA NIS"),
                                                                    ("linear", "Linear"), ("nearest", "Nearest"), ("pixel", "Pixel")])))
        g.addLayout(self._row("Scaling", self._combo("gs_scaler", [("auto", "Auto"), ("integer", "Integer"), ("fit", "Fit"), ("stretch", "Stretch")])))
        g.addWidget(self._check("gs_fullscreen", "Fullscreen"))
        g.addWidget(self._check("gs_vrr", "Variable refresh rate (adaptive sync)"))
        g.addLayout(self._row("Frame limit", self._spin("gs_fps", 0, 1000, " fps")))
        g.addLayout(self._row("Extra arguments", self._text("gs_extra", "--force-grab-cursor")))
        lay.addWidget(self.gs_inner)
        root.addWidget(box)

    # -- compatibility -----------------------------------------------------
    def _compat(self):
        _, root = self.compat
        box = QGroupBox("Runner")
        lay = QVBoxLayout(box)
        self.w_engine = self._combo("engine", [("proton", "Proton"), ("wine", "Plain Wine  (needed for 16-bit/old games, 32-bit prefixes)")])
        lay.addWidget(self.w_engine)
        self.w_runner = self._combo("runner", [("", "Proton: same as General tab")] + list(self._runners))
        self.w_runner.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.w_runner.setMinimumContentsLength(20)
        lay.addWidget(self.w_runner)
        self.w_wine_bin = self._text("wine_bin", "wine binary  (empty = the system's wine)")
        self.w_wine_arch = self._combo("wine_arch", [("win64", "Wine prefix: 64-bit (runs 32-bit and 64-bit programs)"),
                                                     ("win32", "Wine prefix: 32-bit only (best for very old games)")])
        lay.addWidget(self.w_wine_bin)
        lay.addWidget(self.w_wine_arch)
        self.w_prefix = self._combo("prefix", [("", "Prefix: same as General tab")] + list(self._prefixes))
        self.w_prefix.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.w_prefix.setMinimumContentsLength(20)
        lay.addWidget(self.w_prefix)
        lay.addWidget(self._check("large_address_aware", "Let 32-bit programs use more than 2 GB of memory",
                                  "Fixes out-of-memory crashes in big 32-bit games."))
        root.addWidget(box)

        box = QGroupBox("Window and system")
        lay = QVBoxLayout(box)
        lay.addWidget(self._check("virtual_desktop", "Run in a virtual desktop",
                                  "Contains the game in a window and stops it from changing your screen mode."))
        self.vd = SizePicker(("native", "Native resolution"))
        self.get["vd_size"], self.set["vd_size"] = self.vd.get, self.vd.set
        lay.addWidget(self.vd)
        self.w_locale = QComboBox()
        self.w_locale.setEditable(True)
        for l in LOCALES:
            self.w_locale.addItem(l or "System default", l)
        self.get["locale"] = lambda: (self.w_locale.currentData() if self.w_locale.currentText() == self.w_locale.itemText(self.w_locale.currentIndex())
                                      else self.w_locale.currentText().strip())
        self.set["locale"] = lambda v: (self.w_locale.setCurrentIndex(self.w_locale.findData(v)) if self.w_locale.findData(v) >= 0
                                        else self.w_locale.setEditText(v))
        self.w_locale.currentTextChanged.connect(self._update_states)
        self.loc_note = note("")
        self.loc_note.setMinimumHeight(self.loc_note.fontMetrics().lineSpacing() * 2)     # always two lines tall
        self.loc_note.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        lay.addLayout(self._row("Locale", self.w_locale))
        lay.addWidget(self.loc_note)
        lay.addLayout(self._row("DOS programs", self._combo("dos_mode", [("ask", "Ask me"), ("dosbox", "Always use DOSBox"),
                                                                       ("wine", "Always use Wine")])))
        root.addWidget(box)

        box = QGroupBox("Drives and disc images")
        lay = QVBoxLayout(box)
        self.drives = RowList(DriveRow, "Add drive")
        self._list_binding("drives", self.drives, lambda d: d)
        lay.addWidget(self.drives)
        lay.addWidget(note("Old games often look for their disc on D: or check a drive letter. Applied to the prefix at launch."))
        root.addWidget(box)

        box = QGroupBox("DLL overrides for this program")
        lay = QVBoxLayout(box)
        self.overrides = RowList(OverrideRow, "Add override")
        self._list_binding("dll_overrides", self.overrides, lambda d: d)
        lay.addWidget(self.overrides)
        lay.addWidget(note("Added on top of the global list in the General tab."))
        root.addWidget(box)

        box = QGroupBox("Environment and wrapper")
        lay = QVBoxLayout(box)
        self.envs = RowList(EnvRow, "Add variable")
        self.get["env"] = lambda: {k: v for k, v in self.envs.values() if k}
        self.set["env"] = lambda d: (self.envs.clear(), [self.envs.add(i) for i in sorted(d.items())])
        lay.addWidget(self.envs)
        lay.addLayout(self._row("Wrapper", self._text("wrapper", "e.g. prime-run  (the game command is appended)",
                                                      "A command put in front of the game. Run inside the sandbox in sandboxed launches.")))
        root.addWidget(box)

        box = QGroupBox("Logging  (feeds the crash helper)")
        lay = QVBoxLayout(box)
        lay.addWidget(self._check("proton_log", "Write a full Proton log (steam-<id>.log in your home folder)"))
        self.w_wd = self._combo("wine_debug", [("default", "Wine messages: default"), ("errors", "Errors only"), ("dlls", "DLL loading"),
                                               ("seh", "Exceptions"), ("custom", "Custom channels")])
        self.w_wd_custom = self._text("wine_debug_custom", "+relay,+timestamp", "WINEDEBUG value")
        lay.addWidget(self.w_wd)
        lay.addWidget(self.w_wd_custom)
        lay.addLayout(self._row("DXVK log level", self._combo("dxvk_log", [(v, v.capitalize()) for v in pp.ENUMS["dxvk_log"]])))
        lay.addLayout(self._row("DXVK HUD", self._text("dxvk_hud", "fps,gpuload  or  full")))
        root.addWidget(box)

    def _list_binding(self, key, rowlist, conv):
        def get():
            return [v for v in rowlist.values() if v]
        def set_(vals):
            rowlist.clear()
            for v in vals:
                rowlist.add(v)
        self.get[key], self.set[key] = get, set_

    # -- state -------------------------------------------------------------
    def _update_states(self, *_):
        if not hasattr(self, "gs_inner") or not hasattr(self, "loc_note"):
            return
        g = self.get
        self.w_gpu_name.setEnabled(g["gpu"]() == "name")
        self.w_mango_cfg.setEnabled(g["mangohud"]())
        self.gs_inner.setEnabled(g["gamescope"]())
        proton = g["engine"]() == "proton"
        self.w_runner.setEnabled(proton)
        self.w_wine_bin.setEnabled(not proton)
        self.w_wine_arch.setEnabled(not proton)
        self.vd.setEnabled(g["virtual_desktop"]())
        self.w_wd_custom.setEnabled(g["wine_debug"]() == "custom")
        loc = g["locale"]()
        if loc and not pp.locale_installed(loc):
            self.loc_note.setText(f"{loc} is not installed on this system, so Wine will fall back to the default.")
        else:
            self.loc_note.setText("")
        self.changed.emit()

    # -- profile in / out ----------------------------------------------------
    def load(self, profile):
        for k, setter in self.set.items():
            setter(profile.get(k, pp.DEFAULTS[k]))
        self._update_states()

    def dump(self):
        out = {k: getter() for k, getter in self.get.items()}
        if out["cpu_affinity"] and not pp.AFFINITY_RE.match(out["cpu_affinity"]):
            raise ValueError("CPU cores must look like 0-3 or 0,2,4.")
        for k in ("gs_game_size", "gs_out_size"):
            if out[k] and not pp.SIZE_RE.match(out[k]):
                raise ValueError("Gamescope sizes must be WIDTHxHEIGHT.")
        if out["wine_debug"] == "custom" and not out["wine_debug_custom"]:
            raise ValueError("Enter the Wine debug channels, or pick another logging level.")
        if out["gpu"] == "name" and not out["gpu_name"]:
            raise ValueError("Enter part of the GPU name, or choose another GPU option.")
        out["locale"] = out["locale"] or ""
        return pp.sanitize(out)
