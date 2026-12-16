"""Verify the online ZIP using an isolated checkout fixture."""
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[2]
PACKAGING = ROOT / "windows-installer" / "tools"
online = SimpleNamespace(**runpy.run_path(str(PACKAGING / "build_online.py")))


class OnlineExportTests(unittest.TestCase):
    def test_export_contains_only_production_inputs_and_locks(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture = Path(folder)
            sources = (*online.SOURCES, *online.ASSETS, *online.ESSENTIA_SOURCES)
            for relative in sources:
                target = fixture / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / relative, target)
            shutil.copyfile(ROOT / "README.md", fixture / "README.md")
            for relative in ("user_data/config/.env", "music/private.wav", "app/core/private.py",
                             "app/analysis/tagger/private.py", "runtime/venv/pyvenv.cfg", ".env"):
                target = fixture / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("PRIVATE_FILE_SENTINEL", encoding="utf-8")
            result = online.export_online(fixture, PACKAGING, fixture / "out")
            with zipfile.ZipFile(result) as archive:
                names = {name.removeprefix("Sogravis Map/") for name in archive.namelist()}
                setup = "app/setup/"
                self.assertEqual(names, set(sources) | {"Start-Sogravis.bat", "README.md"} | {
                    setup + name for name in (
                        "requirements.lock", "model-lock.json", "essentia-lock.json", "start.ps1",
                        "setup_runtime.py", "setup_essentia.py", "setup_essentia.sh",
                        "smoke_essentia.py", "uninstall-launcher.txt", "uninstall.ps1", "uninstall_runtime.py",
                        "uninstall_plan.py", "installed-files.json",
                    )
                })
                self.assertTrue(all(b"PRIVATE_FILE_SENTINEL" not in archive.read(name)
                                    for name in archive.namelist()))
                self.assertEqual({name for name in names if "/" not in name},
                                 {"Start-Sogravis.bat", "README.md"})
                read_setup = lambda name: archive.read(f"Sogravis Map/{setup}{name}")
                owned = json.loads(read_setup("installed-files.json"))
                self.assertEqual(owned["schema"], 1)
                self.assertEqual(owned["files"], {
                    **{name: hashlib.sha256(archive.read(f"Sogravis Map/{name}")).hexdigest()
                       for name in names - {setup + "installed-files.json"}},
                    "Uninstall-Sogravis.bat": hashlib.sha256(read_setup("uninstall-launcher.txt")).hexdigest(),
                })
                lock = read_setup("requirements.lock")
                self.assertEqual(lock, (PACKAGING / "windows-requirements.lock").read_bytes())
                self.assertIn(b"torch-2.10.0%2Bcpu", lock)
                self.assertNotIn(b"pyinstaller", lock)
                self.assertNotIn(b"cu126", lock)
                self.assertEqual(read_setup("essentia-lock.json"),
                                 (PACKAGING / "online/essentia-lock.json").read_bytes())
                self.assertIn(b"SOGRAVIS_ONLINE_FULL", read_setup("start.ps1"))
                self.assertIn(b"Closing it stops the local server", read_setup("start.ps1"))
                readme = archive.read("Sogravis Map/README.md")
                self.assertEqual(readme, (ROOT / "README.md").read_bytes())
                self.assertEqual(owned["files"]["README.md"], hashlib.sha256(readme).hexdigest())
                support_path = "app/frontend/templates/icons/support.svg"
                self.assertIn(b'fill="#ffdc65"', archive.read(f"Sogravis Map/{support_path}"))
                support_page = "app/frontend/templates/support.html"
                self.assertIn(b"Support Sogravis Map", archive.read(f"Sogravis Map/{support_page}"))
                support_html = archive.read(f"Sogravis Map/{support_page}")
                self.assertIn(b"https://checkout.revolut.com/pay/8269c075-b95f-43bb-9e0a-e3cd32c59de4", support_html)
                self.assertIn(b"heart-float", support_html)
                self.assertIn(b"golden-pulse", support_html)
                self.assertIn(b"prefers-reduced-motion:reduce", support_html)
                self.assertIn(b'src="__SUPPORT_PAGE__"',
                              archive.read("Sogravis Map/app/frontend/templates/explorer.html"))
                self.assertIn(b"app\\setup\\start.ps1", archive.read("Sogravis Map/Start-Sogravis.bat"))
                model = json.loads(read_setup("model-lock.json"))
                self.assertEqual(model["revision"], online.REVISION)
                self.assertEqual(model["files"], online.MODEL_FILES)
                self.assertEqual(model["ffmpeg"], online.FFMPEG_RELEASE)
                extracted = fixture / "extracted"
                archive.extractall(extracted)
                root = extracted / "Sogravis Map"
                windows_setup = runpy.run_path(str(root / setup / "setup_runtime.py"))
                self.assertEqual(windows_setup["ROOT"], root)
                self.assertEqual(windows_setup["LOCK"], root / setup / "model-lock.json")
                if os.name == "nt":
                    essentia = runpy.run_path(str(root / setup / "setup_essentia.py"))
                    self.assertEqual(essentia["ROOT"], root)
            self.assertEqual(list((fixture / "out").iterdir()), [result])
            self.assertLess(result.stat().st_size, 2_000_000)

    def test_audit_rejects_private_source(self):
        with self.assertRaises(ValueError):
            online.audit_source("example.py", b"-----BEGIN PRIVATE KEY-----")

    def test_redirect_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            target = root / "target"
            target.mkdir()
            link = root / "link"
            if os.name == "nt":
                subprocess.run([os.environ["ComSpec"], "/d", "/c", "mklink", "/j", str(link), str(target)],
                               check=True, stdout=subprocess.DEVNULL)
            else:
                link.symlink_to(target, target_is_directory=True)
            try:
                with self.assertRaises(ValueError):
                    online.no_redirect(link / "input")
            finally:
                link.rmdir() if os.name == "nt" else link.unlink()


if __name__ == "__main__":
    unittest.main()
