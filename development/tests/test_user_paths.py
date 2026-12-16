"""Migration uses isolated fixtures; the user's music library is never touched."""
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from app.core.user_paths import prepare_user_data, resolve_user_data


class TestUserDataMigration(unittest.TestCase):
    def test_existing_state_is_copied_and_originals_archived(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for name, value in {".env": b"MUSIC_DIR=C:/music\n", "data/essentia_tags.json": b"{ }", "data/mood_profiles/Default.json": b"[]", "cache/embeddings.npz": b"cache", "output/clap_ranked.csv": b"path\n", "output/explorer.html": b'<img src="../templates/icons/logo.png">'}.items():
                path = base / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(value)
            result = prepare_user_data(base)
            backups = list((result / "legacy_backup").iterdir())
            self.assertEqual(len(backups), 1)
            backup = backups[0]
            self.assertEqual((result / "config/.env").read_bytes(), (backup / ".env").read_bytes())
            self.assertEqual((result / "data/essentia_tags.json").read_bytes(), (backup / "data/essentia_tags.json").read_bytes())
            self.assertEqual((result / "cache/embeddings.npz").read_bytes(), b"cache")
            self.assertTrue((result / "data/mood_profiles/Default.json").is_file())
            self.assertEqual((result / "output/explorer.html").read_bytes(),
                             (backup / "output/explorer.html").read_bytes())
            self.assertIn("/app/frontend/templates/icons/logo.png",
                          (result / "maps/current/explorer.html").read_text())
            self.assertTrue((backup / "output/explorer.html").exists())
            for name in (".env", "data", "cache", "output"):
                self.assertFalse((base / name).exists())
            (result / "data/essentia_tags.json").write_text("new")
            self.assertEqual(prepare_user_data(base), result)
            self.assertEqual((result / "data/essentia_tags.json").read_text(), "new")
            self.assertEqual((backup / "data/essentia_tags.json").read_bytes(), b"{ }")
            self.assertEqual(len(list((result / "legacy_backup").iterdir())), 1)

    def test_already_migrated_root_archives_remaining_legacy_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            target = prepare_user_data(base)
            (base / "data").mkdir()
            (base / "data/old.json").write_bytes(b"legacy")
            prepare_user_data(base)
            backups = list((target / "legacy_backup").iterdir())
            self.assertEqual(len(backups), 1)
            self.assertEqual((backups[0] / "data/old.json").read_bytes(), b"legacy")
            self.assertFalse((base / "data").exists())
            prepare_user_data(base)
            self.assertEqual(len(list((target / "legacy_backup").iterdir())), 1)

    def test_grouped_layout_copies_verified_state_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "user_data"
            root.mkdir()
            (root / ".migration-complete").write_text("1")
            originals = {"data/coordinates/layout.json": b"coordinates", "data/map-import-backups/old/manifest.json": b"backup", "data/mood_profiles/Default.json": b"default", "data/map_profiles/View.json": b"view", "data/moods.json": b"moods", "data/essentia_tags.json": b"tags", "data/additions.json": b"history", "data/track-overrides.json": b"overrides", "output/clap_ranked.csv": b"csv", "output/explorer.html": b'<img src="../../templates/icons/logo.png">', "cache/embeddings.npz": b"cache"}
            for name, value in originals.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(value)
            result = prepare_user_data(base)
            expected = {"maps/coordinates/layout.json": b"coordinates", "maps/import-backups/old/manifest.json": b"backup", "profiles/moods/Default.json": b"default", "profiles/maps/View.json": b"view", "config/moods.json": b"moods", "analysis/essentia_tags.json": b"tags", "analysis/additions.json": b"history", "analysis/track-overrides.json": b"overrides", "maps/current/clap_ranked.csv": b"csv", "cache/embeddings.npz": b"cache"}
            for name, value in expected.items():
                self.assertEqual((result / name).read_bytes(), value, name)
            for name, value in originals.items():
                self.assertEqual((root / name).read_bytes(), value, name)
            self.assertIn(b"/app/frontend/templates/icons/logo.png", (root / "maps/current/explorer.html").read_bytes())
            self.assertEqual((root / "maps/current/explorer.html").stat().st_mtime_ns,
                             (root / "output/explorer.html").stat().st_mtime_ns)
            (root / "analysis/essentia_tags.json").write_bytes(b"new")
            self.assertEqual(prepare_user_data(base), root)
            self.assertEqual((root / "analysis/essentia_tags.json").read_bytes(), b"new")

    def test_grouped_layout_never_overwrites_conflicts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "user_data"
            (root / "data").mkdir(parents=True)
            (root / "analysis").mkdir()
            (root / ".migration-complete").write_text("1")
            (root / "data/essentia_tags.json").write_bytes(b"original")
            (root / "analysis/essentia_tags.json").write_bytes(b"other")
            with self.assertRaises(RuntimeError):
                prepare_user_data(Path(tmp))
            self.assertEqual((root / "data/essentia_tags.json").read_bytes(), b"original")
            self.assertEqual((root / "analysis/essentia_tags.json").read_bytes(), b"other")
            self.assertFalse((root / ".grouped-layout-v1").exists())

    def test_storage_modes_are_explicit_and_do_not_touch_development_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "project"
            base.mkdir()
            portable = Path(tmp) / "portable" / "Sogravis.exe"
            local = Path(tmp) / "local"
            self.assertEqual(resolve_user_data(base, "development"), base / "user_data")
            self.assertEqual(resolve_user_data(base, "portable", portable), portable.parent / "user_data")
            with mock.patch.dict("os.environ", {"LOCALAPPDATA": str(local)}):
                installed = local / "Sogravis Map" / "user_data"
                self.assertEqual(resolve_user_data(base, "installed"), installed)
                self.assertEqual(prepare_user_data(base, "installed"), installed)
                self.assertTrue((installed / "maps/current").is_dir())
            with self.assertRaises(ValueError):
                resolve_user_data(base, "unknown")
            self.assertFalse((base / "user_data").exists())

    def test_existing_incomplete_target_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "user_data").mkdir()
            (base / "user_data/keep.txt").write_text("important")
            with self.assertRaises(RuntimeError):
                prepare_user_data(base)
            self.assertEqual((base / "user_data/keep.txt").read_text(), "important")

    def test_fresh_install_seeds_config_from_example(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            example = b'MUSIC_DIR="D:/Music"\n'
            bundled = base / "app/defaults/config.env.example"
            bundled.parent.mkdir(parents=True)
            bundled.write_bytes(example)
            result = prepare_user_data(base)
            self.assertEqual((result / "config/.env").read_bytes(), example)
            self.assertFalse((base / ".env").exists())
            (result / "config/.env").write_bytes(b'MUSIC_DIR="C:/My Music"\n')
            self.assertEqual(prepare_user_data(base), result)
            self.assertEqual((result / "config/.env").read_bytes(), b'MUSIC_DIR="C:/My Music"\n')

    def test_empty_install_creates_directory_structure(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = prepare_user_data(Path(tmp))
            for folder in ("config", "profiles/moods", "profiles/maps", "analysis", "cache",
                           "maps/current", "maps/coordinates", "maps/import-backups", "exports", "logs"):
                self.assertTrue((result / folder).is_dir())


if __name__ == "__main__":
    unittest.main()
