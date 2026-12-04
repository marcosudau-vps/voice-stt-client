"""Native click-through and focus in the real desktop over a private test process."""

import ctypes
from ctypes import wintypes
import json
import os
import queue
import subprocess
import sys
from threading import Thread
from time import monotonic
import unittest

from PySide6.QtCore import QPoint
from PySide6.QtGui import QCursor, QGuiApplication
from voice_stt_client.ui.floating_overlay import native

from tests.test_obs050_ui import QtTestCase
from tests.test_ui_application import FakeBridge, FakeGuard, FakeHotkeyBackend, FakeLedFeedback
from tests.test_v2_final_overlay import composed_frame
from voice_stt_client.core.activation_mirror import ActivationView, SegmentView
from voice_stt_client.core.config import AppConfig
from voice_stt_client.core.protocol_v2 import InputPhase
from voice_stt_client.ui.v2_application import V2DesktopApplication


@unittest.skipUnless(sys.platform == 'win32' and os.environ.get('VOICE_STT_NATIVE_INPUT') == '1',
                     'native input requires the private Windows fixture')
class NativeOverlayTests(QtTestCase):
    def test_auto_open_and_passive_input_keep_foreground_in_own_target(self):
        self.assertEqual(self.application.platformName(), 'windows')
        user32 = ctypes.WinDLL('user32', use_last_error=True)
        user32.mouse_event.argtypes = (
            ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_size_t)
        target = subprocess.Popen(
            [sys.executable, '-c',
             'import json, os; print(json.dumps(dict(event="owner", pid=os.getpid())), flush=True); '
             'from voice_stt_client.ui.floating_overlay.testlab.target_app import main; raise SystemExit(main(["--report"]))'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding='utf-8',
        )
        events = queue.Queue()

        def read_target():
            for line in target.stdout:
                events.put(json.loads(line))

        def command(value):
            target.stdin.write(value + '\n')
            target.stdin.flush()

        def stop():
            try:
                command('quit')
                target.wait(5)
            except (OSError, subprocess.TimeoutExpired):
                target.kill()
                target.wait(5)
            reader.join(5)
            target.stdin.close()
            target.stdout.close()

        reader = Thread(target=read_target, daemon=True)
        reader.start()
        self.addCleanup(stop)
        old_cursor = QCursor.pos()
        self.addCleanup(QCursor.setPos, old_cursor)

        def expect(name, timeout=5):
            deadline = monotonic() + timeout
            while monotonic() < deadline:
                self.application.processEvents()
                try:
                    item = events.get(timeout=.01)
                except queue.Empty:
                    continue
                if item.get('event') == name:
                    return item
            self.fail(f'Own test target did not report {name}')

        target_pid = expect('owner', 15)['pid']
        hwnd = expect('ready', 15)['hwnd']
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(owner))
        self.assertEqual(owner.value, target_pid)
        area = QGuiApplication.primaryScreen().availableGeometry()
        width, height = min(750, area.width() - 40), min(460, area.height() - 40)
        x, y = area.center().x() - width // 2, area.center().y() - height // 2
        command(f'geom {x} {y} {width} {height}')
        expect('geom')
        # The Windows foreground lock may leave a process started by the test
        # shell behind an unrelated window. Raise only our verified fixture.
        self.assertTrue(user32.SetWindowPos(
            wintypes.HWND(hwnd), wintypes.HWND(-1), 0, 0, 0, 0, 0x0013))
        config = AppConfig()
        config.v2_overlay.center = (x + 95, y + height // 2)
        config.v2_overlay.appearance.update(animations='off', panel_width=260, linger_s=0.0)
        bridge = FakeBridge()
        desktop = V2DesktopApplication(self.application, config, FakeGuard(), bridge=bridge,
                                       led_feedback=FakeLedFeedback(), hotkey_backend=FakeHotkeyBackend())
        self.addCleanup(desktop.shutdown)
        self.assertTrue(desktop.start())
        widget = desktop.overlay.widget

        def target_point(point):
            screen = QGuiApplication.screenAt(point)
            origin, scale = screen.geometry().topLeft(), screen.devicePixelRatio()
            px = round(origin.x() + (point.x() - origin.x()) * scale)
            py = round(origin.y() + (point.y() - origin.y()) * scale)
            self.assertEqual(native.window_from_point_root(px, py), hwnd,
                             'Mouse input withheld because the point does not belong to the test process.')
            self.assertTrue(user32.SetCursorPos(px, py))
            self.assertEqual(native.window_from_point_root(px, py), hwnd)

        def click(point):
            target_point(point)
            user32.mouse_event(0x0002, 0, 0, 0, 0)
            user32.mouse_event(0x0004, 0, 0, 0, 0)
            expect('press')

        def state():
            command('state')
            return expect('state')

        click(QPoint(x + width - 90, y + height - 90))
        before = state()
        self.assertTrue(before['focus'])
        self.assertEqual(native.foreground_window(), hwnd)
        view = composed_frame(live=[ActivationView('A', 1)], phase=InputPhase.SEGMENT_ACTIVE, foreground='A',
                              segments=[SegmentView('A', 'a', 1, preview='Vorläufiger Text aus dem Client')])
        bridge.snapshot_changed.emit(view)
        self.pump(.15)
        self.assertTrue(widget.is_expanded())
        self.assertEqual(native.foreground_window(), hwnd)
        self.assertEqual(state()['caret'], before['caret'])
        handles = widget.native_handles()
        self.assertIn('NOACTIVATE', native.ex_style_flags(handles['circle']))
        self.assertNotIn('TRANSPARENT', native.ex_style_flags(handles['circle']))
        self.assertTrue({'TRANSPARENT', 'NOACTIVATE'} <= native.ex_style_flags(handles['panel']))
        panel_center = widget._panel.geometry().center()
        click(panel_center)
        target_point(panel_center)
        user32.mouse_event(0x0800, 0, 0, ctypes.c_uint(-120).value, 0)
        self.assertLess(expect('wheel')['dy'], 0)
        self.assertEqual(native.foreground_window(), hwnd)
        widget.enter_interaction()
        self.assertEqual(widget.native_handles()['panel'], handles['panel'])
        self.assertNotIn('TRANSPARENT', native.ex_style_flags(handles['panel']))
        self.assertEqual(native.foreground_window(), hwnd)
        widget.exit_interaction()
        bridge.snapshot_changed.emit(composed_frame(
            live=[ActivationView('A', 1, input_closed=True, status='completed')], publication=2))
        self.pump(.15)
        self.assertFalse(widget.is_expanded())
        self.assertEqual(native.foreground_window(), hwnd)
        self.assertTrue(state()['focus'])
