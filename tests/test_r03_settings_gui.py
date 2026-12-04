"""AP-FINAL-CONNECTION-R03 WP5/WP8/WP9: the productive settings page, real Qt widgets.

Every case runs in its own offscreen child process (``ChildQtCase``) against
the real settings services; only the host port is the recorded double
(``FakeHost``). The sound folder is the isolated test profile's
``sounds/`` (``VOICESTT_CLIENT_HOME`` of the test run), never a user folder.
"""
from __future__ import annotations

import struct
import unittest
from pathlib import Path

from tests.test_settings_integration_page import AREAS, PageCase


def write_wav(path: Path) -> Path:
    data = b"\x00\x00" * 64
    body = (b"WAVE" + b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, 16000, 32000, 2, 16)
            + b"data" + struct.pack("<I", len(data)) + data)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)
    return path


class OfflineStructure(PageCase):
    with_core = False

    def test_client_and_server_areas_render_and_every_page_is_reachable(self):
        from PySide6.QtWidgets import QTabBar
        root = self.session.tree.root
        self.assertEqual([(a.id, a.label) for a in root.children], [("area.client", "Client"),
                                                                     ("area.server", "Server")])
        for area in root.children:
            self.assertEqual(tuple(c.id for c in area.children), AREAS[area.id])
            for page in area.children:
                self.assertTrue(self.page.navigate_to(page.id), page.id)
                self.settle(0.02)
        rendered = {bar.tabText(i).replace("&&", "&") for bar in self.page.findChildren(QTabBar) for i in range(bar.count())}
        self.assertTrue({"Client", "Server", "Verbindung", "Lokale Trigger & Hotkeys", "Sitzung",
                         "Administration"} <= rendered, rendered)

    def test_every_bound_setting_is_still_reachable(self):
        for entry_id in self.page.catalog.bindings["entries"]:
            if entry_id in self.session.tree.by_id:
                self.assertTrue(self.page.navigate_to(entry_id), entry_id)

    def test_server_bound_settings_live_under_server_and_local_under_client(self):
        by_id = self.session.tree.by_id

        def area_of(element_id):
            node = by_id[element_id]
            while node.parent is not None and node.parent.id != "root":
                node = node.parent
            return node.id

        for element_id in ("profile.manual", "profile.wake_word", "session.activation.followupTimeoutMs",
                           "session.wakeWord.selection", "admin.activation.followupTimeoutMs",
                           "info.profile_status"):
            self.assertEqual(area_of(element_id), "area.server", element_id)
        for element_id in ("connection.target", "local.server.connection_fallback", "info.config_source",
                           "control.primary_key", "local.audio.device", "feedback.cue.start",
                           "action.open_sounds_folder", "local.logging.level"):
            self.assertEqual(area_of(element_id), "area.client", element_id)

    def test_offline_local_settings_stay_usable_and_server_settings_are_unavailable(self):
        self.assertIs(self.state("local.server.connection_fallback").status, self.Status.CLEAN)
        self.assertIs(self.state("local.v2_overlay.appearance.panel_opacity").status, self.Status.CLEAN)
        self.assertIs(self.state("admin.activation.followupTimeoutMs").status, self.Status.UNAVAILABLE)

    def test_configuration_source_is_shown(self):
        text = str(self.state("info.config_source").display)
        self.assertIn("Adresse aus:", text)
        self.assertIn("Connection Fallback: aus", text)

    def test_fallback_toggle_is_a_local_persistent_change(self):
        self.session.edit("local.server.connection_fallback", True)
        report = self.submit()
        self.assertTrue(report.ok, report.summary())
        self.assertIs(self.host.config.server.connection_fallback, True)
        self.assertEqual(self.host.config.server.url, self.host.current_config().server.url)

    def test_open_sounds_folder_button_opens_the_profile_sounds_folder(self):
        from unittest import mock
        from voice_stt_client.core.feedback_sound_editing import user_sound_root
        opened = []
        with mock.patch("PySide6.QtGui.QDesktopServices.openUrl",
                        side_effect=lambda url: opened.append(url.toLocalFile()) or True):
            result = self.click_action("action.open_sounds_folder")
        self.assertTrue(result.ok, result.message)
        self.assertEqual([Path(p) for p in opened], [user_sound_root()])

    def test_user_sound_appears_in_the_cue_selection(self):
        from dynamic_settings_widget.standalone.sound_selection_widget import SoundSelectionWidget
        from voice_stt_client.core.feedback_sound_editing import user_sound_root
        added = write_wav(user_sound_root() / "r03-gui" / "Eigener Ton.wav")
        try:
            self.assertTrue(self.page.navigate_to("feedback.cue.start"))
            widgets = [w for w in self.page.findChildren(SoundSelectionWidget)]
            self.assertTrue(widgets)
            widget = widgets[0]
            widget.refresh_sounds()
            self.pump(lambda: widget._scan_job is None, message="sound scan did not finish")
            references = [sound.reference for _, sound in widget._catalog.rows]
            self.assertIn("external:" + added.resolve().as_posix(), references)
            self.assertTrue(any(r.startswith("bundled:") for r in references))
        finally:
            added.unlink()
            added.parent.rmdir()

    def test_unavailable_stored_sound_is_shown_not_dropped(self):
        from dynamic_settings_widget.standalone.sound_selection_widget import SoundSelectionWidget
        missing = "C:/r03-does-not-exist/missing.wav"
        self.host.config.feedback.start_sound = missing
        self.page.activate()
        self.settle(0.2)
        self.assertTrue(self.page.navigate_to("feedback.cue.start"))
        self.settle(0.1)
        expected = "external:" + missing
        self.assertEqual(self.state("feedback.cue.start").display, expected)
        widgets = [w for w in self.page.findChildren(SoundSelectionWidget) if w.value() == expected]
        self.assertEqual(len(widgets), 1)
        widget = widgets[0]
        self.pump(lambda: widget._scan_job is None, message="sound scan did not finish")
        self.settle(0.1)
        self.assertIn("nicht verfügbar", widget.combo_box.currentText())


    def test_refused_address_names_the_concrete_reason(self):
        from voice_stt_client.core.v2_server_switch import ServerProbeResult
        self.host.probe_result = ServerProbeResult(False, "invalid_candidate", error="tls_required")
        results = []
        self.assertTrue(self.session.run_element_action(
            "connection.target", "test",
            {"address": "ws://remote.example.test", "endpoint": "/ws/v2", "url": "ws://remote.example.test/ws/v2"},
            results.append))
        self.pump(lambda: results)
        self.assertFalse(results[0].ok)
        self.assertIn("wss:// (TLS) erforderlich", results[0].message)


class ConnectedProfile(PageCase):
    def test_active_server_profile_is_identified(self):
        self.pump(lambda: "Server:" in str(self.state("info.profile_status").display),
                  message="profile status not shown")
        text = str(self.state("info.profile_status").display)
        self.assertIn("Quelle:", text)


if __name__ == "__main__":
    unittest.main()
