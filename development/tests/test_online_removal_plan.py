"""Isolated tests for the online uninstall planner."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[2] / "windows-installer/tools/online/uninstall_plan.py"
spec = importlib.util.spec_from_file_location("online_removal_plan", SCRIPT)
planner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(planner)


class RemovalPlanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "install"
        self.root.mkdir()
        self.put("app/setup/installed-files.json", "{}")

    def put(self, name, value):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value, encoding="utf-8")
        return path

    def manifest(self, files):
        self.put("app/setup/installed-files.json", json.dumps({"schema": 1, "files": files}))

    def test_owned_and_modified_and_keep(self):
        self.put("app/good.py", "good")
        self.put("README.md", "good")
        self.put("app/modified.py", "changed")
        self.put("app/unknown.py", "unknown")
        self.put("user_data/config/.env", "MUSIC_DIR=\n")
        self.put("user_data/maps/current/explorer.html", "map")
        self.put("user_data/maps/current/song.wav", "audio")
        self.put("user_data/profiles/maps/unrelated.json", '{"unrelated":true}')
        self.put("user_data/exports/maps/saved.json",
                 '{"format":"sogravis-portable-map-v1","tracks":[],"roots":[],"settings":{}}')
        (self.root / "user_data/my empty dir").mkdir()
        self.put("user_data/setup.lock", "lock")
        self.put("user_data/runtime/unknown", "runtime")
        h = hashlib.sha256(b"good").hexdigest()
        self.manifest({"app/good.py": h, "app/modified.py": h, "README.md": h})
        result = planner.plan(self.root)
        self.assertIn("app/good.py", result["files"])
        self.assertIn("README.md", result["files"])
        self.assertIn("user_data/maps/current/explorer.html", result["files"])
        self.assertIn("user_data/exports/maps/saved.json", result["files"])
        for name in ("app/modified.py", "app/unknown.py", "user_data/setup.lock",
                     "user_data/runtime/unknown", "user_data/maps/current/song.wav",
                     "user_data/profiles/maps/unrelated.json"):
            self.assertNotIn(name, result["files"])
        self.assertNotIn("user_data/runtime", result["dirs"])
        self.assertNotIn("user_data/my empty dir", result["dirs"])
        self.assertEqual(result["music_roots"], [])
        self.assertIn("app/setup/installed-files.json", result["files"])
        self.assertNotIn("user_data/config/.env", planner.plan(self.root, True)["files"])
        self.assertEqual(result["dirs"], sorted(result["dirs"], key=lambda d: (-d.count("/"), d)))

    def test_invalid_manifest(self):
        for name in ("../evil", "app/../evil", "user_data/runtime/x", "app/x:stream"):
            self.manifest({name: "a" * 64})
            with self.assertRaises(ValueError):
                planner.plan(self.root)

    def test_music_overlap_and_ambiguous(self):
        self.manifest({})
        for value in (str(self.root), str(self.root / "music"), str(self.root.parent), "relative"):
            self.put("user_data/config/.env", "MUSIC_DIR=" + value + "\n")
            with self.assertRaises(ValueError):
                planner.plan(self.root)
        self.put("user_data/config/.env", "MUSIC_DIR=\nMUSIC_DIR=\n")
        with self.assertRaises(ValueError):
            planner.plan(self.root)
        self.put("user_data/config/.env", "MUSIC_DIR=" + str(self.root.parent / "external") + "\n")
        self.assertEqual(planner.plan(self.root)["music_roots"],
                         [str((self.root.parent / "external").resolve())])

    def test_redirect_rejected(self):
        self.manifest({})
        target = self.root.parent / "outside"
        target.mkdir()
        link = self.root / "app" / "redirect"
        if os.name == "nt":
            subprocess.run([os.environ["ComSpec"], "/d", "/c", "mklink", "/j", str(link), str(target)],
                           check=True, stdout=subprocess.DEVNULL)
        else:
            link.symlink_to(target, target_is_directory=True)
        try:
            with self.assertRaises(ValueError):
                planner.plan(self.root)
        finally:
            link.rmdir() if os.name == "nt" else link.unlink()


if __name__ == "__main__":
    unittest.main()
