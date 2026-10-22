#!/usr/bin/env python3
"""
Network permission prompt for the Proton sandbox.

Prints one JSON line: {"verdict": "allow_once" | "allow_always" | "deny" | "deny_always" | "timeout"}
Default (Enter / Esc / close / timeout) is deny. Never auto-allows.
"""
import argparse
import json
import sys

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QApplication, QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout,
)


class Prompt(QDialog):
    def __init__(self, exe, ip, port, host, local, timeout):
        super().__init__()
        self.verdict = "timeout"
        self.left = timeout
        self.setWindowTitle("Sandbox network request")
        self.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        self.setMinimumWidth(460)

        lay = QVBoxLayout(self)
        head = QLabel(f"<b>{self._esc(exe)}</b> wants to go online")
        head.setTextFormat(Qt.RichText)
        lay.addWidget(head)

        dest = f"{host}  ({ip})" if host else ip
        d = QLabel(f"{dest}  port {port}")
        d.setTextFormat(Qt.PlainText)
        d.setTextInteractionFlags(Qt.TextSelectableByMouse)
        f = d.font()
        f.setPointSize(f.pointSize() + 2)
        d.setFont(f)
        lay.addWidget(d)

        if local:
            w = QLabel("This is a local-network / loopback address, not the internet.")
            w.setStyleSheet("color: #c0392b; font-weight: bold;")
            w.setWordWrap(True)
            lay.addWidget(w)

        self.count = QLabel()
        lay.addWidget(self.count)

        row = QHBoxLayout()
        deny = QPushButton("Deny")
        deny.setDefault(True)
        deny.clicked.connect(lambda: self.done_with("deny"))
        once = QPushButton("Allow once")
        once.setToolTip("Allow this destination until the program exits")
        once.clicked.connect(lambda: self.done_with("allow_once"))
        always = QPushButton("Always allow")
        always.setToolTip("Remember for this program")
        always.clicked.connect(lambda: self.done_with("allow_always"))
        never = QPushButton("Always deny")
        never.clicked.connect(lambda: self.done_with("deny_always"))
        for b in (deny, never, once, always):
            row.addWidget(b)
        lay.addLayout(row)
        deny.setFocus()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(1000)
        self.tick(first=True)

    @staticmethod
    def _esc(s):
        return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    def tick(self, first=False):
        if not first:
            self.left -= 1
        if self.left <= 0:
            self.verdict = "timeout"
            self.reject()
            return
        self.count.setText(f"Denied automatically in {self.left}s")

    def done_with(self, verdict):
        self.verdict = verdict
        self.accept()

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
    a = ap.parse_args(argv)
    app = QApplication(sys.argv[:1])
    dlg = Prompt(a.exe, a.ip, a.port, a.host, a.local, a.timeout)
    dlg.show()
    dlg.activateWindow()
    app.alert(dlg)
    dlg.exec()
    print(json.dumps({"verdict": dlg.verdict}))


if __name__ == "__main__":
    main()
