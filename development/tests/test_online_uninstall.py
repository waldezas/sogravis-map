"""Isolated uninstall validation tests; no WSL or music is accessed."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

SOURCE = Path(__file__).resolve().parents[2] / "windows-installer/tools/online/uninstall_runtime.py"
spec = importlib.util.spec_from_file_location("online_uninstall", SOURCE)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class UninstallValidationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.runtime = self.root / "user_data/runtime"
        setup = self.root / "app/setup"
        setup.mkdir(parents=True)
        for name in ("model-lock.json", "requirements.lock"):
            (setup / name).write_bytes(b"fixture")
        digest = hashlib.sha256(b"fixture").hexdigest()
        (self.runtime / "essentia").mkdir(parents=True)
        (self.runtime / "essentia/wsl.json").write_text("{}")
        (self.runtime / "ready.json").write_text(json.dumps({
            "model_lock": digest, "requirements": digest, "ffmpeg": {"fixture": "fixture"}
        }), encoding="utf-8")
        self.env = self.root / "user_data/config/.env"
        self.env.parent.mkdir()
        self.patches = mock.patch.multiple(module, ROOT=self.root, RUNTIME=self.runtime, SETUP=setup)
        self.patches.start()
        self.addCleanup(self.patches.stop)

    def test_external_music_and_verified_dispatch(self):
        self.env.write_text(f"MUSIC_DIR={self.root.parent / 'external-music'}\n", encoding="utf-8")
        remove = mock.Mock()
        with mock.patch.object(module.runpy, "run_path", return_value={"main": remove}):
            module.main()
        remove.assert_called_once_with(remove=True)

    def test_overlapping_music_never_dispatches(self):
        self.env.write_text(f"EXTRA_MUSIC_DIRS={self.runtime / 'music'}\n", encoding="utf-8")
        with mock.patch.object(module.runpy, "run_path") as dispatch:
            with self.assertRaises(ValueError):
                module.main()
        dispatch.assert_not_called()

    def test_unknown_runtime_entry_rejected(self):
        (self.runtime / "personal").mkdir()
        with self.assertRaises(ValueError):
            module.validate()

    def test_duplicate_music_roots_rejected(self):
        self.env.write_text("MUSIC_DIR=a\nMUSIC_DIR=b\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            module.validate()

    def test_missing_registration_receipt_does_not_dispatch(self):
        (self.runtime / "essentia/wsl.json").unlink()
        with mock.patch.object(module.runpy, "run_path") as dispatch:
            with self.assertRaisesRegex(ValueError, "ownership receipt"):
                module.main()
        dispatch.assert_not_called()

    def test_lock_mismatch_does_not_dispatch(self):
        (self.root / "app/setup/requirements.lock").write_bytes(b"unexpected")
        with mock.patch.object(module.runpy, "run_path") as dispatch:
            with self.assertRaisesRegex(ValueError, "runtime ownership"):
                module.main()
        dispatch.assert_not_called()


@unittest.skipUnless(os.name == "nt", "Windows PowerShell and NTFS junctions")
class PythonAliasTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.runtime = root / "runtime"
        python_dir = self.runtime / "python"
        self.target = python_dir / "cpython-3.13.15-windows-x86_64-none"
        self.alias = python_dir / "cpython-3.13-windows-x86_64-none"
        self.target.mkdir(parents=True)
        self.outside = root / "outside"
        self.outside.mkdir()
        for path in (self.target, self.outside):
            (path / "sentinel.txt").write_bytes(b"keep")

    def junction(self, target):
        subprocess.run([os.environ["ComSpec"], "/d", "/c", "mklink", "/j", str(self.alias), str(target)],
                       check=True, capture_output=True, timeout=10)
        self.addCleanup(lambda: self.alias.rmdir() if self.alias.exists() else None)

    def check_tree(self, remove):
        powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        # Load only the real path-guard functions, never the uninstall coordinator.
        command = r"""
            $ErrorActionPreference = 'Stop'
            $ast = [System.Management.Automation.Language.Parser]::ParseFile($env:SG_GUARD, [ref]$null, [ref]$null)
            $names = @('Assert-NoRedirect', 'Test-OwnedPythonAlias', 'Assert-Tree')
            foreach ($node in $ast.FindAll({
                param($n)
                $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -in $names
            }, $false)) { . ([scriptblock]::Create($node.Extent.Text)) }
            Assert-Tree $env:SG_RUNTIME -RemovePythonAlias:($env:SG_REMOVE -eq '1')
        """
        return subprocess.run([str(powershell), "-NoProfile", "-NonInteractive", "-Command", command],
                              env=dict(os.environ, SG_GUARD=str(SOURCE.with_name("uninstall.ps1")),
                                       SG_RUNTIME=str(self.runtime), SG_REMOVE=str(int(remove))),
                              capture_output=True, text=True, timeout=15)

    def test_owned_uv_junction_is_unlinked_without_touching_target(self):
        self.junction(self.target)
        result = self.check_tree(remove=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.alias.exists())
        result = self.check_tree(remove=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(os.path.lexists(self.alias))
        self.assertEqual((self.target / "sentinel.txt").read_bytes(), b"keep")

    def test_junction_to_another_folder_is_refused(self):
        self.junction(self.outside)
        result = self.check_tree(remove=True)
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("Redirected runtime entry refused", result.stderr)
        self.assertTrue(self.alias.exists())
        self.assertEqual((self.outside / "sentinel.txt").read_bytes(), b"keep")


if __name__ == "__main__":
    unittest.main()
