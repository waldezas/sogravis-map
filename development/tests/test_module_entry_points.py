"""Read-only entry points must not prepare or migrate user data."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from app.core.paths import PROJECT_ROOT


class TestModuleEntryPoints(unittest.TestCase):
    def test_imports_and_check_leave_legacy_state_untouched(self):
        for code, expected in (
            ("from app.backend import launcher, server; from app.core import portable_map", 0),
            ("import runpy, sys; sys.argv = ['explorer', '--check']; "
             "runpy.run_module('app.core.explorer', run_name='__main__')", 1),
        ):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as temp:
                base = Path(temp)
                legacy = base / ".env"
                legacy.write_bytes(b"MUSIC_DIR=music\n")
                script = ("from app.core import paths; "
                          f"paths.PROJECT_ROOT = paths.Path({temp!r}); {code}")
                env = dict(os.environ, MUSIC_DIR=temp, SOGRAVIS_STORAGE_MODE="development")
                result = subprocess.run([sys.executable, "-B", "-c", script], cwd=PROJECT_ROOT,
                                        env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                if expected:
                    self.assertIn("failed", result.stdout)
                self.assertEqual(list(base.iterdir()), [legacy])
                self.assertEqual(legacy.read_bytes(), b"MUSIC_DIR=music\n")


if __name__ == "__main__":
    unittest.main()
