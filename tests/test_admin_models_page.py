"""AP-FINAL-DELIVERY: "Engines & Modelle" in the productive settings page.

Real page, DSW session, lease, bridge and core services; the model routes
answer from ``tests.model_admin_support.ModelFakeHTTP`` (simulated server).
Every case runs in its own offscreen child process (``ChildQtCase``).
Set ``VOICE_STT_ADMIN_SCREENSHOTS`` to a folder to store page screenshots.
"""
from __future__ import annotations

import os
from pathlib import Path
import unittest

from tests.model_admin_support import SECRET, ModelFakeHTTP
from tests.test_settings_integration_page import PageCase
from tests.test_settings_integration_support import IN_CHILD, CoreLoop, FakeHost, accept_decision

TINY, PRO = "faster_whisper/tiny", "kroko_onnx/kroko-de-pro-128-l"
FINAL_ID, SHARED_ID, RT_ID = "admin.models.final", "admin.models.realtime_shared", "admin.models.realtime"
IDLE_ID = "admin.models.lifecycle.idleTimeoutSeconds"


class ModelsPage(PageCase):
    with_core = True

    def setUp(self):
        if not IN_CHILD:
            return
        from dynamic_settings_widget import Status, WriteStatus
        from voice_stt_client.core.config import AppConfig, DEFAULT_CONFIG_PATH
        from voice_stt_client.ui.settings_v2 import create_settings_page
        self.Status, self.WriteStatus = Status, WriteStatus
        self.core = CoreLoop(http=ModelFakeHTTP())
        self.host = FakeHost(AppConfig._load_single(DEFAULT_CONFIG_PATH), core=self.core)
        self.decisions = accept_decision()
        self.confirmations, self.answer = [], True
        self.page = create_settings_page(self.host, decision_provider=self.decisions,
                                         confirm=lambda text: self.confirmations.append(text) or self.answer)
        self.page.resize(1200, 860)
        self.page.show()
        self.page.activate()
        self.session = self.page.session
        self.pump(lambda: self.page.lease.view is not None and self.page.coordinator.idle)
        self.settle(0.15)

    def unlock(self):
        self.verify_admin(SECRET)
        self.assertTrue(self.page.admin_granted())
        self.pump(lambda: "Katalog" in str(self.page.admin.current("models.status").effective)
                  and self.page.coordinator.idle,
                  message="models not read after verify")

    def screenshot(self, name):
        folder = os.environ.get("VOICE_STT_ADMIN_SCREENSHOTS")
        if not folder:
            return
        self.assertTrue(self.page.navigate_to("admin.models"))
        self.settle(0.3)
        Path(folder).mkdir(parents=True, exist_ok=True)
        self.assertTrue(self.page.grab().save(str(Path(folder) / f"{name}.png")))

    def model_writes(self):
        return [call for call in self.core.http.model_calls if call[0] != "GET"]

    def test_locked_facet_is_read_only_and_never_reads(self):
        from dynamic_settings_widget import UNSET
        for element in (FINAL_ID, SHARED_ID, RT_ID, IDLE_ID):
            self.assertFalse(self.session.access(element).editable, element)
            self.assertEqual(self.state(element).status, self.Status.UNAVAILABLE, element)
        # Locked: no server value is claimed, neither requested nor effective.
        for key in ("models.final", "models.realtime", "models.lifecycle.idleTimeoutSeconds"):
            report = self.page.admin.current(key)
            self.assertIs(report.requested, UNSET, key)
            self.assertIs(report.effective, UNSET, key)
        self.assertEqual(self.core.http.model_calls, [])
        self.assertIn("Gesperrt", str(self.page.admin.current("models.status").effective))
        self.screenshot("admin-models-locked")
        # Actions are refused without the shared admin permission.
        self.page.admin.invoke("models_unload", {})
        self.pump(lambda: self.page.coordinator.idle)
        self.assertEqual(self.model_writes(), [])

    def test_unlock_reads_catalog_and_shows_unavailable_pro_model(self):
        self.unlock()
        self.assertTrue(self.session.access(FINAL_ID).editable)
        options = {option.value: option for option in self.options(FINAL_ID)}
        self.assertTrue(options[TINY].available)
        self.assertFalse(options[PRO].available)
        self.assertIn("Lizenz", options[PRO].unavailable_reason)
        status = str(self.page.admin.current("models.status").effective)
        self.assertIn("Kroko-Lizenz: ABSENT", status)
        self.assertEqual({call[0] for call in self.core.http.model_calls}, {"GET"})
        self.screenshot("admin-models-unlocked")
        self.session.lock(self._scope())
        self.pump(lambda: self.page.coordinator.idle)
        self.assertFalse(self.session.access(FINAL_ID).editable)

    def test_pending_pro_is_an_option_with_license_check_label(self):
        item = next(row for row in self.core.http.catalog_models if row["id"] == PRO.split("/")[1])
        item["switchRequiresLicenseCheck"] = True
        self.unlock()
        options = {option.value: option for option in self.options(FINAL_ID)}
        self.assertTrue(options[PRO].available)
        self.assertIn("Lizenzprüfung beim Wechsel", options[PRO].label)
        self.assertEqual(self.model_writes(), [])

    def test_switch_needs_serverwide_confirmation_and_readback(self):
        self.unlock()
        self.session.edit(FINAL_ID, TINY)
        report = self.submit()
        self.assertEqual(self.result(report, FINAL_ID).status, self.WriteStatus.APPLIED,
                         self.result(report, FINAL_ID).message)
        self.assertEqual(len(self.model_writes()), 1)
        self.assertIn("serverweit", self.confirmations[-1])
        self.assertEqual(self.page.admin.current("models.final").requested, TINY)
        self.assertNotIn(SECRET, repr(self.core.http.model_calls) + repr(self.session.values()))

    def test_apply_footer_explains_a_saved_unloaded_model_without_claiming_it_is_loaded(self):
        from dynamic_settings_widget import UNSET
        self.core.http.life.update(loaded=False, state="unloaded")
        self.unlock()
        self.session.edit(FINAL_ID, TINY)
        report = self.submit()
        self.assertIs(self.result(report, FINAL_ID).status, self.WriteStatus.PENDING)
        self.assertEqual(self.state(FINAL_ID).requested, TINY)
        self.assertIs(self.state(FINAL_ID).effective, UNSET)
        self.assertEqual(len(self.model_writes()), 1)
        footer = self.page.panel.status.text()
        self.assertIn("Modellwahl gespeichert. Der Server lädt das neue Modell bei Bedarf.", footer)
        self.assertNotIn("angenommen, noch nicht wirksam", footer)

    def test_declined_confirmation_changes_nothing(self):
        self.unlock()
        self.answer = False
        self.session.edit(FINAL_ID, TINY)
        report = self.submit()
        self.assertEqual(self.result(report, FINAL_ID).status, self.WriteStatus.REJECTED)
        self.assertEqual(self.model_writes(), [])

    def test_selection_and_lifecycle_are_separate_operations(self):
        self.unlock()
        self.session.edit(FINAL_ID, TINY)
        self.session.edit(IDLE_ID, 60.0)
        report = self.submit()
        self.assertEqual(self.result(report, FINAL_ID).status, self.WriteStatus.REJECTED)
        self.assertEqual(self.model_writes(), [])
        self.session.discard(FINAL_ID)
        report = self.submit()
        self.assertEqual(self.result(report, IDLE_ID).status, self.WriteStatus.APPLIED,
                         self.result(report, IDLE_ID).message)
        self.assertEqual(self.model_writes()[0][1:3], ("/api/models/lifecycle", {"idleTimeoutSeconds": 60.0}))

    def test_unload_busy_409_then_confirmed_unload_and_load(self):
        self.unlock()
        self.core.http.busy = True
        result = self.click_action("action.models_unload")
        self.assertFalse(result.ok)
        self.assertIn("409", result.message)
        self.assertTrue(self.core.http.life["loaded"])
        self.core.http.busy = False
        result = self.click_action("action.models_unload")
        self.assertTrue(result.ok, result.message)
        self.assertFalse(self.core.http.life["loaded"])
        self.assertIn("kein Fehler", str(self.page.admin.current("models.lifecycle_status").effective))
        result = self.click_action("action.models_load")
        self.assertTrue(result.ok, result.message)
        self.assertTrue(any("entladen" in text for text in self.confirmations))

    def test_unknown_outcome_requires_explicit_read(self):
        self.unlock()
        self.core.http.unknown_for.add(("PUT", "/api/models/active"))
        self.session.edit(FINAL_ID, TINY)
        report = self.submit()
        self.assertEqual(self.result(report, FINAL_ID).status, self.WriteStatus.UNKNOWN)
        self.assertNotIn("Modellwahl gespeichert", self.page.panel.status.text())
        self.assertIn("neu lesen", str(self.page.admin.current("models.status").effective))
        result = self.click_action("action.models_load")
        self.assertFalse(result.ok)
        self.assertEqual(len(self.model_writes()), 1)
        result = self.click_action("action.models_read")
        self.assertTrue(result.ok, result.message)
        self.assertEqual(self.page.admin.current("models.final").requested, TINY)


if __name__ == "__main__":
    unittest.main()
