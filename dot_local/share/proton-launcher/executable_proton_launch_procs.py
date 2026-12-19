#!/usr/bin/env python3
"""The "Running" tab: every Wine/Proton process on the machine, with CPU, RAM, GPU, VRAM and controls.
Sampling happens in a background thread that only runs while the tab is visible."""
import os
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QComboBox, QHBoxLayout, QHeaderView, QLabel, QMenu, QMessageBox, QPushButton,
    QSizePolicy, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

import proton_procs as pr
from proton_launch_tools import wine_env, wine_for

COLS = ["Process", "PID", "State", "CPU", "RAM", "GPU", "VRAM", "Threads", "Running", "Prefix"]
STATE = {"running": "running", "sleeping": "running", "disk-sleep": "running", "stopped": "FROZEN", "zombie": "exited",
         "tracing-stop": "FROZEN", "idle": "running"}


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024


def clock(sec):
    sec = int(sec)
    return f"{sec // 3600}:{sec // 60 % 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60}:{sec % 60:02d}"


class ProcsPanel(QWidget):
    """ctx() -> {runner, wine_bin}, used for Wine's own taskkill / wineserver -k."""

    def __init__(self, ctx):
        super().__init__()
        self.ctx = ctx
        self.col = pr.Collector()
        self.rows = {}
        lay = QVBoxLayout(self)

        self.table = QTableWidget(0, len(COLS))
        self.table.setHorizontalHeaderLabels(COLS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._menu)
        self.table.itemSelectionChanged.connect(self._sel_changed)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.Interactive)
        hh.setStretchLastSection(True)
        for i, w in enumerate((190, 64, 74, 56, 80, 56, 80, 62, 70, 160)):
            self.table.setColumnWidth(i, w)
        lay.addWidget(self.table, 1)

        row = QHBoxLayout()
        self.b_exit = self._btn(row, "Exit", "Ask the program to close, like clicking its window's X, so it can save. "
                                "Uses Wine's taskkill where it can, otherwise SIGTERM.", self.do_exit)
        self.b_kill = self._btn(row, "Kill", "End the process immediately (SIGKILL). Unsaved data is lost.", self.do_kill)
        self.b_tree = self._btn(row, "Kill with children", "Kill the process and everything it started.", self.do_kill_tree)
        self.b_freeze = self._btn(row, "Suspend", "Freeze the selected processes (SIGSTOP): no CPU use, nothing responds, "
                                  "memory stays. Useful to pause a game.", self.do_suspend)
        self.b_thaw = self._btn(row, "Resume", "Continue frozen processes (SIGCONT).", self.do_resume)
        row.addStretch(1)
        self.prio = QComboBox()
        self.prio.addItem("Priority…", None)
        self.prio.addItem("Normal", 0)
        self.prio.addItem("Low (nice 10)", 10)
        self.prio.addItem("Lowest (nice 19)", 19)
        self.prio.setToolTip("Lower a process's CPU priority, for example a launcher left open in the background. "
                             "Raising it above normal needs root, so it isn't offered.")
        self.prio.activated.connect(self.do_prio)
        row.addWidget(self.prio)
        lay.addLayout(row)

        row = QHBoxLayout()
        self.b_all_freeze = self._btn(row, "Suspend whole prefix", "Freeze every program in the selected process's prefix "
                                      "(Wine's helper processes are left running).", lambda: self.do_prefix("freeze"))
        self.b_all_thaw = self._btn(row, "Resume whole prefix", "Unfreeze them again.", lambda: self.do_prefix("thaw"))
        self.b_stop = self._btn(row, "Stop everything in prefix", "Wine's own `wineserver -k`: ends every process in the prefix cleanly.",
                                lambda: self.do_prefix("stop"))
        row.addStretch(1)
        lay.addLayout(row)

        self.machine = QLabel("")
        self.machine.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.machine.setFixedHeight(22)
        self.machine.setToolTip("Machine-wide sensors. Linux has no per-process power meter, so power is only shown for the "
                                "GPU, the CPU package (when readable) and the battery.")
        lay.addWidget(self.machine)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.col.start()
        self._sel_changed()

    def _btn(self, row, text, tip, fn):
        b = QPushButton(text)
        b.setToolTip(tip)
        b.clicked.connect(fn)
        row.addWidget(b)
        return b

    # -- sampling ---------------------------------------------------------------------------------------------------
    def showEvent(self, e):
        super().showEvent(e)
        self.col.active.set()
        self.timer.start(1000)
        self.refresh()

    def hideEvent(self, e):
        super().hideEvent(e)
        self.col.active.clear()
        self.timer.stop()

    def closeEvent(self, e):
        self.col.stop()
        super().closeEvent(e)

    def refresh(self):
        snap = self.col.snapshot()
        rows = snap["rows"]
        self.rows = {r["pid"]: r for r in rows}
        keep = set(self.selected())
        t = self.table
        t.setUpdatesEnabled(False)
        bar = t.verticalScrollBar().value()
        t.setRowCount(len(rows))
        for i, r in enumerate(rows):
            vals = [r["name"], str(r["pid"]), STATE.get(r["status"], r["status"]), f"{r['cpu']:.0f}%", human(r["rss"]),
                    f"{r['gpu']:.0f}%" if r["gpu"] or r["vram"] else "–", human(r["vram"]) if r["vram"] else "–",
                    str(r["threads"]), clock(r["age"]), os.path.basename(r["prefix"].rstrip("/")) or r["prefix"]]
            for c, v in enumerate(vals):
                it = t.item(i, c)
                if it is None:
                    it = QTableWidgetItem()
                    t.setItem(i, c, it)
                it.setText(v)
                it.setData(Qt.UserRole, r["pid"])
                it.setToolTip(r["cmd"])
                it.setTextAlignment((Qt.AlignRight if c in (1, 3, 4, 5, 6, 7, 8) else Qt.AlignLeft) | Qt.AlignVCenter)
                dim = r["background"]
                it.setForeground(QColor("#c0392b") if r["status"] == "stopped" else
                                 self.palette().placeholderText().color() if dim else self.palette().text().color())
            if r["pid"] in keep:
                t.selectRow(i) if not t.selectionModel().isRowSelected(i) else None
        t.verticalScrollBar().setValue(bar)
        t.setUpdatesEnabled(True)
        self.machine.setText(self._machine_text(snap["machine"], rows))
        self._sel_changed()

    @staticmethod
    def _machine_text(m, rows):
        parts = [f"{len([r for r in rows if not r['background']])} programs, Wine RAM {human(sum(r['rss'] for r in rows))}"]
        if "gpu_busy" in m:
            g = f"GPU {m['gpu_busy']:.0f}%"
            if "gpu_w" in m:
                g += f" {m['gpu_w']:.0f} W"
            if "gpu_c" in m:
                g += f" {m['gpu_c']:.0f}°C"
            if "vram_total" in m:
                g += f"  VRAM {human(m['vram_used'])} / {human(m['vram_total'])}"
            parts.append(g)
        if "cpu_w" in m:
            parts.append(f"CPU package {m['cpu_w']:.0f} W")
        if "battery_w" in m:
            parts.append(f"battery draining {m['battery_w']:.0f} W")
        return "   ·   ".join(parts)

    # -- selection / actions ----------------------------------------------------------------------------------------
    def selected(self):
        return sorted({self.table.item(i.row(), 0).data(Qt.UserRole) for i in self.table.selectedIndexes() if self.table.item(i.row(), 0)})

    def _sel_changed(self):
        on = bool(self.selected())
        for b in (self.b_exit, self.b_kill, self.b_tree, self.b_freeze, self.b_thaw, self.b_all_freeze, self.b_all_thaw,
                  self.b_stop, self.prio):
            b.setEnabled(on)

    def _wine(self):
        c = self.ctx()
        wine = wine_for(c.get("runner", ""), c.get("wine_bin", ""))
        return wine

    def do_exit(self):
        for pid in self.selected():
            r = self.rows.get(pid)
            if not r:
                continue
            wine = self._wine()
            env = wine_env(r["prefix"], wine) if wine and os.path.isdir(r["prefix"]) else None
            if not (env and pr.graceful_close(r["name"], wine, env)):
                pr.terminate([pid])

    def do_kill(self):
        pr.kill(self.selected())

    def do_kill_tree(self):
        pids = set()
        for p in self.selected():
            pids.update(pr.tree(p))
        pr.kill(pids)

    def do_suspend(self):
        pr.suspend(self.selected())

    def do_resume(self):
        pr.resume(self.selected())

    def do_prio(self, i):
        v = self.prio.itemData(i)
        if v is not None:
            pr.set_nice(self.selected(), v)
        self.prio.setCurrentIndex(0)

    def do_prefix(self, what):
        sel = [self.rows[p] for p in self.selected() if p in self.rows]
        if not sel:
            return
        prefix = sel[0]["prefix"]
        members = [r for r in self.rows.values() if r["prefix"] == prefix]
        if what in ("freeze", "thaw"):
            pids = [r["pid"] for r in members if not r["background"]]
            (pr.suspend if what == "freeze" else pr.resume)(pids)
        elif what == "stop":
            if QMessageBox.question(self, "Stop everything", f"End every process in the prefix “{os.path.basename(prefix)}”?\n"
                                    "Unsaved data in those programs is lost.") != QMessageBox.Yes:
                return
            wine = self._wine()
            if wine and os.path.isdir(prefix):
                import subprocess
                subprocess.Popen([str(Path(wine).with_name("wineserver")), "-k"], env=wine_env(prefix, wine), start_new_session=True)
            else:
                pr.kill([r["pid"] for r in members])

    def _menu(self, pos):
        sel = self.selected()
        if not sel:
            return
        m = QMenu(self)
        for text, fn in (("Exit", self.do_exit), ("Kill", self.do_kill), ("Kill with children", self.do_kill_tree), (None, None),
                         ("Suspend", self.do_suspend), ("Resume", self.do_resume), (None, None),
                         ("Copy PID", lambda: QApplication.clipboard().setText(" ".join(map(str, sel)))),
                         ("Copy command line", lambda: QApplication.clipboard().setText(self.rows.get(sel[0], {}).get("cmd", "")))):
            if text is None:
                m.addSeparator()
            else:
                m.addAction(text, fn)
        m.exec(self.table.viewport().mapToGlobal(pos))
