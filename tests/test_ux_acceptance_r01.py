"""First acceptance round: deterministic native suggestion and editor mapping."""
import os
import unittest
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication
from voice_stt_client.ui.hotkeys import fallback_hotkeys, probe_hotkey_availability, parse_hotkey
from voice_stt_client.ui.settings_v2.editors import ClientHotkeyEditor
from voice_stt_client.ui.settings_v2.catalog import load_settings_catalog
from tests.test_hotkeys import FakeHotkeyBackend


class NativeSuggestions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_shared_pool_excludes_existing_canonical_combination(self):
        pool = fallback_hotkeys({"ctrl+alt+shift+f5"})
        self.assertEqual(len(pool), 20)
        self.assertNotIn("Ctrl+Alt+Shift+F5", pool)
        self.assertTrue(all("F12" not in candidate and "Win" not in candidate for candidate in pool))

    def test_native_probe_rejects_occupied_and_releases_free(self):
        class Backend(FakeHotkeyBackend):
            def register(self, hwnd, hotkey_id, mods, vk):
                if vk == parse_hotkey("Ctrl+F5").virtual_key:
                    raise OSError(1409, "occupied")
                super().register(hwnd, hotkey_id, mods, vk)
        b = Backend()
        self.assertFalse(probe_hotkey_availability("Ctrl+F5", backend=b))
        self.assertTrue(probe_hotkey_availability("Ctrl+F6", backend=b))
        self.assertEqual(len(b.registered), 1)
        self.assertEqual(b.unregistered, [(0, 0x51FE)])

    def test_editor_checks_native_availability_before_adopting_suggestion(self):
        seen = []
        def available(candidate):
            seen.append(candidate)
            return candidate.endswith("F7")
        editor = ClientHotkeyEditor(availability=available)
        self.addCleanup(editor.deleteLater)
        self.assertIsNotNone(editor.suggest())
        self.assertTrue(editor.value().endswith("F7"))
        self.assertTrue(any(c.endswith("F5") for c in seen))
        self.assertTrue(any(c.endswith("F6") for c in seen))
        self.assertTrue(all("F12" not in c and "Win" not in c for c in seen))

    def test_no_candidate_keeps_previous_value(self):
        editor = ClientHotkeyEditor(availability=lambda _: False)
        self.addCleanup(editor.deleteLater)
        editor.set_value("Ctrl+F4")
        self.assertIsNone(editor.suggest())
        self.assertEqual(editor.value(), "Ctrl+F4")

    def test_known_local_conflict_is_never_suggested(self):
        editor = ClientHotkeyEditor(availability=lambda _: True)
        self.addCleanup(editor.deleteLater)
        editor.set_known_conflicts({"Ctrl+Alt+Shift+F5": "other draft"})
        selected = editor.suggest()
        self.assertNotEqual(parse_hotkey(selected).canonical,
                            parse_hotkey("Ctrl+Alt+Shift+F5").canonical)

    def test_existing_value_does_not_trigger_os_probe_on_refresh(self):
        seen = []
        editor = ClientHotkeyEditor(availability=lambda candidate: seen.append(candidate) or False)
        self.addCleanup(editor.deleteLater)
        editor.set_value("Ctrl+F4")
        self.assertFalse(seen)
        self.assertIsNone(editor.conflict())


class EditorMapping(unittest.TestCase):
    def test_all_numeric_and_hotkey_rows_are_explicit(self):
        c = load_settings_catalog()
        numeric = [e for e in c.tree.walk() if e.datatype in ("int", "float")]
        hotkeys = [e for e in c.tree.walk() if e.datatype == "hotkey"]
        self.assertEqual(len(numeric), 46)
        self.assertEqual(len(hotkeys), 6)
        self.assertEqual(sum(e.widget == "slider_spin" for e in numeric), 21)
        self.assertEqual(sum(e.widget == "server_slider_spin" for e in numeric), 19)
        exact_integer_editors = {e.id: e.datatype for e in c.tree.walk() if e.widget == "exact_int"}
        self.assertEqual(exact_integer_editors, {
            "session.activation.segmentWatchdogWarningMs": "int",
            "session.wakeWord.cooldownMs": "int",
            "session.wakeWord.preRollMs": "int",
            "admin.activation.segmentWatchdogWarningMs": "int",
            "admin.wakeWord.cooldownMs": "int",
            "admin.wakeWord.preRollMs": "int",
        })
        self.assertFalse(c.loaded.diagnostics)
        self.assertTrue(all(e.widget == "client_hotkey" for e in hotkeys))


# The real page is constructed in an isolated Qt child with the existing fake
# server boundary. Check the actual editor and its runtime constraints.
from tests import test_settings_integration_page as page_tests


class RenderedSliders(page_tests.PageCase):
    def row(self, element_id):
        rows = [r for r in self.page.findChildren(object)
                if getattr(getattr(r, "element", None), "id", None) == element_id
                and hasattr(r, "editor")]
        self.assertEqual(len(rows), 1, element_id)
        return rows[0]

    def test_local_and_connected_server_use_real_synchronized_sliders(self):
        from dynamic_settings_widget.widgets import SliderSpinBox
        local_id = "local.v2_overlay.appearance.panel_width"
        self.assertTrue(self.page.navigate_to(local_id))
        local = self.row(local_id).editor
        self.assertIsInstance(local, SliderSpinBox)
        self.assertFalse(local.slider.isHidden())
        self.assertTrue(local.slider.maximum() > local.slider.minimum())
        local.slider.setValue(local.slider.maximum())
        self.assertEqual(local.value(), local.constraints().max)
        self.assertEqual(local.spin_box.value(), local.constraints().max)
        local.spin_box.setValue(local.constraints().min)
        self.assertEqual(local.value(), local.constraints().min)
        self.assertEqual(local.slider.value(), local.slider.minimum())
        key = "session.activation.followupTimeoutMs"
        self.assertTrue(self.page.navigate_to(key))
        server = self.row(key).editor
        self.assertIsInstance(server, SliderSpinBox)
        self.pump(lambda: not server.slider.isHidden())
        self.assertGreater(server.slider.maximum(), server.slider.minimum())
