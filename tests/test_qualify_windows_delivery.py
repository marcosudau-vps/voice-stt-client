from __future__ import annotations

import unittest
import xml.etree.ElementTree as ElementTree
from pathlib import Path

from scripts import qualify_windows_delivery as qualify


class SandboxConfigurationTests(unittest.TestCase):
    def test_configuration_is_valid_xml_without_network_and_with_read_only_input(self):
        run_in = Path(r"C:\Prüfung & Co\sandbox-in")
        run_out = Path(r"C:\Prüfung & Co\sandbox-out")
        root = ElementTree.fromstring(qualify.render_wsb(run_in, run_out))
        for name in ("Networking", "vGPU", "AudioInput", "VideoInput", "ClipboardRedirection", "PrinterRedirection"):
            self.assertEqual(root.findtext(name), "Disable", name)
        folders = [(f.findtext("HostFolder"), f.findtext("SandboxFolder"), f.findtext("ReadOnly"))
                   for f in root.iter("MappedFolder")]
        self.assertEqual(folders, [(str(run_in), r"C:\QualIn", "true"), (str(run_out), r"C:\QualOut", "false")])
        command = root.findtext("LogonCommand/Command")
        self.assertEqual(command, qualify.SANDBOX_COMMAND)
        self.assertIn("2>&1", command)


if __name__ == "__main__":
    unittest.main()
