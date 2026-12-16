"""Isolated source-share runtime contracts; no music, WSL or network."""
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app.backend import server
from app.core import explorer, user_paths


class ShareRuntimeTests(unittest.TestCase):
    def test_share_state_ignores_development_legacy_and_existing_runtime(self):
        with tempfile.TemporaryDirectory() as temp, \
             patch.dict(os.environ, {"SOGRAVIS_SHARE_COPY": "1",
                                     "SOGRAVIS_STORAGE_MODE": "installed"}):
            root = Path(temp)
            runtime = root / "user_data" / "runtime"
            runtime.mkdir(parents=True)
            (root / ".env").write_text("legacy")
            defaults = root / "app" / "defaults"
            defaults.mkdir(parents=True)
            (defaults / "config.env.example").write_text("MUSIC_DIR=\n")
            data = user_paths.prepare_user_data(root)
            self.assertEqual(data, root / "user_data")
            self.assertTrue(runtime.is_dir())
            self.assertEqual((root / ".env").read_text(), "legacy")
            self.assertEqual((data / "config" / ".env").read_text(), "MUSIC_DIR=\n")
            self.assertFalse((data / "legacy_backup").exists())
            self.assertEqual(user_paths.prepare_user_data(root), data)

    def test_local_ffmpeg_and_no_ambient_wsl(self):
        with tempfile.TemporaryDirectory() as temp, \
             patch.dict(os.environ, {"SOGRAVIS_SHARE_COPY": "1"}), \
             patch.object(explorer, "USER_DATA", Path(temp)), \
             patch.object(explorer.shutil, "which", side_effect=AssertionError("ambient PATH")):
            self.assertIsNone(explorer.ffmpeg_executable())
            exe = Path(temp) / "runtime" / "ffmpeg" / "ffmpeg.exe"
            exe.parent.mkdir(parents=True)
            exe.touch()
            self.assertEqual(explorer.ffmpeg_executable(), str(exe))
            self.assertIsNone(server.tagger_command())

    def test_model_name_is_canonical_but_scan_root_is_forwarded(self):
        with tempfile.TemporaryDirectory() as temp, \
             patch.dict(os.environ, {"SOGRAVIS_SHARE_COPY": "1",
                                     "CLAP_MODEL": "other-model",
                                     "MUSIC_DIR": temp}), \
             patch.object(explorer, "ENV_PATH", Path(temp) / "missing.env"), \
             patch.multiple(explorer, MUSIC_DIR=explorer.MUSIC_DIR,
                            MODEL_NAME=explorer.MODEL_NAME, CLIP_COUNT=explorer.CLIP_COUNT,
                            THRESH=explorer.THRESH, VOICE_THRESH=explorer.VOICE_THRESH,
                            MIN_RAW=explorer.MIN_RAW):
            explorer.load_settings()
            self.assertEqual(explorer.MODEL_NAME, "laion/larger_clap_music_and_speech")
            self.assertEqual(explorer.MUSIC_DIR, str(Path(temp).resolve()))

    def test_model_loads_only_from_share_safetensors(self):
        with tempfile.TemporaryDirectory() as temp:
            model_path = Path(temp) / "runtime" / "models" / "clap"
            model_path.mkdir(parents=True)
            model = Mock()
            processor = Mock(side_effect=RuntimeError("stop after load"))
            transformers = types.ModuleType("transformers")
            transformers.ClapModel = types.SimpleNamespace(from_pretrained=model)
            transformers.ClapProcessor = types.SimpleNamespace(from_pretrained=processor)
            with patch.dict(os.environ, {"SOGRAVIS_SHARE_COPY": "1"}), \
                 patch.dict(sys.modules, {"torch": Mock(), "librosa": Mock(),
                                          "transformers": transformers}), \
                 patch.object(explorer, "USER_DATA", Path(temp)), \
                 patch.object(explorer, "_inference_device", return_value="cpu"):
                with self.assertRaisesRegex(RuntimeError, "stop after load"):
                    explorer._compute_embeddings([], [], {})
            model.assert_called_once_with(str(model_path), local_files_only=True,
                                          use_safetensors=True)
            processor.assert_called_once_with(str(model_path), local_files_only=True)


if __name__ == "__main__":
    unittest.main()
