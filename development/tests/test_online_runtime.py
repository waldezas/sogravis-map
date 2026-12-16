"""Online full runtime contracts using only temporary files and mocks."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.backend import server
from app.core import explorer, user_paths


class OnlineRuntimeTests(unittest.TestCase):
    def test_storage_and_strict_opt_in(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "SOGRAVIS_ONLINE_FULL": "1", "SOGRAVIS_STORAGE_MODE": "installed"}):
            self.assertEqual(user_paths.prepare_user_data(Path(tmp)), Path(tmp) / "user_data")
            self.assertTrue(explorer.essentia_required())

    def test_online_receipt_and_command(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "SOGRAVIS_ONLINE_FULL": "1", "SOGRAVIS_SHARE_COPY": "1"}), \
                patch.object(explorer, "USER_DATA", Path(tmp)), \
                patch.object(server, "_current_user_sid", return_value="S-1-test"), \
                patch.object(server, "_wsl_registration_matches", return_value=True), \
                patch.object(server.os.path, "isfile", return_value=True), \
                patch.object(server, "wsl_path", return_value="/mnt/c/data"):
            root = Path(tmp) / "runtime" / "essentia"
            root.mkdir(parents=True)
            name = "SogravisEssentia-" + "a" * 32
            receipt = {"schema": 1, "phase": "ready", "name": name,
                       "token": "b" * 32, "sid": "S-1-test",
                       "base_path": str(root / "distro" / name)}
            (root / "wsl.json").write_text(json.dumps(receipt), encoding="utf-8")
            self.assertEqual(server._installed_wsl_receipt(), receipt)
            self.assertEqual(server.tagger_command()[1:], [
                "--distribution", name, "--user", "sogravis", "--cd", "/sogravis",
                "--exec", "/opt/essentia-venv/bin/python", "-B", "-m",
                "app.analysis.tagger.tag_essentia", "--quiet", "--models",
                "/opt/essentia-models", "--user-data", "/mnt/c/data"])
            receipt["base_path"] = str(root / "other")
            (root / "wsl.json").write_text(json.dumps(receipt), encoding="utf-8")
            self.assertIsNone(server.tagger_command())

    def test_online_ffmpeg_requires_local_binary(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, {"SOGRAVIS_ONLINE_FULL": "1"}, clear=True), \
                patch.object(explorer, "USER_DATA", Path(tmp)), \
                patch.object(explorer.shutil, "which", return_value="not-local") as which:
            self.assertIsNone(explorer.ffmpeg_executable())
            exe = Path(tmp) / "runtime" / "ffmpeg" / "ffmpeg.exe"
            exe.parent.mkdir(parents=True)
            exe.touch()
            self.assertEqual(explorer.ffmpeg_executable(), str(exe))
            which.assert_not_called()


if __name__ == "__main__":
    unittest.main()
