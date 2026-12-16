"""Exercise persisted history through the actual tagger and embedding entry points."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

import numpy as np
from app.core import explorer as X


class TrackHistory(unittest.TestCase):
    def test_tag_history_across_removals_moves_changes_and_force(self):
        fake = types.ModuleType("essentia")
        fake.log = types.SimpleNamespace()
        fake.standard = types.ModuleType("essentia.standard")
        spec = importlib.util.spec_from_file_location(
            "fixture_tagger", X.BASE_DIR / "app/analysis/tagger/tag_essentia.py")
        tag = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"essentia": fake, "essentia.standard": fake.standard}):
            spec.loader.exec_module(tag)
        for raw, expected in [("150.5", "00:02:30"), ("10843", "03:00:43"),
                              ("N/A", "duration unavailable"), ("nan", "duration unavailable")]:
            with self.subTest(duration=raw), patch.object(
                    tag.subprocess, "run", return_value=types.SimpleNamespace(stdout=raw)):
                self.assertEqual(tag.track_duration("test.mp3", "ffprobe"), expected)
        calls = []
        interrupt_at = "3.mp3"

        class Model:
            fingerprint = staticmethod(lambda _: {"version": 2})

            def __init__(self, _):
                calls.append("load")

            def tag(self, path):
                calls.append(Path(path).name)
                if Path(path).name == interrupt_at:
                    raise KeyboardInterrupt
                return {"mood": Path(path).read_text(), "genre": "", "voice_score": 0}

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            music = root / "music"
            music.mkdir()
            out = root / "tags.json"
            for i in range(5):
                (music / f"{i}.mp3").write_text(str(i))

            output = io.StringIO()

            def scan(force=False):
                calls.clear()
                args = ["tag", "--music-dir", music.as_posix(), "--out", str(out), "--quiet"]
                with patch.object(sys, "argv", args + (["--force"] if force else [])), \
                     patch.object(tag, "Tagger", Model), patch.object(tag, "REPO", root), \
                     patch.object(tag, "to_wsl_path", lambda x: x), patch.object(tag, "require_models"), \
                     patch.object(tag, "find_tracks", lambda r: sorted(p.as_posix() for p in Path(r).rglob("*.mp3"))), \
                     patch.object(tag.shutil, "which", return_value="ffprobe"), \
                     patch.object(tag.subprocess, "run", return_value=types.SimpleNamespace(stdout="150.5")), \
                     contextlib.redirect_stdout(output):
                    self.assertEqual(tag.main(), 0)
                return json.loads(out.read_text())

            with self.assertRaises(KeyboardInterrupt):
                scan()
            self.assertIn("Analyzing 3.mp3 (00:02:30)", output.getvalue())
            partial = json.loads(out.read_text())
            self.assertTrue(partial["meta"]["partial"])
            self.assertEqual(set(partial["tracks"]), {"0.mp3", "1.mp3", "2.mp3"})
            interrupt_at = None
            resumed = scan()
            self.assertEqual(calls, ["load", "3.mp3", "4.mp3"])
            self.assertFalse(resumed["meta"]["partial"])
            for key, record in partial["tracks"].items():
                self.assertEqual(resumed["tracks"][key], record)
            baseline = resumed["history"]
            self.assertEqual(len(baseline), 5)
            (music / "1.mp3").rename(root / "away.mp3")
            scan()
            self.assertFalse(calls)
            for folder in ("A", "B"):
                dest = music / folder
                dest.mkdir()
                (root / "away.mp3").rename(dest / "1.mp3")
                self.assertEqual(scan()["history"], baseline)
                self.assertFalse(calls)
                (dest / "1.mp3").rename(root / "away.mp3")
            (music / "new.mp3").write_text("new")
            scan()
            self.assertEqual(calls, ["load", "new.mp3"])
            (music / "new.mp3").write_text("changed")
            scan()
            self.assertEqual(calls, ["load", "new.mp3"])
            self.assertEqual(len(scan(True)["history"]), 5)
            self.assertEqual(len(calls), 6)

    def test_restored_vector_does_not_load_clap(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "original.mp3"
            source.write_bytes(b"recording")
            vector = np.array([[1, 2]], dtype=np.float32)
            with patch.object(X, "CACHE_DIR", root), patch.object(X, "save_cache"), \
                 patch.object(X, "_compute_embeddings", return_value=(
                     [str(source)], vector, vector, {str(source)})) as compute:
                X.embed_all([str(source)], ["prompt"], {})
                dest = root / "renamed.mp3"
                os.replace(source, dest)
                paths, embs, _, _ = X.embed_all([str(dest)], ["prompt"], {})
                self.assertEqual(paths, [str(dest)])
                np.testing.assert_array_equal(embs, vector)
                self.assertEqual(compute.call_count, 1)
