"""Exercise local model and FFmpeg setup without any network or native tools."""
from pathlib import Path
import runpy
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[2]
SETUP = runpy.run_path(str(ROOT / "windows-installer" / "tools" / "online" / "setup_runtime.py"))


class OnlineSetupTests(unittest.TestCase):
    def test_provision_and_verify_local_assets(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            runtime = root / "user_data" / "runtime"
            models, ffmpeg = runtime / "models" / "clap", runtime / "ffmpeg"
            source = root / "ffmpeg-source.zip"
            with zipfile.ZipFile(source, "w") as archive:
                archive.writestr("ffmpeg/bin/ffmpeg.exe", b"launcher")
                archive.writestr("ffmpeg/bin/avcodec-62.dll", b"library")
                archive.writestr("ffmpeg/LICENSE.txt", b"notice")
            sample = root / "sample"
            sample.write_bytes(b"model fixture")
            lock, requirements = root / "model-lock.json", root / "requirements.lock"
            for path in (lock, requirements):
                path.write_text("fixture", encoding="utf-8")
            data = {"model": "fixture/model", "revision": "a" * 40,
                    "files": {"model.safetensors": SETUP["digest"](sample)},
                    "ffmpeg": {"url": "https://example.invalid/ffmpeg.zip",
                               "sha256": SETUP["digest"](source)}}

            def download(url, target, digest):
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source if url.endswith(".zip") else sample, target)
                self.assertEqual(SETUP["digest"](target), digest)

            smoke_calls = []
            def smoke():
                self.assertFalse((runtime / "ready.json").exists())
                smoke_calls.append(True)

            with patch.dict(SETUP["install"].__globals__, {
                "RUNTIME": runtime, "MODEL": models, "FFMPEG": ffmpeg / "ffmpeg.exe",
                "MARKER": runtime / "ready.json", "LOCK": lock, "REQUIREMENTS": requirements,
                "download": download, "probe": lambda: None, "offline_smoke": smoke,
            }), patch.dict("os.environ"):
                SETUP["install"](data)
                self.assertEqual(smoke_calls, [True])
                SETUP["verify_assets"](data)
                self.assertTrue((ffmpeg / "notices" / "LICENSE.txt").is_file())
                (ffmpeg / "avcodec-62.dll").write_bytes(b"tampered")
                with self.assertRaisesRegex(ValueError, "FFmpeg changed"):
                    SETUP["verify_assets"](data)

    def test_offline_smoke_child_context(self):
        with patch.dict(SETUP["offline_smoke"].__globals__, {"ROOT": Path("C:/fixture root")}), \
                patch("subprocess.run") as run:
            SETUP["offline_smoke"]()
        args, kwargs = run.call_args
        self.assertEqual(args[0][:4], [SETUP["sys"].executable, "-I", "-B", "-c"])
        self.assertIn(repr(str(Path("C:/fixture root"))), args[0][4])
        self.assertIn("run_frozen_helper('--sogravis-offline-smoke')", args[0][4])
        self.assertEqual(kwargs["cwd"], Path("C:/fixture root"))
        self.assertEqual(kwargs["env"]["SOGRAVIS_ONLINE_FULL"], "1")
        self.assertEqual(kwargs["env"]["HF_HUB_OFFLINE"], "1")
        self.assertEqual(kwargs["env"]["TRANSFORMERS_OFFLINE"], "1")
        self.assertEqual(kwargs["env"].get("PATH"), os.environ.get("PATH"))
        self.assertTrue(kwargs["check"])
        self.assertGreater(kwargs["timeout"], 0)
        self.assertNotIn("stdout", kwargs)
        self.assertNotIn("stderr", kwargs)

    def test_check_does_not_run_smoke(self):
        globals_ = SETUP["main"].__globals__
        with patch.dict(globals_, {"load_lock": lambda: {}, "verify_assets": lambda data: None,
                                  "probe": lambda: None}), \
                patch.dict(globals_, {"offline_smoke": unittest.mock.Mock()}) as context, \
                patch.object(SETUP["sys"], "argv", ["setup_runtime.py", "--check"]):
            self.assertEqual(SETUP["main"](), 0)
            context["offline_smoke"].assert_not_called()

    def test_install_failure_does_not_publish_marker(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            runtime = root / "runtime"
            runtime.mkdir()
            marker = runtime / "ready.json"
            marker.write_text("old", encoding="utf-8")
            archive = root / "source.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("ffmpeg/bin/ffmpeg.exe", b"exe")
                zf.writestr("ffmpeg/bin/avcodec-62.dll", b"dll")
                zf.writestr("ffmpeg/LICENSE", b"license")
            data = {"files": {}, "ffmpeg": {"url": "https://example.invalid/ffmpeg.zip",
                                             "sha256": "unused"}}
            def download(url, target, sha):
                shutil.copyfile(archive, target)
            def fail():
                self.assertFalse(marker.exists())
                raise subprocess.CalledProcessError(1, "smoke")
            with patch.dict(SETUP["install"].__globals__, {
                "RUNTIME": runtime, "FFMPEG": runtime / "ffmpeg" / "ffmpeg.exe",
                "MARKER": marker, "download": download, "probe": lambda: None,
                "offline_smoke": fail,
            }), patch.dict("os.environ"):
                with self.assertRaises(subprocess.CalledProcessError):
                    SETUP["install"](data)
            self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
