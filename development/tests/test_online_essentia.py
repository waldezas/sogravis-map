"""Test online WSL provisioning and removal without making real WSL calls."""
import gzip
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless(os.name == "nt", "Windows WSL bootstrap")
class EssentiaSetupTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.runtime = base / "runtime"
        self.receipt = self.runtime / "wsl.json"
        self.wsl = base / "wsl.exe"
        self.wsl.touch()
        self.bootstrap = runpy.run_path(str(ROOT / "windows-installer/tools/online/setup_essentia.py"))
        self.main = self.bootstrap["main"]
        self.name = "SogravisEssentia-" + "a" * 32
        self.token = "b" * 32
        self.data = dict(schema=1, phase="pending", name=self.name, token=self.token, sid="fixture",
                         base_path=str(self.runtime / "distro" / self.name))
        self.registry = Mock(return_value=[(self.data["base_path"], 2)])
        self.command = Mock(return_value=self.token.encode())
        self.process = Mock()
        self.stage = Mock(return_value=self.runtime / "staging")
        self.download = Mock()
        self.enterContext(patch.dict(self.main.__globals__, {
            "RUNTIME": self.runtime, "RECEIPT": self.receipt, "WSL": str(self.wsl),
            "sid": lambda: "fixture", "registrations": self.registry, "wsl": self.command,
            "run": self.process, "stage_assets": self.stage, "download": self.download,
        }))
        self.runtime.mkdir()
        self.write_receipt()

    def write_receipt(self):
        self.receipt.write_text(json.dumps(self.data), encoding="utf-8")

    def test_ready_reuses_without_downloads_or_default_distro(self):
        self.data["phase"] = "ready"
        self.write_receipt()
        self.main()
        self.download.assert_not_called()
        self.stage.assert_not_called()
        self.assertTrue(all(call.args[0] == self.name for call in self.command.call_args_list))

    def test_pending_provisions_and_marks_ready(self):
        self.command.side_effect = [self.token.encode(), b"/mnt/c/fixture/staging\n",
                                    b"/mnt/c/fixture/setup_essentia.sh\n", None]
        self.main()
        self.assertEqual(json.loads(self.receipt.read_bytes())["phase"], "ready")
        self.assertEqual(self.command.call_args.args,
                         (self.name, "/bin/sh", "/mnt/c/fixture/setup_essentia.sh",
                          "/mnt/c/fixture/staging"))

    def test_failed_import_with_empty_folder_can_retry(self):
        self.registry.return_value = []
        (self.runtime / "ubuntu-base.tar.gz").write_bytes(gzip.compress(b"fixture tar"))
        self.process.side_effect = subprocess.CalledProcessError(1, "fixture")
        with self.assertRaises(subprocess.CalledProcessError):
            self.main()
        self.assertEqual(json.loads(self.receipt.read_bytes())["phase"], "pending")
        self.assertFalse(Path(self.data["base_path"]).exists())
        self.command.assert_not_called()

    def test_cleanup_never_adopts_a_replacement_registration(self):
        self.registry.return_value = [(str(self.runtime / "another-distro"), 2)]
        with self.assertRaisesRegex(RuntimeError, "unexpected path"):
            self.main(remove=True)
        self.process.assert_not_called()
        self.command.assert_not_called()
        self.assertTrue(self.receipt.exists())

    def test_copied_install_receipt_cannot_unregister_original(self):
        self.data["base_path"] = str(self.runtime.parent / "original" / "distro" / self.name)
        self.write_receipt()
        with self.assertRaisesRegex(RuntimeError, "Invalid or foreign WSL receipt"):
            self.main(remove=True)
        self.registry.assert_not_called()
        self.command.assert_not_called()
        self.process.assert_not_called()

    def test_cleanup_requires_marker_and_preserves_other_app_files(self):
        state = self.runtime / "keep"
        state.write_bytes(b"private")
        self.command.return_value = b"unknown"
        with self.assertRaisesRegex(RuntimeError, "marker mismatch"):
            self.main(remove=True)
        self.process.assert_not_called()
        self.command.return_value = self.token.encode()
        self.main(remove=True)
        self.process.assert_called_once_with([str(self.wsl), "--unregister", self.name])
        self.assertFalse(self.receipt.exists())
        self.assertEqual(state.read_bytes(), b"private")


if __name__ == "__main__":
    unittest.main()
