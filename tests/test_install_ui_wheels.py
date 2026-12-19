"""R04 §5: installer diagnostics are redacted and tell the causes apart.

No network, no pip installs: urlopen/download/subprocess are stubbed, wheel
bytes live in temporary files. Secret URLs must never appear in output.
"""
import hashlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import install_dsw_wheel as dsw
import install_ui_wheels as ui


def run_main(module, argv):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(sys, "argv", ["prog", *argv]):
        with redirect_stdout(out), redirect_stderr(err):
            code = module.main()
    return code, out.getvalue(), err.getvalue()


class PublicWheelUrlTests(unittest.TestCase):
    def payload(self, **override):
        item = {"filename": dsw.WHEEL, "yanked": False,
                "digests": {"sha256": dsw.SHA256}, "url": "https://files.example/x.whl"}
        item.update(override)
        return {"urls": [item]}

    class Response:
        def __init__(self, payload):
            self.payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps(self.payload).encode()

    def test_matching_file_resolves(self):
        with mock.patch.object(dsw, "urlopen", return_value=self.Response(self.payload())):
            self.assertEqual(dsw.public_wheel_url(), "https://files.example/x.whl")

    def test_missing_file_is_lookup_error(self):
        payload = self.payload(filename="other.whl")
        with mock.patch.object(dsw, "urlopen", return_value=self.Response(payload)):
            with self.assertRaises(LookupError):
                dsw.public_wheel_url()

    def test_http_404_is_connection_error(self):
        error = HTTPError("https://x", 404, "Not Found", {}, None)
        with mock.patch.object(dsw, "urlopen", side_effect=error):
            with self.assertRaises(ConnectionError) as caught:
                dsw.public_wheel_url()
            self.assertIn("404", str(caught.exception))

    def test_ui_wheel_missing_file_is_lookup_error(self):
        payload = {"urls": [{"filename": "other.whl", "yanked": False,
                             "digests": {"sha256": "x"}, "url": "https://files.example/y.whl"}]}
        with mock.patch.object(ui, "urlopen", return_value=self.Response(payload)):
            with self.assertRaises(LookupError):
                ui.public_wheel_url("dynamic-settings-widget", "2.1.0",
                                    "dynamic_settings_widget-2.1.0-py3-none-any.whl", "abc")


class DswWheelMainTests(unittest.TestCase):
    def test_wheel_option_installs_matching_bytes(self):
        content = b"fake-wheel-bytes"
        wheel = Path(tempfile.mkdtemp()) / "in.whl"
        wheel.write_bytes(content)
        calls = []
        with mock.patch.object(dsw, "SHA256", hashlib.sha256(content).hexdigest()):
            with mock.patch.object(dsw, "subprocess") as proc:
                proc.run.side_effect = lambda *a, **k: calls.append(a) or mock.Mock(returncode=0)
                code, out, err = run_main(dsw, ["--wheel", str(wheel)])
        self.assertEqual(code, 0)
        self.assertIn("Verified", out)
        self.assertTrue(calls)

    def test_wheel_option_rejects_mismatch(self):
        wheel = Path(tempfile.mkdtemp()) / "in.whl"
        wheel.write_bytes(b"wrong-bytes")
        code, out, err = run_main(dsw, ["--wheel", str(wheel)])
        self.assertEqual(code, 1)
        self.assertIn("does not match", err)

    def test_public_check_reports_unpublished_without_secret(self):
        with mock.patch.dict("os.environ", {}, clear=False):
            with mock.patch.object(dsw, "urlopen", side_effect=URLError("down")):
                code, out, err = run_main(dsw, ["--public-check"])
        self.assertEqual(code, 1)
        self.assertNotIn("VOICE_STT", out + err)


class UiWheelsMainTests(unittest.TestCase):
    def test_public_widget_pins(self):
        self.assertEqual([(item[2], item[3]) for item in ui.WHEELS],
                         [("dynamic-settings-widget", "2.1.0"), ("dynamic-icon-engine", "1.0.0")])
        requirements = (Path(__file__).resolve().parents[1] / "requirements.txt").read_text()
        self.assertNotIn("floating-overlay-widget==", requirements)
        self.assertIn("dynamic-settings-widget==2.1.0", requirements)
        self.assertIn("dynamic-icon-engine==1.0.0", requirements)
        self.assertEqual(dsw.SHA256, "189eeb75ffacae20b4060db9bf7e8c774120c2715a222eb3e46df35ce20ccc4e")
        self.assertEqual(ui.WHEELS[0][:2], (dsw.WHEEL, dsw.SHA256))

    def test_wheelhouse_installs_matching_set(self):
        house = Path(tempfile.mkdtemp())
        staged = []
        with mock.patch.object(ui, "WHEELS", [
                ("a-1-py3-none-any.whl", hashlib.sha256(b"AAA").hexdigest(), "a", "1", "EX_A"),
                ("b-1-py3-none-any.whl", hashlib.sha256(b"BBB").hexdigest(), "b", "1", "EX_B")]):
            (house / "a-1-py3-none-any.whl").write_bytes(b"AAA")
            (house / "b-1-py3-none-any.whl").write_bytes(b"BBB")
            with mock.patch.object(ui, "subprocess") as proc:
                proc.run.side_effect = lambda *a, **k: staged.append(a) or mock.Mock(returncode=0)
                code, out, err = run_main(ui, ["--wheelhouse", str(house)])
        self.assertEqual(code, 0)
        self.assertEqual(out.count("Verified"), 2)
        self.assertTrue(staged)

    def test_wheelhouse_mismatch_reports_hash(self):
        house = Path(tempfile.mkdtemp())
        with mock.patch.object(ui, "WHEELS", [
                ("a-1-py3-none-any.whl", hashlib.sha256(b"AAA").hexdigest(), "a", "1", "EX_A")]):
            (house / "a-1-py3-none-any.whl").write_bytes(b"WRONG")
            code, out, err = run_main(ui, ["--wheelhouse", str(house)])
        self.assertEqual(code, 1)
        self.assertIn("SHA-256", err)

    def test_secret_handling_empty_counts_as_unset_and_never_echoed(self):
        with mock.patch.dict("os.environ", {"EX_A": ""}):
            with mock.patch.object(ui, "WHEELS", [
                    ("a-1-py3-none-any.whl", hashlib.sha256(b"AAA").hexdigest(), "a", "1", "EX_A")]):
                with mock.patch.object(ui, "public_wheel_url",
                                        side_effect=LookupError("not published")) as pub:
                    with mock.patch.object(ui, "download", side_effect=AssertionError("must not run")):
                        code, out, err = run_main(ui, [])
        self.assertEqual(code, 1)
        pub.assert_called_once()
        self.assertIn("public PyPI", err)
        self.assertNotIn("configured wheel URL", err)
        secret = "https://user:pass@private.example/wheelhouse/a.whl"
        with mock.patch.dict("os.environ", {"EX_A": secret}):
            with mock.patch.object(ui, "WHEELS", [
                    ("a-1-py3-none-any.whl", hashlib.sha256(b"AAA").hexdigest(), "a", "1", "EX_A")]):
                with mock.patch.object(ui, "download", side_effect=URLError("down")):
                    code, out, err = run_main(ui, [])
        self.assertEqual(code, 1)
        self.assertNotIn(secret, out + err)
        self.assertNotIn("private.example", out + err)


if __name__ == "__main__":
    unittest.main()
