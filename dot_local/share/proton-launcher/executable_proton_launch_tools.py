#!/usr/bin/env python3
"""
Qt "Tools" tab: prefix manager, runner/DLL downloads, installer flow, program library,
Wine tools and the crash helper. Logic lives in proton_prefixes / proton_components / proton_profile.
"""
import os
import re
import subprocess
from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QInputDialog,
    QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton,
    QTabWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget, QCheckBox,
)

import proton_assist as pa
import proton_components as pc
from proton_launch_panels import apply_icons
import proton_prefixes as px
import proton_schemes as ps
import proton_smart as sm
import proton_profile as pp

SCRIPT_DIR = Path(__file__).resolve().parent


def human(n):
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return f"{n:.1f} {u}" if u != "B" else f"{n} B"
        n /= 1024


def make_icon(exe):
    """Extract the exe's icon once into the cache and return its path (None if it has none).
    An icon already cached is reused, never re-extracted."""
    dest = pp.icon_path(exe)
    if dest.is_file():
        return str(dest)
    found = pp.pe_icon(exe)
    if not found:
        return None
    kind, data = found
    dest.parent.mkdir(parents=True, exist_ok=True)
    if kind == "png":
        dest.write_bytes(data)
        return str(dest)
    from PySide6.QtGui import QImage
    img = QImage()
    if img.loadFromData(data, "ICO") and img.save(str(dest), "PNG"):
        return str(dest)
    return None


class Job(QThread):
    done = Signal(object, object)
    progress = Signal(int, int)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self.fn = fn

    def run(self):
        try:
            self.done.emit(self.fn(lambda a, b: self.progress.emit(a, b)), None)
        except Exception as e:          # shown to the user, never swallowed
            self.done.emit(None, e)


def wine_for(runner_proton, wine_bin=""):
    """The wine binary to use for tools: the Proton runner's own, else the given one, else the system's."""
    if runner_proton:
        d = Path(runner_proton).parent
        # wine64 first: in newer WoW64 builds `wine` is a 32-bit loader that fails on machines without 32-bit libraries
        for c in (d / "files/bin/wine64", d / "files/bin/wine", d / "dist/bin/wine64", d / "dist/bin/wine"):
            if c.is_file():
                return str(c)
    return wine_bin or pp.which("wine") or ""


def wine_env(prefix, wine):
    root = pp.prefix_root(prefix)
    w = Path(wine)
    return dict(os.environ, WINEPREFIX=str(root), WINE=str(w), WINESERVER=str(w.with_name("wineserver")),
                PATH=f"{w.parent}:{os.environ.get('PATH', '')}")


class ToolsPanel(QWidget):
    """ctx() -> {exe, runner, wine_bin, prefix, prefixes:[(label,path)], add_overrides(entries)}"""

    def __init__(self, ctx):
        super().__init__()
        self.ctx = ctx
        self._jobs = []
        lay = QVBoxLayout(self)
        top = QHBoxLayout()
        top.addWidget(QLabel("Working prefix"))
        self.prefix = QComboBox()
        self.prefix.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.prefix.setMinimumContentsLength(20)
        top.addWidget(self.prefix, 1)
        lay.addLayout(top)
        self.tabs = QTabWidget()
        lay.addWidget(self.tabs, 1)
        self._prefix_tab()
        self._components_tab()
        self._install_tab()
        self._library_tab()
        self._wine_tab()
        self._links_tab()
        self._diag_tab()
        self.refresh_prefixes()

    # -- helpers -----------------------------------------------------------
    def job(self, fn, done, progress=None):
        j = Job(fn, self)
        j.done.connect(lambda r, e: (self._jobs.remove(j), done(r, e)))
        if progress:
            j.progress.connect(progress)
        self._jobs.append(j)
        j.start()

    def err(self, title, e):
        QMessageBox.warning(self, title, str(e))

    def cur_prefix(self):
        return self.prefix.currentData() or ""

    def refresh_prefixes(self, select=None):
        keep = select or self.cur_prefix() or self.ctx().get("prefix")
        self.prefix.clear()
        seen = set()
        for label, path in self.ctx().get("prefixes", []) + [(e["name"], e["path"]) for e in px.list_prefixes()]:
            if path and path not in seen:
                seen.add(path)
                self.prefix.addItem(f"{label}", path)
        i = self.prefix.findData(keep)
        if i >= 0:
            self.prefix.setCurrentIndex(i)
        if hasattr(self, "ptree"):
            self.fill_prefix_list()
            self.fill_installed()

    # -- prefixes ----------------------------------------------------------
    def _prefix_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        self.ptree = QTreeWidget()
        self.ptree.setHeaderLabels(["Name", "Type", "Size", "Shader cache"])
        self.ptree.setRootIsDecorated(False)
        lay.addWidget(self.ptree, 1)
        row = QHBoxLayout()
        for text, fn in (("New...", self.p_new), ("Clone...", self.p_clone), ("Reset", self.p_reset), ("Delete", self.p_delete),
                         ("Back up...", self.p_backup), ("Restore...", self.p_restore), ("Open folder", self.p_open),
                         ("Clear shader cache", self.p_clear_cache)):
            b = QPushButton(text)
            b.clicked.connect(fn)
            row.addWidget(b)
        lay.addLayout(row)
        lay.addWidget(QLabel("Reset empties a prefix so Proton rebuilds it on the next launch. Only prefixes in "
                             "~/.local/share/proton-prefixes can be changed here."))
        self.tabs.addTab(w, "Prefixes")
        self.fill_prefix_list()

    def fill_prefix_list(self):
        self.ptree.clear()
        entries = px.list_prefixes()
        for e in entries:
            it = QTreeWidgetItem([e["name"], e["kind"], "...", "..."])
            it.setData(0, 256, e["path"])
            self.ptree.addTopLevelItem(it)
        def sizes(_):
            return {e["path"]: (px.du(e["path"]), pa.cache_size(e["path"])) for e in entries}
        def fill(r, e):
            if e or r is None:
                return
            for i in range(self.ptree.topLevelItemCount()):
                it = self.ptree.topLevelItem(i)
                total, cache = r.get(it.data(0, 256), (0, 0))
                it.setText(2, human(total))
                it.setText(3, human(cache) if cache else "none")
        self.job(sizes, fill)

    def _sel(self):
        it = self.ptree.currentItem()
        if not it:
            QMessageBox.information(self, "Prefixes", "Select a prefix in the list first.")
            return None
        return it.data(0, 256), it.text(0)

    def _try(self, title, fn):
        try:
            fn()
        except (px.PrefixError, OSError) as e:
            self.err(title, e)
        self.refresh_prefixes()

    def p_new(self):
        name, ok = QInputDialog.getText(self, "New prefix", "Name:")
        if not ok or not name.strip():
            return
        kinds = ["Proton (created on first launch)", "Wine 64-bit", "Wine 32-bit (old games)"]
        k, ok = QInputDialog.getItem(self, "New prefix", "Type:", kinds, 0, False)
        if not ok:
            return
        kind = ("proton", "wine64", "wine32")[kinds.index(k)]
        wine = wine_for("", self.ctx().get("wine_bin", ""))
        self._try("New prefix", lambda: px.create(name.strip(), kind, wine or None))

    def p_clone(self):
        s = self._sel()
        if not s:
            return
        name, ok = QInputDialog.getText(self, "Clone prefix", "Name of the copy:")
        if ok and name.strip():
            self._try("Clone", lambda: px.clone(s[0], name.strip()))

    def p_reset(self):
        s = self._sel()
        if s and QMessageBox.question(self, "Reset prefix", f"Delete everything inside '{s[1]}'?\n\nInstalled programs, settings and "
                                      "saves stored in the prefix are lost. Back it up first if unsure.") == QMessageBox.Yes:
            self._try("Reset", lambda: px.reset(s[0]))

    def p_delete(self):
        s = self._sel()
        if s and QMessageBox.question(self, "Delete prefix", f"Permanently delete '{s[1]}'?") == QMessageBox.Yes:
            self._try("Delete", lambda: px.delete(s[0]))

    def p_backup(self):
        s = self._sel()
        if not s:
            return
        f, _ = QFileDialog.getSaveFileName(self, "Back up prefix", f"{s[1]}.tar.gz", "Archives (*.tar.gz)")
        if f:
            self.job(lambda _p: px.backup(s[0], f), lambda r, e: self.err("Backup", e) if e else
                     QMessageBox.information(self, "Backup", f"Saved {f}"))

    def p_restore(self):
        f, _ = QFileDialog.getOpenFileName(self, "Restore backup", "", "Archives (*.tar.gz *.tar)")
        if not f:
            return
        name, ok = QInputDialog.getText(self, "Restore backup", "Name for the restored prefix:")
        if ok and name.strip():
            self.job(lambda _p: px.restore(f, name.strip()),
                     lambda r, e: (self.err("Restore", e) if e else None, self.refresh_prefixes()))

    def p_clear_cache(self):
        s = self._sel()
        if not s:
            return
        freed = pa.clear_cache(s[0])
        QMessageBox.information(self, "Shader cache", f"Freed {human(freed)}. Games rebuild their shaders on the next run, "
                                "so the first launch may stutter.")
        self.fill_prefix_list()

    def p_open(self):
        s = self._sel()
        if s:
            subprocess.Popen(["xdg-open", s[0]], start_new_session=True)

    # -- components --------------------------------------------------------
    def _components_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        row = QHBoxLayout()
        self.comp = QComboBox()
        for k, c in pc.COMPONENTS.items():
            self.comp.addItem(c["label"], k)
        refresh = QPushButton("Check versions")
        refresh.clicked.connect(self.c_refresh)
        row.addWidget(self.comp, 1)
        row.addWidget(refresh)
        lay.addLayout(row)
        self.versions = QListWidget()
        lay.addWidget(self.versions, 1)
        self.bar = QProgressBar()
        sp = self.bar.sizePolicy(); sp.setRetainSizeWhenHidden(True); self.bar.setSizePolicy(sp)
        self.bar.setVisible(False)
        lay.addWidget(self.bar)
        row = QHBoxLayout()
        self.c_install = QPushButton("Download and install")
        self.c_install.clicked.connect(self.c_download)
        ff = QPushButton("Install from file...")
        ff.clicked.connect(self.c_file)
        row.addWidget(self.c_install)
        row.addWidget(ff)
        lay.addLayout(row)
        self.comp_note = QLabel("Runners go to your Steam compatibility tools folder. DLL packs are installed into the "
                                "working prefix, with a backup so they can be uninstalled.")
        self.comp_note.setWordWrap(True)
        lay.addWidget(self.comp_note)
        lay.addWidget(QLabel("Installed in the working prefix:"))
        self.inst = QListWidget()
        self.inst.setMaximumHeight(70)
        lay.addWidget(self.inst)
        un = QPushButton("Uninstall selected")
        un.clicked.connect(self.c_uninstall)
        lay.addWidget(un)
        self.tabs.addTab(w, "Components")
        self.releases = []
        self.prefix.currentIndexChanged.connect(lambda: self.fill_installed())
        self.fill_installed()

    def fill_installed(self):
        if hasattr(self, "inst"):
            self.inst.clear()
            if self.cur_prefix():
                self.inst.addItems(pc.installed(self.cur_prefix()))

    def c_refresh(self):
        key = self.comp.currentData()
        self.versions.clear()
        def done(r, e):
            if e:
                return self.err("Versions", e)
            self.releases = r
            for rel in r:
                it = QListWidgetItem(rel["name"] + ("" if pc.pick_asset(rel, key) else "   (no matching download)"))
                it.setData(256, rel)
                self.versions.addItem(it)
        self.job(lambda _p: pc.list_releases(key), done)

    def _need_dll_prefix(self, key):
        if pc.COMPONENTS[key]["kind"] == "dll" and not self.cur_prefix():
            QMessageBox.information(self, "Components", "Pick a working prefix at the top first.")
            return False
        return True

    def c_download(self):
        key, it = self.comp.currentData(), self.versions.currentItem()
        if not it:
            return QMessageBox.information(self, "Components", "Check versions and select one first.")
        if not self._need_dll_prefix(key):
            return
        rel = it.data(256)
        self.bar.setVisible(True)
        self.bar.setRange(0, 0)
        def work(prog):
            import tempfile
            with tempfile.TemporaryDirectory() as tmp:
                path, ok = pc.fetch(key, rel, tmp, prog)
                return self._install(key, path)
        def done(r, e):
            self.bar.setVisible(False)
            self._installed(r, e)
        self.job(work, done, lambda a, b: (self.bar.setRange(0, b), self.bar.setValue(a)))

    def c_file(self):
        key = self.comp.currentData()
        if not self._need_dll_prefix(key):
            return
        f, _ = QFileDialog.getOpenFileName(self, "Component archive", "", "Archives (*.tar.gz *.tar.zst *.tar.xz *.zip)")
        if f:
            self.job(lambda _p: self._install(key, f), self._installed)

    def _install(self, key, path):
        if pc.COMPONENTS[key]["kind"] == "runner":
            return ("runner", pc.install_runner(path), [])
        entries, notes = pc.install_dlls(self.cur_prefix(), key, path)
        return ("dll", entries, notes)

    def _installed(self, r, e):
        if e:
            return self.err("Install", e)
        kind, val, notes = r
        if kind == "runner":
            QMessageBox.information(self, "Installed", f"Installed {val}\n\nReopen this window to pick it as a runner.")
        else:
            msg = "Installed." + ("".join("\n\n" + n for n in notes))
            if self.comp.currentData() in ("dgvoodoo2", "cnc-ddraw"):
                if QMessageBox.question(self, "Installed", msg + "\n\nAdd the matching DLL overrides to the current settings?") == QMessageBox.Yes:
                    self.ctx()["add_overrides"](val)
            else:
                QMessageBox.information(self, "Installed", msg)
        self.fill_installed()

    def c_uninstall(self):
        it = self.inst.currentItem()
        if not it:
            return
        try:
            pc.uninstall_dlls(self.cur_prefix(), it.text())
        except pc.ComponentError as e:
            self.err("Uninstall", e)
        self.fill_installed()

    # -- installer flow ----------------------------------------------------
    def _install_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.addWidget(QLabel("Run a setup program inside the working prefix, then add what it installed to your library."))
        self.setup_path = QLineEdit()
        self.setup_path.setPlaceholderText("setup.exe or installer.msi")
        b = QPushButton("Browse...")
        b.clicked.connect(lambda: self.setup_path.setText(QFileDialog.getOpenFileName(self, "Installer", "", "Installers (*.exe *.msi);;All files (*)")[0] or self.setup_path.text()))
        r = QHBoxLayout()
        r.addWidget(self.setup_path, 1)
        r.addWidget(b)
        lay.addLayout(r)
        self.setup_sb = QCheckBox("Run the installer sandboxed (no network, no access to your files)")
        self.setup_sb.setChecked(True)
        lay.addWidget(self.setup_sb)
        self.setup_sc = QCheckBox("Create a menu shortcut for the programs I add")
        self.setup_sc.setChecked(True)
        lay.addWidget(self.setup_sc)
        run = QPushButton("1. Run installer")
        run.clicked.connect(self.i_run)
        lay.addWidget(run)
        fin = QPushButton("2. I'm finished: find the new programs")
        fin.clicked.connect(self.i_find)
        lay.addWidget(fin)
        self.found = QListWidget()
        lay.addWidget(self.found, 1)
        add = QPushButton("3. Add selected to library")
        add.clicked.connect(self.i_add)
        lay.addWidget(add)
        self.tabs.addTab(w, "Install")
        self._before = None

    def i_run(self):
        pfx, exe = self.cur_prefix(), self.setup_path.text().strip()
        if not pfx or not os.path.isfile(exe):
            return QMessageBox.information(self, "Install", "Pick a working prefix and an installer file.")
        self._before = px.snapshot_exes(pfx)
        self.launch(exe, pfx, self.setup_sb.isChecked())

    def i_find(self):
        if self._before is None:
            return QMessageBox.information(self, "Install", "Run an installer first.")
        self.found.clear()
        for p in px.new_programs(self._before, px.snapshot_exes(self.cur_prefix())):
            it = QListWidgetItem(p)
            self.found.addItem(it)
        if not self.found.count():
            QMessageBox.information(self, "Install", "No new programs found yet. If the installer is still running, finish it first.")

    def i_add(self):
        for it in self.found.selectedItems():
            px.add_library(Path(it.text()).stem, it.text(), self.cur_prefix(), self.setup_sb.isChecked())
            if self.setup_sc.isChecked():
                pp.create_shortcut(Path(it.text()).stem, it.text(), self.cur_prefix(), self.setup_sb.isChecked(), SCRIPT_DIR, make_icon(it.text()))
        self.fill_library()

    def launch(self, exe, prefix, sandbox, terminal=True):
        cmd, env = px.launch_command(SCRIPT_DIR, exe, prefix or "", sandbox, terminal)
        if not prefix:
            env = {}
        if not os.access(cmd[0], os.X_OK):
            cmd[0] = "proton-launch.sh"
        subprocess.Popen(cmd, env=dict(os.environ, **env), start_new_session=True)

    # -- library -----------------------------------------------------------
    def _library_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        self.lib = QTreeWidget()
        self.lib.setHeaderLabels(["Program", "Prefix", "Sandboxed", "Terminal", "Menu shortcut"])
        self.lib.setRootIsDecorated(False)
        lay.addWidget(self.lib, 1)
        row = QHBoxLayout()
        for text, fn in (("Launch", lambda: self.l_launch(None)), ("Launch sandboxed", lambda: self.l_launch(True)),
                         ("Settings...", self.l_settings), ("Add...", self.l_add), ("Remove", self.l_remove)):
            b = QPushButton(text)
            b.clicked.connect(fn)
            row.addWidget(b)
        lay.addLayout(row)
        row = QHBoxLayout()
        for text, fn in (("Create menu shortcut", self.l_shortcut), ("Remove menu shortcut", self.l_unshortcut)):
            b = QPushButton(text)
            b.clicked.connect(fn)
            row.addWidget(b)
        lay.addLayout(row)
        row = QHBoxLayout()
        for text, fn in (("Open game folder", self.l_open_game), ("Open prefix folder", self.l_open_prefix),
                         ("Copy launch command", self.l_copy_cmd)):
            b = QPushButton(text)
            b.clicked.connect(fn)
            row.addWidget(b)
        lay.addLayout(row)
        self.lib_term = QCheckBox("Show the launch monitor terminal for this program (off = runs silently, errors as a notification)")
        self.lib_term.setEnabled(False)
        self.lib_term.toggled.connect(self.l_terminal)
        self.lib.currentItemChanged.connect(self._lib_changed)
        lay.addWidget(self.lib_term)
        self.sc_note = QLabel("")
        self.sc_note.setWordWrap(True)
        self.sc_note.setMinimumHeight(self.sc_note.fontMetrics().lineSpacing() * 2)
        self.sc_note.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        lay.addWidget(self.sc_note)
        lay.addWidget(QLabel("Recently launched"))
        self.recent = QTreeWidget()
        self.recent.setHeaderLabels(["Program", "Folder"])
        self.recent.setRootIsDecorated(False)
        self.recent.setMaximumHeight(160)
        lay.addWidget(self.recent)
        row = QHBoxLayout()
        for text, fn in (("Launch", lambda: self.r_launch(False)), ("Launch sandboxed", lambda: self.r_launch(True)),
                         ("Add to library", self.r_add)):
            b = QPushButton(text)
            b.clicked.connect(fn)
            row.addWidget(b)
        lay.addLayout(row)
        lay.addWidget(QLabel("Tip: for sandboxed games installed inside a prefix, set 'Program's own folder' to "
                             "'writes diverted' on the Sandbox tab if the game saves next to its exe."))
        self.library_page = w          # shown as a main tab by the settings window
        self.fill_library()

    def fill_library(self, keep=None):
        gone = pp.prune_shortcuts()
        if gone:
            self.sc_note.setText("Removed from the menu and library (no longer exist): " + ", ".join(os.path.basename(g) for g in gone))
        self.lib.clear()
        have = {e for _, e in pp.list_shortcuts()}
        for e in pp.load_store()["library"]:
            it = QTreeWidgetItem([e["name"], os.path.basename(e["prefix"]), "yes" if e["sandbox"] else "no",
                                  "shown" if e.get("terminal", True) else "hidden",
                                  "yes" if os.path.realpath(e["exe"]) in have else "no"])
            it.setData(0, 256, e)
            self.lib.addTopLevelItem(it)
            if keep and e["exe"] == keep:
                self.lib.setCurrentItem(it)
        self.recent.clear()
        for exe in pp.load_store()["recent"]:
            it = QTreeWidgetItem([os.path.basename(exe), os.path.dirname(exe)])
            it.setData(0, 256, exe)
            self.recent.addTopLevelItem(it)

    def _recent_sel(self):
        it = self.recent.currentItem()
        return it.data(0, 256) if it else None

    def r_launch(self, sandbox):
        exe = self._recent_sel()
        if exe and os.path.isfile(exe):
            self.launch(exe, "", sandbox)
        elif exe:
            QMessageBox.information(self, "Recent", "That file no longer exists.")

    def r_add(self):
        exe = self._recent_sel()
        pfx = exe and self._pick_prefix()
        if pfx:
            px.add_library(Path(exe).stem, exe, pfx, False)
            self.fill_library()

    def dropped(self, path):
        """A file dropped on the window: launch it, launch it sandboxed, or add it to the library."""
        if not os.path.isfile(path):
            return
        m = QMessageBox(self)
        m.setWindowTitle("Run program")
        m.setText(f"{os.path.basename(path)}")
        run = m.addButton("Run", QMessageBox.AcceptRole)
        sb = m.addButton("Run sandboxed", QMessageBox.AcceptRole)
        add = m.addButton("Add to library", QMessageBox.ActionRole)
        m.addButton(QMessageBox.Cancel)
        m.exec()
        c = m.clickedButton()
        if c is run:
            self.launch(path, "", False)
        elif c is sb:
            self.launch(path, "", True)
        elif c is add:
            pfx = self._pick_prefix()
            if pfx:
                px.add_library(Path(path).stem, path, pfx, False)
                self.fill_library()

    def _lib_sel(self):
        it = self.lib.currentItem()
        return it.data(0, 256) if it else None

    def _lib_changed(self, *_):
        e = self._lib_sel()
        self.lib_term.blockSignals(True)
        self.lib_term.setEnabled(e is not None)
        self.lib_term.setChecked(e.get("terminal", True) if e else True)
        self.lib_term.blockSignals(False)

    def l_terminal(self, on):
        e = self._lib_sel()
        if not e:
            return
        px.set_library(e["exe"], terminal=bool(on))
        if os.path.realpath(e["exe"]) in {x for _, x in pp.list_shortcuts()}:      # keep an existing shortcut in step
            try:
                pp.create_shortcut(e["name"], e["exe"], e["prefix"], e["sandbox"], SCRIPT_DIR, make_icon(e["exe"]), bool(on))
            except OSError as ex:
                self.err("Shortcut", ex)
        self.fill_library(keep=e["exe"])

    def _pick_prefix(self):
        """Prefix for a new library entry: asks, defaulting to the working prefix in the Tools tab."""
        items = [(self.prefix.itemText(i), self.prefix.itemData(i)) for i in range(self.prefix.count())]
        if not items:
            QMessageBox.information(self, "Library", "Create a prefix first (Tools tab, Prefixes).")
            return None
        labels = [t for t, _ in items]
        cur = max(0, self.prefix.currentIndex())
        label, ok = QInputDialog.getItem(self, "Prefix", "Prefix this program should use:", labels, cur, False)
        return items[labels.index(label)][1] if ok else None

    def l_launch(self, sandbox):
        e = self._lib_sel()
        if e:
            self.launch(e["exe"], e["prefix"], e["sandbox"] if sandbox is None else sandbox, e.get("terminal", True))

    def l_settings(self):
        e = self._lib_sel()
        if e:
            edit = self.ctx().get("edit")
            if edit:
                edit(e["exe"])                      # this window: no second copy of the settings
            else:
                subprocess.Popen(["python3", str(SCRIPT_DIR / "proton-launch-config.py"), e["exe"]], start_new_session=True)

    def l_add(self):
        f, _ = QFileDialog.getOpenFileName(self, "Program", "", "Programs (*.exe);;All files (*)")
        pfx = f and self._pick_prefix()
        if pfx:
            px.add_library(Path(f).stem, f, pfx, False)
            self.fill_library()

    def l_shortcut(self):
        e = self._lib_sel()
        if not e:
            return
        if not os.path.isfile(e["exe"]):
            return QMessageBox.information(self, "Shortcut", "That program no longer exists.")
        try:
            pp.create_shortcut(e["name"], e["exe"], e["prefix"], e["sandbox"], SCRIPT_DIR, make_icon(e["exe"]), e.get("terminal", True))
        except OSError as ex:
            return self.err("Shortcut", ex)
        self.sc_note.setText(f"Created a menu shortcut for {e['name']}. It starts with all the settings saved for this program.")
        self.fill_library(keep=e["exe"])

    def l_unshortcut(self):
        e = self._lib_sel()
        if e:
            pp.remove_shortcut(str(pp.shortcut_path(e["exe"])))
            self.fill_library(keep=e["exe"])

    def l_open_game(self):
        e = self._lib_sel()
        if e:
            subprocess.Popen(["xdg-open", os.path.dirname(e["exe"])], start_new_session=True)

    def l_open_prefix(self):
        e = self._lib_sel()
        if e and os.path.isdir(e["prefix"]):
            subprocess.Popen(["xdg-open", e["prefix"]], start_new_session=True)

    def l_copy_cmd(self):
        import shlex
        e = self._lib_sel()
        if e:
            cmd, env = px.launch_command(SCRIPT_DIR, e["exe"], e["prefix"], e["sandbox"], e.get("terminal", True))
            QApplication.clipboard().setText(shlex.join(["env", "PROTON_PREFIX_FORCE=" + e["prefix"]] + cmd))
            self.sc_note.setText("Launch command copied. It starts the program with all its saved settings.")

    def l_remove(self):
        e = self._lib_sel()
        if e:
            pp.remove_shortcut(str(pp.shortcut_path(e["exe"])))
            px.remove_library(e["exe"])
            self.fill_library()

    # -- wine tools --------------------------------------------------------
    def _wine_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.addWidget(QLabel("Tools for the working prefix."))
        grid = [("Wine configuration", ["winecfg"]), ("Registry editor", ["regedit"]), ("Control panel", ["control"]),
                ("Task manager", ["taskmgr"]), ("Uninstall programs", ["uninstaller"]), ("File explorer", ["explorer"]),
                ("Restart prefix", ["wineboot", "-r"]), ("Stop everything in prefix", ["wineserver", "-k"])]
        row = None
        for i, (text, cmd) in enumerate(grid):
            if i % 2 == 0:
                row = QHBoxLayout()
                lay.addLayout(row)
            b = QPushButton(text)
            b.clicked.connect(lambda _=False, c=cmd: self.w_run(c))
            row.addWidget(b)
        row = QHBoxLayout()
        lay.addLayout(row)
        for text, fn in (("Run a program here...", self.w_program), ("Winetricks", self.w_winetricks), ("Protontricks", self.w_protontricks)):
            b = QPushButton(text)
            b.clicked.connect(fn)
            row.addWidget(b)
            if text == "Protontricks":
                self.pt_btn = b
        self.prefix.currentIndexChanged.connect(self._pt_state)
        lay.addStretch(1)
        self.tabs.addTab(w, "Wine tools")
        self._pt_state()

    def _links_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        note = QLabel("Some programs (launchers that log in through your browser, for example) register links like "
                      "sgup:// inside Wine, where your browser cannot see them. Set one up here and clicking such a link "
                      "in the browser opens it in the program, in this prefix, with its saved settings.")
        note.setWordWrap(True)
        lay.addWidget(note)
        self.ln_list = QListWidget()
        lay.addWidget(self.ln_list, 1)
        row = QHBoxLayout()
        self.ln_rescan = QPushButton("Rescan")
        self.ln_rescan.clicked.connect(self.ln_refresh)
        self.ln_add = QPushButton("Set up link handler")
        self.ln_add.clicked.connect(self.ln_register)
        self.ln_del = QPushButton("Remove handler")
        self.ln_del.clicked.connect(self.ln_unregister)
        for b in (self.ln_rescan, self.ln_add, self.ln_del):
            row.addWidget(b)
        lay.addLayout(row)
        row = QHBoxLayout()
        self.ln_uri = QLineEdit()
        self.ln_uri.setPlaceholderText("Or paste a link here, e.g. sgup://sns/steam?code=...")
        self.ln_send = QPushButton("Open in program")
        self.ln_send.clicked.connect(self.ln_open)
        row.addWidget(self.ln_uri, 1)
        row.addWidget(self.ln_send)
        lay.addLayout(row)
        self.ln_note = QLabel("")
        self.ln_note.setWordWrap(True)
        self.ln_note.setMinimumHeight(self.ln_note.fontMetrics().lineSpacing() * 2)
        self.ln_note.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        lay.addWidget(self.ln_note)
        self.tabs.addTab(w, "Links")
        self.prefix.currentIndexChanged.connect(self.ln_refresh)
        self.ln_refresh()

    def ln_refresh(self, *_):
        self.ln_list.clear()
        prefix = self.cur_prefix()
        mine = ps.registered()
        for d in ps.scan(prefix) if prefix else []:
            if d["protected"]:
                state = "never taken over (belongs to the desktop)"
            elif not d["exists"]:
                state = "program not found"
            elif d["scheme"] in mine:
                state = "set up" if ps.handler_state(d["scheme"]) == "ours" else "set up, but another app is the default"
            else:
                state = "not set up"
            it = QListWidgetItem(f"{d['scheme']}://   →   {os.path.basename(d['exe_win'].replace(chr(92), '/'))}   ({state})")
            it.setData(Qt.UserRole, d)
            self.ln_list.addItem(it)
        if self.ln_list.count() == 0:
            self.ln_list.addItem("No program in this prefix has registered a link type.")
            self.ln_list.item(0).setFlags(Qt.NoItemFlags)

    def _ln_sel(self):
        it = self.ln_list.currentItem()
        d = it.data(Qt.UserRole) if it else None
        if not d:
            self.ln_note.setText("Pick a link type from the list first.")
        return d

    def ln_register(self):
        d = self._ln_sel()
        if not d:
            return
        try:
            ps.register(d["scheme"], self.cur_prefix(), SCRIPT_DIR, os.path.basename(d["exe_win"].replace("\\", "/")))
            self.ln_note.setText(f"{d['scheme']}:// links now open in {os.path.basename(d['exe_win'].replace(chr(92), '/'))}. "
                                 "The program has to be running already if it waits for the link, as it does on Windows.")
        except (ValueError, OSError) as e:
            self.ln_note.setText(str(e))
        self.ln_refresh()

    def ln_unregister(self):
        d = self._ln_sel()
        if d:
            self.ln_note.setText("Removed." if ps.unregister(d["scheme"]) else "That link type had no handler from this program.")
            self.ln_refresh()

    def ln_open(self):
        uri = self.ln_uri.text().strip()
        m = re.match(r"^([A-Za-z][A-Za-z0-9+.\-]+):", uri)
        if not m or m.group(1).lower() not in ps.registered():
            self.ln_note.setText("Set up the handler for that link type first, then paste the link.")
            return
        subprocess.Popen([str(SCRIPT_DIR / "proton-launch.sh"), "--no-terminal", "--scheme", m.group(1).lower(), uri],
                         start_new_session=True)
        self.ln_note.setText("Link sent to the program.")

    def _pt_state(self):
        p = Path(self.cur_prefix() or "/")
        self.pt_btn.setEnabled(p.name.isdigit() and p.parent.name == "compatdata")

    def _wine(self):
        c, pfx = self.ctx(), self.cur_prefix()
        wine = wine_for(c.get("runner", ""), c.get("wine_bin", ""))
        if not pfx or not wine:
            QMessageBox.warning(self, "Wine tools", "Pick a prefix, and make sure a Proton runner or Wine is available.")
            return None
        if not (pp.prefix_root(pfx) / "drive_c").is_dir():
            QMessageBox.warning(self, "Wine tools", "This prefix is not initialised yet. Launch a program in it once first.")
            return None
        return wine, wine_env(pfx, wine)

    def w_run(self, cmd):
        r = self._wine()
        if r:
            wine, env = r
            argv = [str(Path(wine).with_name("wineserver")), "-k"] if cmd[0] == "wineserver" else [wine] + cmd
            subprocess.Popen(argv, env=env, start_new_session=True)

    def w_program(self):
        r = self._wine()
        f = r and QFileDialog.getOpenFileName(self, "Program", "", "Programs (*.exe *.msi *.bat);;All files (*)")[0]
        if f:
            wine, env = r
            subprocess.Popen([wine, f], env=env, cwd=os.path.dirname(f), start_new_session=True)

    def w_winetricks(self):
        r = self._wine()
        if r:
            if not pp.which("winetricks"):
                return QMessageBox.warning(self, "Winetricks", "winetricks not found in PATH.")
            subprocess.Popen(["winetricks", "--gui"], env=r[1], start_new_session=True)

    def w_protontricks(self):
        if not pp.which("protontricks"):
            return QMessageBox.warning(self, "Protontricks", "protontricks not found in PATH.")
        subprocess.Popen(["protontricks", Path(self.cur_prefix()).name, "--gui"], start_new_session=True)

    # -- diagnostics -------------------------------------------------------
    def _diag_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.addWidget(QLabel("Crash helper: scans the log of the last run for known problems."))
        row = QHBoxLayout()
        b = QPushButton("Scan last run")
        b.clicked.connect(self.d_scan)
        o = QPushButton("Open log folder")
        o.clicked.connect(lambda: subprocess.Popen(["xdg-open", str(pp.STATE)], start_new_session=True))
        row.addWidget(b)
        row.addWidget(o)
        row.addStretch()
        lay.addLayout(row)
        self.fix_host = QWidget()
        self.fix_lay = QVBoxLayout(self.fix_host)
        self.fix_lay.setContentsMargins(0, 0, 0, 0)
        from PySide6.QtWidgets import QScrollArea, QFrame
        fs = QScrollArea()
        fs.setWidgetResizable(True)
        fs.setFrameShape(QFrame.NoFrame)
        fs.setFixedHeight(96)                       # same height with 0 or 5 suggested fixes
        fs.setWidget(self.fix_host)
        self.fix_lay.setAlignment(Qt.AlignTop)
        lay.addWidget(fs)
        self.diag = QPlainTextEdit()
        self.diag.setReadOnly(True)
        lay.addWidget(self.diag, 1)
        lay.addWidget(QLabel("What a launch will do  (resolved by the real launcher, nothing is started)"))
        row = QHBoxLayout()
        self.plan_prog = QComboBox()
        self.plan_prog.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.plan_prog.setMinimumContentsLength(20)
        self.plan_sb = QCheckBox("Sandboxed")
        show = QPushButton("Refresh")
        show.clicked.connect(self.d_plan)
        row.addWidget(self.plan_prog, 1)
        row.addWidget(self.plan_sb)
        row.addWidget(show)
        lay.addLayout(row)
        self.plan_view = QPlainTextEdit()
        self.plan_view.setReadOnly(True)
        self.plan_view.setLineWrapMode(QPlainTextEdit.NoWrap)
        mono = self.plan_view.font()
        mono.setFamily("monospace")
        self.plan_view.setFont(mono)
        lay.addWidget(self.plan_view, 1)
        self.plan_prog.currentIndexChanged.connect(self._plan_prog_changed)
        self.tabs.addTab(w, "Crash helper")
        self.tabs.currentChanged.connect(lambda i: (self.d_scan(), self.fill_plan_programs(), self.d_plan())
                                         if self.tabs.tabText(i) == "Crash helper" else None)

    def d_scan(self):
        log = pp.STATE / "last-run.log"
        try:
            text = log.read_text(errors="replace")
        except OSError:
            self.diag.setPlainText("No log yet. Launch something first.")
            return
        hints = pp.scan_log(text)
        last = pa.read_last_run()
        failed = last.get("exit") not in (None, 0) or (last.get("seconds") if last.get("seconds") is not None else 99) < pa.SHORT_RUN_SECONDS
        d = sm.diagnose(text, last.get("exe"), failed)
        self.d_fixes(d["fixes"])
        parts = []
        if d["changes"]:
            parts.append("Changed since this program last worked:\n" + "\n".join(
                f"• {k}: {sm._show(a)} → {sm._show(b)}" for k, (a, b) in d["changes"].items()))
        parts += ["• " + n for n in d["notes"]]
        parts += ["• " + h for h in hints]
        out = "Possible causes:\n\n" + "\n\n".join(parts) if parts else "Nothing recognisable found."
        self.diag.setPlainText(out + "\n\n---- last lines ----\n" + "\n".join(text.splitlines()[-60:]))

    # -- one-click fixes ---------------------------------------------------
    def d_fixes(self, fixes):
        while self.fix_lay.count():
            w = self.fix_lay.takeAt(0).widget()
            if w:
                w.deleteLater()
        last = pa.read_last_run()
        for f in fixes:
            if f["kind"] == "winetricks":
                b = QPushButton(f["label"])
                b.clicked.connect(lambda _=False, f=f, btn=b: self.d_apply_fix(f, last, btn))
            else:
                b = QPushButton(("Try and relaunch: " if f.get("generic") else "Fix and relaunch: ") + f["label"])
                b.clicked.connect(lambda _=False, f=f: self.d_fix_now(f, last))
            b.setToolTip(f.get("why", ""))
            self.fix_lay.addWidget(b)
        h = sm.last_fix(last["exe"]) if last.get("exe") else None
        if h:
            u = QPushButton("Undo the last fix (" + ", ".join(f"{k} = {sm._show(v)}" for k, v in h["patch"].items()) + ")")
            u.setToolTip("Puts this program's settings back the way they were before the last fix.")
            u.clicked.connect(self.d_undo)
            self.fix_lay.addWidget(u)
        if last.get("exe") and (fixes or (last.get("exit") not in (None, 0))):
            r = QPushButton("Relaunch " + os.path.basename(last["exe"]))
            r.clicked.connect(lambda: self.launch(last["exe"], last.get("prefix", ""), bool(last.get("sandbox"))))
            self.fix_lay.addWidget(r)
        if not fixes and self.fix_lay.count() == 0:
            self.fix_lay.addWidget(QLabel("No known fix for the last run."))
        apply_icons(self.fix_host)

    def d_fix_now(self, fix, last):
        exe = last.get("exe")
        if not exe:
            return
        if fix["kind"] == "profile":
            (self.ctx().get("patch") or sm.apply_patch)(exe, fix["patch"], fix.get("id", ""))
        elif last.get("prefix"):
            pa.clear_cache(last["prefix"])
        self.launch(exe, last.get("prefix", ""), bool(last.get("sandbox")))
        self.d_scan()

    def d_undo(self):
        last = pa.read_last_run()
        if last.get("exe"):
            (self.ctx().get("unpatch") or sm.undo_last)(last["exe"])
            self.d_scan()

    def d_apply_fix(self, fix, last, btn):
        c = self.ctx()
        wine = wine_for(last.get("runner", "") or c.get("runner", ""), c.get("wine_bin", ""))
        prefix = last.get("prefix", "")
        if not wine or not prefix or not (pp.prefix_root(prefix) / "drive_c").is_dir():
            return QMessageBox.warning(self, "Fix", "Could not find the runner or the prefix of the last run.")
        if not pp.which("winetricks"):
            return QMessageBox.warning(self, "Fix", "winetricks is not installed.")
        btn.setEnabled(False)
        btn.setText("Installing... this can take a few minutes")
        def done(r, e):
            if e:
                btn.setText(fix["label"])
                btn.setEnabled(True)
                return self.err("Fix", e)
            ok, out = r
            btn.setText(("Done: " if ok else "Failed: ") + fix["label"])
            btn.setEnabled(not ok)
            if not ok:
                QMessageBox.warning(self, "Fix", out or "winetricks failed.")
        self.job(lambda _p: pa.run_winetricks(prefix, wine, fix["verbs"]), done)

    # -- launch plan -------------------------------------------------------
    def fill_plan_programs(self):
        keep = self.plan_prog.currentData()
        self.plan_prog.blockSignals(True)
        self.plan_prog.clear()
        seen = set()
        store = pp.load_store()
        c = self.ctx()
        entries = []
        if c.get("exe"):
            entries.append((os.path.basename(c["exe"]) + "  (this window)", c["exe"], "", False))
        for e in store["library"]:
            entries.append((e["name"] + "  (library)", e["exe"], e["prefix"], e["sandbox"]))
        for exe in store["recent"]:
            entries.append((os.path.basename(exe) + "  (recent)", exe, "", False))
        for label, exe, pfx, sb in entries:
            if exe not in seen:
                seen.add(exe)
                self.plan_prog.addItem(label, {"exe": exe, "prefix": pfx, "sandbox": sb})
        for i in range(self.plan_prog.count()):
            if keep and self.plan_prog.itemData(i)["exe"] == keep["exe"]:
                self.plan_prog.setCurrentIndex(i)
        self.plan_prog.blockSignals(False)
        self._plan_prog_changed()

    def _plan_prog_changed(self, *_):
        d = self.plan_prog.currentData()
        if d:
            self.plan_sb.setChecked(bool(d["sandbox"]))

    def d_plan(self):
        d = self.plan_prog.currentData()
        if not d:
            self.plan_view.setPlainText("Open the settings for a program (right-click it > Settings), or add one to the Library, "
                                        "to see what its launch will do.")
            return
        cmd = [str(SCRIPT_DIR / "proton-launch.sh"), "--dry-run"] + (["--sandbox"] if self.plan_sb.isChecked() else []) + [d["exe"]]
        if not os.access(cmd[0], os.X_OK):
            cmd[0] = "proton-launch.sh"
        env = dict(os.environ)
        if d["prefix"]:
            env["PROTON_PREFIX_FORCE"] = d["prefix"]
        def run(_p):
            r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
            return r.stdout + (("\n" + r.stderr) if r.stderr.strip() else "")
        self.job(run, lambda r, e: self.plan_view.setPlainText(str(e) if e else r))
