#!/usr/bin/env python3
"""
Network permission prompt for the Proton sandbox.

Prints one JSON line: {"verdict": "allow_once" | "allow_always" | "deny" | "deny_always" | "timeout",
                       "scope": "host" | "domain"}
Default (Enter / Esc / close / timeout) is deny. Never auto-allows.

Layout: app icon and name, what it wants to reach, how long the answer should last, whether it covers just that
host or the whole domain, and Deny / Allow. Details (IP, port, program) fold out under the chevron.
"""
import argparse
import json
import socket
import sys

from PySide6.QtCore import QEvent, QObject, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QFrame, QHBoxLayout, QLabel, QProgressBar, QPushButton, QRadioButton,
    QVBoxLayout, QWidget,
)

SECOND_LEVEL = {"co", "com", "org", "net", "gov", "edu", "ac", "or", "ne", "go"}


def registrable(host):
    """ad-net.com for ads.ad-net.com; bbc.co.uk for www.bbc.co.uk. Good enough for the common cases."""
    parts = host.lower().strip(".").split(".")
    if len(parts) <= 2:
        return ".".join(parts)
    if len(parts[-1]) == 2 and parts[-2] in SECOND_LEVEL and len(parts) >= 3:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def service_name(port):
    try:
        return socket.getservbyport(int(port))
    except (OSError, ValueError, OverflowError):
        return ""


def badge(letter, size):
    """Round coloured badge with the program's first letter, for programs without an icon."""
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    hue = (sum(map(ord, letter)) * 47) % 360
    p.setBrush(QColor.fromHsv(hue, 150, 190))
    p.setPen(Qt.NoPen)
    p.drawRoundedRect(0, 0, size, size, size * 0.22, size * 0.22)
    p.setPen(Qt.white)
    f = QFont()
    f.setBold(True)
    f.setPixelSize(int(size * 0.52))
    p.setFont(f)
    p.drawText(pm.rect(), Qt.AlignCenter, letter.upper())
    p.end()
    return pm


STYLE = """
#header { background: palette(alternate-base); border-bottom: 1px solid palette(mid); }
#app { font-size: 22px; font-weight: 600; }
#what { font-size: 13px; }
#sub { color: palette(placeholder-text); font-size: 12px; }
#warn { color: #c0392b; font-weight: 600; }
#details { background: palette(alternate-base); border: 1px solid palette(mid); border-radius: 6px; }
QPushButton { padding: 6px 14px; border-radius: 6px; border: 1px solid palette(mid); background: palette(button); }
QPushButton#deny { background: #e8590c; color: white; border: 1px solid #c2410c; font-weight: 600; min-width: 84px; }
QPushButton#deny:hover { background: #f06a1e; }
QPushButton#allow { background: #5fa80f; color: white; border: 1px solid #4a8a0b; font-weight: 600; min-width: 84px; }
QPushButton#allow:hover { background: #6bb915; }
QPushButton#chev { padding: 6px 9px; }
QProgressBar { border: none; background: palette(mid); max-height: 3px; border-radius: 1px; }
QProgressBar::chunk { background: palette(highlight); border-radius: 1px; }
"""


class _NoWheel(QObject):
    def eventFilter(self, obj, ev):            # the wheel must never change the duration by accident
        return ev.type() == QEvent.Wheel and isinstance(obj, QComboBox)


class Prompt(QDialog):
    def __init__(self, exe, ip, port, host, local, timeout, icon=None, path=""):
        super().__init__()
        self.verdict, self.scope = "timeout", "host"
        self.total = self.left = timeout
        self.host, self.local = host, local
        self.setWindowTitle("Sandbox network request")
        self.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        self.setMinimumWidth(500)
        self.setStyleSheet(STYLE)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---- header: icon, program, destination ----
        head = QWidget()
        head.setObjectName("header")
        h = QHBoxLayout(head)
        h.setContentsMargins(24, 22, 24, 20)
        h.setSpacing(18)
        pic = QLabel()
        pm = QPixmap(icon) if icon else QPixmap()
        if pm.isNull():
            ic = QIcon.fromTheme("wine")
            if ic.isNull():
                ic = QIcon.fromTheme("application-x-executable")
            pm = ic.pixmap(64, 64) if not ic.isNull() else badge((exe[:1] or "?"), 64)
        pic.setPixmap(pm.scaled(64, 64, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        pic.setFixedSize(64, 64)
        h.addWidget(pic, 0, Qt.AlignTop)
        col = QVBoxLayout()
        col.setSpacing(4)
        app = QLabel(exe)
        app.setObjectName("app")
        app.setTextFormat(Qt.PlainText)
        app.setWordWrap(True)
        what = QLabel("wants to connect to " + (f"<b>{self._esc(host)}</b>" if host else f"<b>{self._esc(ip)}</b>"))
        what.setObjectName("what")
        what.setTextFormat(Qt.RichText)
        what.setWordWrap(True)
        what.setTextInteractionFlags(Qt.TextSelectableByMouse)
        svc = service_name(port)
        sub = QLabel(f"port {port}" + (f"  ({svc})" if svc else "") + (f"   ·   {ip}" if host else ""))
        sub.setObjectName("sub")
        sub.setTextFormat(Qt.PlainText)
        sub.setTextInteractionFlags(Qt.TextSelectableByMouse)
        col.addWidget(app)
        col.addWidget(what)
        col.addWidget(sub)
        h.addLayout(col, 1)
        root.addWidget(head)

        # ---- options ----
        body = QVBoxLayout()
        body.setContentsMargins(24, 18, 24, 6)
        body.setSpacing(12)
        row = QHBoxLayout()
        self.duration = QComboBox()
        self.duration.addItem("Until the program quits", "once")
        self.duration.addItem("Forever", "forever")
        self.duration.setToolTip("Forever is remembered for this program and can be changed under Network rules in the settings.")
        row.addWidget(self.duration)
        row.addStretch(1)
        body.addLayout(row)

        self.r_host = self.r_domain = None
        if host:
            dom = registrable(host)
            self.r_host = QRadioButton(f"Only {host}")
            self.r_host.setChecked(True)
            body.addWidget(self.r_host)
            if dom != host.lower():
                self.r_domain = QRadioButton(f"Any server in {dom}")
                self.r_domain.setToolTip(f"Covers {dom} and every name below it, such as cdn.{dom}.")
                body.addWidget(self.r_domain)
        if local:
            w = QLabel("This is a local-network or loopback address, not the internet.")
            w.setObjectName("warn")
            w.setWordWrap(True)
            body.addWidget(w)

        self.details = QFrame()
        self.details.setObjectName("details")
        d = QVBoxLayout(self.details)
        d.setContentsMargins(12, 10, 12, 10)
        d.setSpacing(2)
        for k, v in (("Program", path or exe), ("Host", host or "(connecting by IP address, no name)"),
                     ("Address", f"{ip}   port {port}"), ("Protocol", "TCP")):
            l = QLabel(f"<span style='color:gray'>{k}</span>&nbsp;&nbsp;{self._esc(v)}")
            l.setTextFormat(Qt.RichText)
            l.setTextInteractionFlags(Qt.TextSelectableByMouse)
            l.setWordWrap(True)
            d.addWidget(l)
        self.details.hide()
        body.addWidget(self.details)
        root.addLayout(body)

        # ---- footer ----
        self.bar = QProgressBar()
        self.bar.setRange(0, max(1, timeout))
        self.bar.setValue(timeout)
        self.bar.setTextVisible(False)
        pad = QVBoxLayout()
        pad.setContentsMargins(24, 8, 24, 0)
        pad.addWidget(self.bar)
        root.addLayout(pad)

        foot = QHBoxLayout()
        foot.setContentsMargins(24, 10, 24, 18)
        foot.setSpacing(10)
        chev = QPushButton("⌄")
        chev.setObjectName("chev")
        chev.setToolTip("Details")
        chev.setCheckable(True)
        chev.toggled.connect(self._toggle_details)
        self.count = QLabel()
        self.count.setObjectName("sub")
        self.deny = QPushButton("Deny")
        self.deny.setObjectName("deny")
        self.deny.setDefault(True)
        self.deny.clicked.connect(lambda: self.answer(False))
        self.allow = QPushButton("Allow")
        self.allow.setObjectName("allow")
        self.allow.clicked.connect(lambda: self.answer(True))
        self.allow.setToolTip("Shortcut: A")
        foot.addWidget(chev)
        foot.addWidget(self.count, 1)
        foot.addWidget(self.deny)
        foot.addWidget(self.allow)
        root.addLayout(foot)
        self.deny.setFocus()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(1000)
        self.tick(first=True)

    @staticmethod
    def _esc(s):
        return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    def _toggle_details(self, on):
        self.details.setVisible(on)
        self.adjustSize()

    def tick(self, first=False):
        if not first:
            self.left -= 1
        if self.left <= 0:
            self.verdict = "timeout"
            self.reject()
            return
        self.bar.setValue(self.left)
        self.count.setText(f"Denied automatically in {self.left}s")

    def answer(self, allow):
        forever = self.duration.currentData() == "forever"
        self.verdict = ("allow_always" if forever else "allow_once") if allow else ("deny_always" if forever else "deny")
        self.scope = "domain" if (self.r_domain is not None and self.r_domain.isChecked()) else "host"
        self.accept()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_A and not e.modifiers():
            self.answer(True)
        elif e.key() == Qt.Key_D and not e.modifiers():
            self.answer(False)
        else:
            super().keyPressEvent(e)

    def reject(self):          # Esc / window close
        if self.verdict == "timeout" and self.left > 0:
            self.verdict = "deny"
        super().reject()


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--exe", required=True)
    ap.add_argument("--ip", required=True)
    ap.add_argument("--port", required=True)
    ap.add_argument("--host")
    ap.add_argument("--local", action="store_true")
    ap.add_argument("--timeout", type=int, default=30)
    ap.add_argument("--icon")
    ap.add_argument("--path", default="")
    a = ap.parse_args(argv)
    app = QApplication(sys.argv[:1])
    dlg_nowheel = _NoWheel(app)
    app.installEventFilter(dlg_nowheel)
    dlg = Prompt(a.exe, a.ip, a.port, a.host, a.local, a.timeout, a.icon, a.path)
    dlg.show()
    dlg.activateWindow()
    app.alert(dlg)
    dlg.exec()
    print(json.dumps({"verdict": dlg.verdict, "scope": dlg.scope}))


if __name__ == "__main__":
    main()
