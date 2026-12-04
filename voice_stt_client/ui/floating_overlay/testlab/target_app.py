"""Independent target/editor window – runs as a SEPARATE PROCESS.

Used by the test lab (manual focus / click-through check) and by the native
tests. With ``--report`` it writes JSON lines about received input to stdout
(mouse presses, wheel, keys, focus, caret) and accepts simple commands on
stdin (``geom x y w h``, ``state``, ``quit``). It never logs transcript text
of the overlay (it cannot see it) and touches no other program.
"""

from __future__ import annotations

import argparse
import json
import sys
import threading

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import QApplication, QLabel, QPlainTextEdit, QVBoxLayout, QWidget


class _Stdin(QObject):
    line = Signal(str)


class TargetWindow(QWidget):
    def __init__(self, report: bool) -> None:
        super().__init__()
        self.setWindowTitle("Overlay-Testziel (separater Prozess)")
        self._report = report
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("Unabhängiges Zielfenster: hier tippen/klicken/scrollen. "
                             "Das Overlay darf weder Fokus noch Caret verändern."))
        self.edit = QPlainTextEdit()
        self.edit.setPlainText("\n".join(f"Zeile {i:03d} – Zielanwendung, Caret darf nicht springen."
                                         for i in range(1, 301)))
        lay.addWidget(self.edit)
        self.edit.viewport().installEventFilter(self)
        self.edit.installEventFilter(self)
        self.edit.cursorPositionChanged.connect(lambda: self.emit("caret", pos=self.edit.textCursor().position()))
        self.edit.verticalScrollBar().valueChanged.connect(lambda v: self.emit("scroll", value=v))
        self.resize(720, 420)

    def emit(self, kind: str, **data) -> None:
        if self._report:
            print(json.dumps({"event": kind, **data}), flush=True)

    def state(self) -> dict:
        return {"caret": self.edit.textCursor().position(), "scroll": self.edit.verticalScrollBar().value(),
                "active": self.isActiveWindow(), "focus": self.edit.hasFocus(), "hwnd": int(self.winId()),
                "chars": len(self.edit.toPlainText())}

    def eventFilter(self, obj, ev) -> bool:  # noqa: N802
        t = ev.type()
        if t == QEvent.Type.MouseButtonPress:
            self.emit("press", button=int(ev.button().value), x=ev.position().x(), y=ev.position().y())
        elif t == QEvent.Type.Wheel:
            self.emit("wheel", dy=ev.angleDelta().y())
        elif t == QEvent.Type.KeyPress:
            self.emit("key", text=ev.text())
        elif t == QEvent.Type.FocusIn and obj is self.edit:
            self.emit("focus_in")
        elif t == QEvent.Type.FocusOut and obj is self.edit:
            self.emit("focus_out")
        return False

    def command(self, line: str) -> None:
        parts = line.split()
        if not parts:
            return
        if parts[0] == "geom" and len(parts) == 5:
            x, y, w, h = (int(p) for p in parts[1:])
            self.setGeometry(x, y, w, h)
            self.emit("geom", x=self.geometry().x(), y=self.geometry().y())
        elif parts[0] == "state":
            self.emit("state", **self.state())
        elif parts[0] == "quit":
            QApplication.quit()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", action="store_true")
    args = ap.parse_args(argv)
    app = QApplication(sys.argv[:1])
    w = TargetWindow(args.report)
    w.show()
    if args.report:
        bridge = _Stdin()
        bridge.line.connect(w.command)

        def reader() -> None:
            for line in sys.stdin:
                bridge.line.emit(line.strip())
            bridge.line.emit("quit")

        threading.Thread(target=reader, daemon=True).start()
        QTimer.singleShot(0, lambda: w.emit("ready", **w.state()))
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
