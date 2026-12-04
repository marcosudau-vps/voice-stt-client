"""``python -m voice_stt_client.ui.floating_overlay.testlab`` – start the test lab."""

from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Floating Overlay Widget – Testlabor")
    ap.add_argument("--smoke", type=float, default=0.0,
                    help="nach N Sekunden automatisch beenden (Start-Smoke-Test)")
    ap.add_argument("--target-app", action="store_true",
                    help="nur das unabhängige Zielfenster starten (für eingefrorene Builds)")
    args, rest = ap.parse_known_args(argv)
    if args.target_app:
        from .target_app import main as target_main
        return target_main(rest)
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from .window import TestLabWindow

    app = QApplication.instance() or QApplication(sys.argv[:1])
    win = TestLabWindow()
    win.show()
    if args.smoke > 0:
        def finish() -> None:
            ok = win.overlay.is_visible() and not win.overlay.is_disposed
            import dynamic_icon_engine
            from dynamic_icon_engine import GraphicSet

            from .._version import __version__
            gs = GraphicSet.load_default()  # proves engine resources are present (also when frozen)
            print(f"TESTLAB_SMOKE_OK visible={ok} frozen={getattr(sys, 'frozen', False)} "
                  f"overlay={__version__} engine={dynamic_icon_engine.__version__} "
                  f"graphic_set={gs.name} diagnostics={win.overlay.diagnostics()}", flush=True)
            win.close()
            app.quit()
        win.sim.start("Normal")
        QTimer.singleShot(int(args.smoke * 1000), finish)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
