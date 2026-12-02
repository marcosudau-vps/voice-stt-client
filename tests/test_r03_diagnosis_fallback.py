"""AP-FINAL-CONNECTION-R03 WP1 (diagnosis classes, texts) and WP8 (fallback candidates)."""
from __future__ import annotations

import errno
import socket
import ssl
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from urllib.error import URLError

import yaml

from voice_stt_client.core.v2_connection_diagnosis import (
    ConnectionCheck, ConnectionIssue, classify_network_error, http_failure, network_failure,
)


class NetworkClassTests(unittest.TestCase):
    def test_distinct_classes(self):
        cases = {
            "dns_resolution_failed": socket.gaierror(11001, "getaddrinfo failed"),
            "connection_refused": ConnectionRefusedError(errno.ECONNREFUSED, "refused"),
            "connection_reset": ConnectionResetError(errno.ECONNRESET, "reset"),
            "connection_timeout": TimeoutError("timed out"),
            "tls_verification_failed": ssl.SSLCertVerificationError(1, "certificate verify failed"),
            "tls_handshake_failed": ssl.SSLError(1, "wrong version number"),
            "network_unreachable": OSError(10051, "unreachable network"),
            "host_unreachable": OSError(10065, "unreachable host"),
        }
        for expected, error in cases.items():
            with self.subTest(expected):
                self.assertEqual(classify_network_error(error), expected)

    def test_wrapped_errors_are_unwrapped(self):
        self.assertEqual(classify_network_error(URLError(socket.gaierror(11001, "x"))), "dns_resolution_failed")
        try:
            try:
                raise ConnectionRefusedError(errno.ECONNREFUSED, "refused")
            except OSError as inner:
                raise RuntimeError("wrapper") from inner
        except RuntimeError as outer:
            self.assertEqual(classify_network_error(outer), "connection_refused")

    def test_unknown_error_stays_network_lost(self):
        self.assertEqual(classify_network_error(OSError("something else")), "network_lost")

    def test_tls_verification_is_an_error_not_a_retry_hint(self):
        issue = network_failure(ConnectionCheck.UPGRADE, ssl.SSLCertVerificationError(1, "x")).issue
        self.assertEqual(issue.severity.value, "error")
        issue = network_failure(ConnectionCheck.UPGRADE, ConnectionRefusedError()).issue
        self.assertEqual(issue.severity.value, "temporary")


class PresentationTests(unittest.TestCase):
    def setUp(self):
        from voice_stt_client.ui.connection_presentation import issue_details, issue_explanation, issue_title
        self.title, self.explain, self.details = issue_title, issue_explanation, issue_details

    def test_502_is_a_gateway_problem_never_v1(self):
        issue = http_failure(ConnectionCheck.UPGRADE, 502, route="/ws/v2").issue
        texts = " ".join((self.title(issue), self.explain(issue), self.details(issue)))
        self.assertIn("502", self.title(issue))
        self.assertNotIn("V1", texts)
        self.assertNotIn("Protokollversion", self.title(issue))

    def test_each_http_status_has_its_own_title(self):
        titles = {status: self.title(http_failure(ConnectionCheck.METADATA, status).issue)
                  for status in (401, 403, 404, 405, 429, 500, 502, 503, 504)}
        self.assertEqual(len(set(titles.values())), len(titles), titles)
        for status, title in titles.items():
            self.assertIn(str(status), title)

    def test_network_titles_are_distinct(self):
        codes = ("dns_resolution_failed", "connection_refused", "network_unreachable", "host_unreachable",
                 "connection_reset", "connection_timeout", "tls_verification_failed", "tls_handshake_failed")
        titles = {code: self.title(ConnectionIssue(ConnectionCheck.UPGRADE, code)) for code in codes}
        self.assertEqual(len(set(titles.values())), len(codes), titles)

    def test_details_never_contain_secrets(self):
        issue = ConnectionIssue(ConnectionCheck.METADATA, "http_access_denied", http_status=401, route="/api/x")
        self.assertNotIn("Bearer", self.details(issue))


class FallbackCandidateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "config.yaml"

    def tearDown(self):
        self._tmp.cleanup()

    def load(self, persistent, **kwargs):
        from voice_stt_client.core.config import AppConfig
        self.path.write_text(yaml.safe_dump(persistent), encoding="utf-8")
        return AppConfig.load(self.path, environ={}, **kwargs)

    def test_off_by_default(self):
        config = self.load({})
        self.assertIs(config.server.connection_fallback, False)

    def test_order_source_and_dedup(self):
        from voice_stt_client.core.config import DEFAULT_SERVER_URL
        from voice_stt_client.core.connection_fallback import fallback_candidates
        config = self.load({"server": {"url": "wss://stored.example.test/ws/v2", "connection_fallback": True}},
                           cli_overrides={"server": {"url": "wss://cli.example.test"}})
        candidates = fallback_candidates(config)
        self.assertEqual([c.url for c in candidates],
                         ["wss://cli.example.test/ws/v2", "wss://stored.example.test/ws/v2", DEFAULT_SERVER_URL])
        self.assertEqual([c.source for c in candidates], ["cli", "persistent", "packaged"])
        self.assertEqual([c.level for c in candidates], [0, 1, 2])

    def test_no_downgrade_from_wss(self):
        from voice_stt_client.core.connection_fallback import fallback_candidates
        config = self.load({"server": {"url": "ws://127.0.0.1:8765/ws/v2"}},
                           cli_overrides={"server": {"url": "wss://secure.example.test/ws/v2"}})
        self.assertTrue(all(c.url.startswith("wss://") for c in fallback_candidates(config)))

    def test_presentation_text(self):
        from voice_stt_client.core.connection_fallback import presentation_text
        status = {"state": "active", "active": {"url": "wss://x/ws/v2", "source": "persistent",
                                                "label": "gespeicherte Benutzereinstellung"}}
        self.assertEqual(presentation_text(status, True),
                         "Verbunden – Ersatzverbindung über gespeicherte Benutzereinstellung")
        self.assertIsNone(presentation_text({"state": "preferred"}, True))

    def test_toggle_is_persisted_as_a_local_preference(self):
        config = self.load({"logging": {"level": "INFO"}})
        candidate = deepcopy(config)
        candidate.server.connection_fallback = True
        candidate.save_user()
        stored = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        self.assertIs(stored["server"]["connection_fallback"], True)
        self.assertNotIn("url", stored["server"])


if __name__ == "__main__":
    unittest.main()
