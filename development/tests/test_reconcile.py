"""Path reconciliation: moved, renamed, deleted and new tracks.

These tests are the reason the cache stores a size and a nanosecond mtime.
`reconcile()` is pure - it takes the previous cache and this run's scan
results - so every ambiguity can be exercised without a disk, a model or audio.
The one disk test builds a real three-level tree, moves a file down a level,
and proves the move is reconciled rather than re-embedded.
"""
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

import numpy as np

from app.core import explorer as X
from app.analysis.tagger.evidence_reuse import reuse_relocated

LIB = r"C:\lib"


class TestEssentiaEvidenceReuse(unittest.TestCase):
    def test_five_track_relocation_preserves_original_evidence(self):
        tracks = {f"old/{i}.mp3": {"size": i + 10, "mtime": float(i),
                                    "mood": f"tag-{i}"} for i in range(5)}
        before = json.loads(json.dumps(tracks))
        current = {f"new/{i}.mp3": (i + 10, float(i)) for i in range(5)}
        self.assertEqual(reuse_relocated(tracks, current), 5)
        self.assertEqual({k: tracks[k] for k in before}, before)
        self.assertEqual([tracks[f"new/{i}.mp3"]["mood"] for i in range(5)],
                         [f"tag-{i}" for i in range(5)])

    def test_reuses_unique_unchanged_tracks_across_folders(self):
        tracks = {
            "A/one.mp3": {"size": 11, "mtime": 100.0, "mood": "calm"},
            "A/two.mp3": {"size": 12, "mtime": 200.0, "mood": "happy"},
        }
        current = {"B/one.mp3": (11, 100.0), "B/two.mp3": (12, 200.0)}
        self.assertEqual(reuse_relocated(tracks, current), 2)
        self.assertEqual(tracks["B/one.mp3"]["mood"], "calm")
        self.assertEqual(tracks["B/two.mp3"]["mood"], "happy")
        self.assertIn("A/one.mp3", tracks)

    def test_changed_or_ambiguous_tracks_are_never_guessed(self):
        cases = [
            ({"A/x.mp3": {"size": 10, "mtime": 1}}, {"B/x.mp3": (10, 2)}),
            ({"A/x.mp3": {"size": 10, "mtime": 1}}, {"B/x.mp3": (11, 1)}),
            ({"A/x.mp3": {"mtime": 1}}, {"B/x.mp3": (10, 1)}),
            ({"A/x.mp3": {"size": 10, "mtime": 1},
              "C/x.mp3": {"size": 10, "mtime": 1}}, {"B/x.mp3": (10, 1)}),
            ({"A/x.mp3": {"size": 10, "mtime": 1}},
             {"B/x.mp3": (10, 1), "C/x.mp3": (10, 1)}),
            ({"A/x.mp3": {"size": 10, "mtime": 1},
              "B/x.mp3": {"size": 10, "mtime": 2}}, {"B/x.mp3": (10, 1)}),
        ]
        for tracks, current in cases:
            with self.subTest(tracks=tracks, current=current):
                before = json.dumps(tracks, sort_keys=True)
                self.assertEqual(reuse_relocated(tracks, current), 0)
                self.assertEqual(json.dumps(tracks, sort_keys=True), before)


class TestReconcile(unittest.TestCase):
    def _current(self, *rows):
        return [(os.path.join(LIB, p), size, mtime) for p, size, mtime in rows]

    def test_unchanged_library_is_untouched(self):
        path = os.path.join(LIB, "A", "x.mp3")
        cache = {path: (111, 900, "E")}
        remapped, stats, moves = X.reconcile(
            cache, [(path, 900, 111)])
        self.assertEqual(remapped, cache)
        self.assertEqual(stats, {"moved": 0, "renamed": 0, "removed": 0, "new": 0})
        self.assertEqual(moves, [])

    def test_moved_track_reuses_its_embedding(self):
        old = os.path.join(LIB, "A", "x.mp3")
        new = os.path.join(LIB, "B", "x.mp3")
        remapped, stats, moves = X.reconcile({old: (111, 900, "E")},
                                             [(new, 900, 111)])
        self.assertEqual(remapped, {new: (111, 900, "E")})
        self.assertEqual(stats["moved"], 1)
        self.assertEqual((stats["new"], stats["removed"]), (0, 0))
        self.assertEqual(moves, [(old, new)])

    def test_moving_down_a_level_is_a_move_not_a_new_track(self):
        old = os.path.join(LIB, "A", "x.mp3")
        new = os.path.join(LIB, "A", "B", "C", "x.mp3")
        remapped, stats, _ = X.reconcile({old: (7, 10, "E")}, [(new, 10, 7)])
        self.assertEqual(stats["moved"], 1)
        self.assertEqual(remapped, {new: (7, 10, "E")})

    def test_case_change_in_the_name_still_matches(self):
        # Windows paths are case-insensitive; a rename that only changes case
        # must not look like a different track.
        old = os.path.join(LIB, "A", "Track.mp3")
        new = os.path.join(LIB, "A", "track.mp3")
        _, stats, _ = X.reconcile({old: (7, 10, "E")}, [(new, 10, 7)])
        self.assertEqual(stats["moved"], 1)

    def test_renamed_in_place_keeps_the_embedding(self):
        old = os.path.join(LIB, "A", "x.mp3")
        new = os.path.join(LIB, "A", "y.mp3")
        remapped, stats, moves = X.reconcile({old: (111, 900, "E")},
                                             [(new, 900, 111)])
        self.assertEqual(stats["renamed"], 1)
        self.assertEqual(remapped, {new: (111, 900, "E")})
        self.assertEqual(moves, [(old, new)])

    def test_renamed_and_moved_in_one_step(self):
        # The name is gone, so pass 1 cannot fire; the size+mtime fingerprint
        # still identifies the file exactly.
        old = os.path.join(LIB, "A", "x.mp3")
        new = os.path.join(LIB, "B", "y.mp3")
        _, stats, _ = X.reconcile({old: (111, 900, "E")}, [(new, 900, 111)])
        self.assertEqual(stats["renamed"], 1)

    def test_ambiguous_move_is_never_guessed(self):
        # Two tracks share a name, a size AND a mtime, and both moved: nothing
        # distinguishes them, so neither may borrow the other's embedding.
        a1 = os.path.join(LIB, "A", "x.mp3")
        b1 = os.path.join(LIB, "B", "x.mp3")
        a2 = os.path.join(LIB, "C", "x.mp3")
        b2 = os.path.join(LIB, "D", "x.mp3")
        remapped, stats, moves = X.reconcile(
            {a1: (1, 900, "E1"), b1: (1, 900, "E2")},
            [(a2, 900, 1), (b2, 900, 1)])
        self.assertEqual(remapped, {})
        self.assertEqual(stats["moved"], 0)
        self.assertEqual((stats["new"], stats["removed"]), (2, 2))
        self.assertEqual(moves, [])

    def test_mtime_disambiguates_lookalikes(self):
        # Same name and size, different mtimes: the second pass still knows
        # each file exactly, so the move is recovered instead of re-embedded.
        a1 = os.path.join(LIB, "A", "x.mp3")
        b1 = os.path.join(LIB, "B", "x.mp3")
        a2 = os.path.join(LIB, "C", "x.mp3")
        b2 = os.path.join(LIB, "D", "x.mp3")
        remapped, stats, _ = X.reconcile(
            {a1: (1, 900, "E1"), b1: (2, 900, "E2")},
            [(a2, 900, 2), (b2, 900, 1)])
        self.assertEqual(stats["moved"] + stats["renamed"], 2)
        self.assertEqual(remapped[a2][2], "E2")
        self.assertEqual(remapped[b2][2], "E1")

    def test_ambiguous_rename_is_never_guessed(self):
        # Identical size and mtime: a copied/duplicated pair. No guess.
        a = os.path.join(LIB, "A", "x.mp3")
        b = os.path.join(LIB, "A", "y.mp3")
        c = os.path.join(LIB, "A", "z.mp3")
        d = os.path.join(LIB, "A", "w.mp3")
        _, stats, _ = X.reconcile({a: (5, 900, "E1"), b: (5, 900, "E2")},
                                  [(c, 900, 5), (d, 900, 5)])
        self.assertEqual((stats["new"], stats["removed"]), (2, 2))
        self.assertEqual(stats["renamed"], 0)

    def test_deleted_track_is_dropped(self):
        gone = os.path.join(LIB, "A", "gone.mp3")
        kept = os.path.join(LIB, "A", "kept.mp3")
        remapped, stats, _ = X.reconcile({gone: (1, 2, "E1"), kept: (3, 4, "E2")},
                                         [(kept, 4, 3)])
        self.assertEqual(remapped, {kept: (3, 4, "E2")})
        self.assertEqual(stats["removed"], 1)

    def test_new_track_is_embedded(self):
        new = os.path.join(LIB, "A", "new.mp3")
        remapped, stats, _ = X.reconcile({}, [(new, 10, 5)])
        self.assertEqual(remapped, {})
        self.assertEqual(stats["new"], 1)

    def test_changed_size_is_not_a_move(self):
        # Re-encoded in place: same path, different size. reconcile maps the
        # path, but the stale entry must not be reused (embed_all compares).
        path = os.path.join(LIB, "A", "x.mp3")
        remapped, stats, _ = X.reconcile({path: (111, 900, "E")},
                                         [(path, 800, 111)])
        self.assertEqual(stats["moved"] + stats["new"] + stats["removed"], 0)
        self.assertEqual(remapped[path][1], 900, "stale size is visible to embed_all")

    def test_moved_lookalike_does_not_steal_a_cached_entry(self):
        # One cached file, two identical-looking new files: ambiguous -> new.
        old = os.path.join(LIB, "A", "x.mp3")
        n1 = os.path.join(LIB, "B", "x.mp3")
        n2 = os.path.join(LIB, "C", "x.mp3")
        _, stats, _ = X.reconcile({old: (1, 100, "E")},
                                  [(n1, 100, 1), (n2, 100, 1)])
        self.assertEqual(stats["moved"], 0)
        self.assertEqual(stats["new"], 2)

    def test_mixed_library_counts_add_up(self):
        keep = os.path.join(LIB, "A", "keep.mp3")
        moved_old = os.path.join(LIB, "A", "moved.mp3")
        renamed_old = os.path.join(LIB, "A", "renamed.mp3")
        gone = os.path.join(LIB, "A", "gone.mp3")
        cache = {
            keep: (1, 10, "K"),
            moved_old: (2, 20, "M"),
            renamed_old: (3, 30, "R"),
            gone: (4, 40, "G"),
        }
        current = [
            (keep, 10, 1),
            (os.path.join(LIB, "B", "moved.mp3"), 20, 2),
            (os.path.join(LIB, "A", "fresh-name.mp3"), 30, 3),
            (os.path.join(LIB, "A", "brand-new.mp3"), 50, 5),
        ]
        remapped, stats, moves = X.reconcile(cache, current)
        self.assertEqual(stats, {"moved": 1, "renamed": 1, "removed": 1, "new": 1})
        self.assertEqual(sorted(v[2] for v in remapped.values()), sorted(["K", "M", "R"]))
        self.assertEqual(len(moves), 2)
        self.assertEqual(len(remapped), 3)


class TestScanAndRekey(unittest.TestCase):
    TREE = {
        "A/one.mp3": b"one",
        "A/B/two.mp3": b"two",
        "A/B/C/three.mp3": b"three",
        "A/notes.txt": b"not audio",
    }

    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="clap_scan_")
        for rel, data in self.TREE.items():
            path = Path(self.base, rel)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.addCleanup(shutil.rmtree, self.base, True)

    def test_scan_finds_every_depth_and_ignores_other_extensions(self):
        found = {os.path.relpath(p, self.base).replace(os.sep, "/")
                 for p in X.scan_library(self.base)}
        self.assertEqual(found, {"A/one.mp3", "A/B/two.mp3", "A/B/C/three.mp3"})

    def test_depth_change_is_reconciled_as_a_move(self):
        cache = {}
        for path in X.scan_library(self.base):
            size, mtime = X.inspect(path)
            cache[path] = (mtime, size, "E:" + os.path.basename(path))
        old = os.path.join(self.base, "A", "one.mp3")
        new = os.path.join(self.base, "A", "B", "C", "one.mp3")
        os.replace(old, new)

        current = []
        for path in X.scan_library(self.base):
            size, mtime = X.inspect(path)
            current.append((path, size, mtime))
        remapped, stats, moves = X.reconcile(cache, current)
        self.assertEqual(stats["moved"], 1)
        self.assertEqual(stats["new"], 0)
        self.assertEqual(remapped[new], cache[old], "embedding follows the file")
        self.assertEqual(moves, [(old, new)])

    def test_rekey_moves_evidence_and_backs_up_once(self):
        tags = Path(self.base, "essentia_tags.json")
        old_rel, new_rel = "A/one.mp3", "A/B/C/one.mp3"
        payload = {"meta": {"tagger": "essentia"}, "tracks": {
            old_rel: {"mood": "happy"}, "A/B/two.mp3": {"mood": "calm"}}}
        tags.write_text(json.dumps(payload), encoding="utf-8")
        moves = [(os.path.join(self.base, old_rel), os.path.join(self.base, new_rel))]

        self.assertEqual(X.rekey_evidence(moves, base=self.base, tags_path=tags), 1)
        data = json.loads(tags.read_text(encoding="utf-8"))
        self.assertIn(new_rel, data["tracks"])
        self.assertNotIn(old_rel, data["tracks"])
        self.assertIn("A/B/two.mp3", data["tracks"])
        self.assertEqual(data["meta"], {"tagger": "essentia"})
        bak = tags.with_name(tags.name + ".bak")
        self.assertTrue(bak.exists())
        stamp = bak.stat().st_mtime_ns

        # Re-running the same move must not overwrite the original backup.
        self.assertEqual(X.rekey_evidence(moves, base=self.base, tags_path=tags), 0)
        self.assertEqual(bak.stat().st_mtime_ns, stamp)

    def test_rekey_never_overwrites_existing_evidence(self):
        tags = Path(self.base, "essentia_tags.json")
        payload = {"tracks": {"A/one.mp3": {"mood": "happy"},
                              "A/B/two.mp3": {"mood": "calm"}}}
        tags.write_text(json.dumps(payload), encoding="utf-8")
        moves = [(os.path.join(self.base, "A/one.mp3"),
                  os.path.join(self.base, "A/B/two.mp3"))]
        self.assertEqual(X.rekey_evidence(moves, base=self.base, tags_path=tags), 0)
        data = json.loads(tags.read_text(encoding="utf-8"))
        self.assertEqual(data["tracks"]["A/B/two.mp3"], {"mood": "calm"})

    def test_rekey_is_a_no_op_without_evidence(self):
        tags = Path(self.base, "missing.json")
        self.assertEqual(X.rekey_evidence([("a", "b")], base=self.base,
                                          tags_path=tags), 0)


class TestExtraSources(unittest.TestCase):
    """Folders added from the map: config hygiene, labels, evidence keys."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="clap_sources_"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.library = self.base / "Library"
        (self.library / "Album").mkdir(parents=True)
        (self.library / "Album" / "a.mp3").write_bytes(b"a")
        self.extra = self.base / "Loops"
        (self.extra / "Drums").mkdir(parents=True)
        (self.extra / "Drums" / "b.mp3").write_bytes(b"b")
        (self.extra / "c.mp3").write_bytes(b"c")
        self.env = self.base / ".env"

    def load(self, music=None):
        return X.load_extra_sources(path=self.env, music_dir=str(music or self.library),
                                    quiet=True)

    def test_save_then_load_round_trips_one_folder(self):
        X.save_extra_sources([str(self.extra)], path=self.env)
        self.assertEqual(self.load(), [str(self.extra.resolve())])
        self.assertEqual(X.read_env_value(X.EXTRA_KEY, self.env),
                         str(self.extra.resolve()))

    def test_save_keeps_other_env_keys_and_line_endings(self):
        self.env.write_bytes(b"CLAP_MODEL=x\r\nMUSIC_DIR=C:\\lib\r\n")
        X.save_extra_sources([str(self.extra)], path=self.env)
        raw = self.env.read_bytes()
        text = raw.decode("utf-8")
        self.assertIn("CLAP_MODEL=x", text)
        self.assertIn("MUSIC_DIR=C:\\lib", text)
        self.assertEqual(text.count("EXTRA_MUSIC_DIRS="), 1)
        self.assertIn(b"\r\n", raw)
        self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))
        self.assertNotIn(b"\n\n", raw)

    def test_quoted_list_is_read(self):
        self.env.write_text(f'{X.EXTRA_KEY}="{self.extra}"\n', encoding="utf-8")
        self.assertEqual(self.load(), [str(self.extra.resolve())])

    def test_missing_config_is_empty(self):
        self.assertEqual(self.load(), [])

    def test_malformed_config_is_ignored(self):
        self.env.write_bytes(b"\xff\xfe\x00broken\n")
        self.assertEqual(self.load(), [])

    def test_entries_inside_or_containing_the_library_are_dropped(self):
        X.save_extra_sources([str(self.library / "Album"), str(self.base)], path=self.env)
        self.assertEqual(self.load(), [])

    def test_missing_and_duplicate_entries_are_dropped(self):
        ghost = str(self.base / "ghost")
        X.save_extra_sources([str(self.extra), str(self.extra), ghost], path=self.env)
        self.assertEqual(self.load(), [str(self.extra.resolve())])

    def test_nested_extras_keep_the_first_registered_folder(self):
        inner = self.extra / "Drums"
        X.save_extra_sources([str(inner), str(self.extra)], path=self.env)
        self.assertEqual(self.load(), [str(inner.resolve())])

    def test_legacy_json_is_used_until_env_holds_the_key(self):
        legacy = self.base / "extra_sources.json"
        legacy.write_text(json.dumps({"folders": [str(self.extra)]}), encoding="utf-8")
        old_json, old_env = X.SOURCES_JSON, X.ENV_PATH
        X.SOURCES_JSON, X.ENV_PATH = legacy, self.env
        try:
            self.env.write_text("MUSIC_DIR=C:\\lib\n", encoding="utf-8")
            self.assertEqual(
                X.load_extra_sources(music_dir=str(self.library), quiet=True),
                [str(self.extra.resolve())])
            # The map's first save writes the key; from then on `.env` wins.
            X.save_extra_sources([], path=self.env)
            self.assertEqual(
                X.load_extra_sources(music_dir=str(self.library), quiet=True), [])
        finally:
            X.SOURCES_JSON, X.ENV_PATH = old_json, old_env

    def test_folder_for_uses_the_first_segment_below_the_owning_root(self):
        roots = [(str(self.library), "Library"), (str(self.extra), "Loops")]
        self.assertEqual(X.folder_for(str(self.library / "Album" / "a.mp3"), roots), "Album")
        self.assertEqual(X.folder_for(str(self.extra / "Drums" / "b.mp3"), roots), "Drums")
        self.assertEqual(X.folder_for(str(self.extra / "c.mp3"), roots), "Loops")

    def test_evidence_key_is_relative_inside_and_absolute_outside(self):
        self.assertEqual(
            X.evidence_key(str(self.library / "Album" / "a.mp3"), str(self.library)),
            "Album/a.mp3")
        outside = X.evidence_key(str(self.extra / "Drums" / "b.mp3"), str(self.library))
        self.assertTrue(outside.endswith("Loops/Drums/b.mp3"))
        self.assertNotIn("..", outside)

    def test_scan_sources_merges_library_and_extras(self):
        roots = [(str(self.library), "Library"), (str(self.extra), "Loops")]
        found = X.scan_sources(roots=roots)
        self.assertEqual(len(found), 3)
        self.assertTrue(any(p.endswith("a.mp3") for p in found))
        self.assertTrue(any(p.endswith("b.mp3") for p in found))


class TestCacheContract(unittest.TestCase):
    def test_schema_is_recorded_and_positive(self):
        self.assertGreaterEqual(X.CACHE_SCHEMA, 2)

    def test_saving_and_loading_round_trips_size_and_mtime(self):
        base = tempfile.mkdtemp(prefix="clap_cache_")
        self.addCleanup(shutil.rmtree, base, True)
        path = os.path.join(base, "x.mp3")
        Path(path).write_bytes(b"audio")
        emb = np.arange(4, dtype=np.float32)

        old_cache, old_schema = X.CACHE, X.CACHE_SCHEMA
        X.CACHE = Path(base, "embeddings.npz")
        try:
            X.save_cache([path], [emb])
            loaded = X.load_cache()
        finally:
            X.CACHE, X.CACHE_SCHEMA = old_cache, old_schema

        size, mtime = X.inspect(path)
        self.assertEqual(loaded[path][0], mtime)
        self.assertEqual(loaded[path][1], size)
        np.testing.assert_array_equal(loaded[path][2], emb)

    def test_a_failed_cache_write_keeps_the_previous_cache(self):
        """Stopping a scan mid-write must not cost a full re-embed."""
        from unittest import mock
        base = tempfile.mkdtemp(prefix="clap_cache_")
        self.addCleanup(shutil.rmtree, base, True)
        path = os.path.join(base, "x.mp3")
        Path(path).write_bytes(b"audio")
        emb = np.arange(4, dtype=np.float32)

        old_cache = X.CACHE
        X.CACHE = Path(base, "embeddings.npz")
        try:
            X.save_cache([path], [emb])
            before = X.CACHE.read_bytes()
            with mock.patch.object(X.np, "savez", side_effect=OSError("stopped")):
                with self.assertRaises(OSError):
                    X.save_cache([path], [emb])
            self.assertEqual(X.CACHE.read_bytes(), before)
            self.assertEqual([p.name for p in X.CACHE.parent.iterdir()
                              if p.name.endswith(".tmp.npz")], [])
            self.assertEqual(list(X.load_cache()), [path])
        finally:
            X.CACHE = old_cache


class TestWriteEnvMusicDir(unittest.TestCase):
    """The map can change the library, so `.env` is rewritten line by line.

    `.env` is configuration, not the library: the rewrite must keep every other
    key, so a new `MUSIC_DIR` never silently drops a model or clip setting.
    """

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="clap_env_"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.env = self.base / ".env"
        self.target = self.base / "New Library & Stuff"
        self.target.mkdir()

    def read(self):
        return self.env.read_text(encoding="utf-8")

    def test_replaces_the_existing_line_and_keeps_other_keys(self):
        self.env.write_text("CLAP_MODEL=x\nMUSIC_DIR=C:\\old\nCLAP_CLIPS=4\n",
                            encoding="utf-8")
        got = X.write_env_music_dir(self.target, env_path=self.env)
        self.assertEqual(got, str(self.target.resolve()))
        lines = self.read().splitlines()
        self.assertIn("CLAP_MODEL=x", lines)
        self.assertIn("CLAP_CLIPS=4", lines)
        self.assertEqual([ln for ln in lines if ln.startswith("MUSIC_DIR=")],
                         [f"MUSIC_DIR={self.target.resolve()}"])
        self.assertNotIn("C:\\old", self.read())

    def test_appends_when_the_key_is_missing(self):
        self.env.write_text("CLAP_MODEL=x\n", encoding="utf-8")
        X.write_env_music_dir(self.target, env_path=self.env)
        self.assertEqual(self.read().splitlines(),
                         ["CLAP_MODEL=x", f"MUSIC_DIR={self.target.resolve()}"])

    def test_creates_the_file_when_absent(self):
        X.write_env_music_dir(self.target, env_path=self.env)
        self.assertEqual(self.read().strip(), f"MUSIC_DIR={self.target.resolve()}")

    def test_keeps_crlf_and_leaves_no_temp_file(self):
        self.env.write_bytes(b"CLAP_MODEL=x\r\nMUSIC_DIR=C:\\old\r\n")
        X.write_env_music_dir(self.target, env_path=self.env)
        raw = self.env.read_bytes()
        self.assertIn(b"\r\n", raw)
        self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))
        self.assertEqual([p.name for p in self.base.iterdir() if p.suffix == ".tmp"], [])

    def test_duplicate_lines_collapse_to_one(self):
        self.env.write_text("MUSIC_DIR=C:\\a\nMUSIC_DIR=C:\\b\n", encoding="utf-8")
        X.write_env_music_dir(self.target, env_path=self.env)
        lines = self.read().splitlines()
        self.assertEqual(len([ln for ln in lines if ln.startswith("MUSIC_DIR=")]), 1)


class TestUnsupportedFormatFallback(unittest.TestCase):
    """An .m4a is a normal library file; it must not vanish from the map.

    libsndfile has no AAC decoder, so `librosa.load` raises "Format not
    recognised" and the track is skipped. ffmpeg covers the gap when it is
    installed - which, on a video-editing machine, it is.
    """

    def _tone_m4a(self):
        import shutil, subprocess, wave
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg not installed")
        base = Path(tempfile.mkdtemp(prefix="clap_ffmpeg_"))
        self.addCleanup(shutil.rmtree, base, True)
        wav, m4a = base / "tone.wav", base / "tone.m4a"
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(22050)
            w.writeframes(b"\x00\x00" * 22050)
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(wav),
                        "-c:a", "aac", str(m4a)], check=True)
        return m4a

    def test_m4a_decodes_to_a_mono_wav_at_the_model_rate(self):
        import wave
        decoded = X._decode_to_wav(self._tone_m4a())
        self.assertTrue(decoded)
        self.addCleanup(lambda: Path(decoded).unlink(missing_ok=True))
        with wave.open(decoded, "rb") as w:
            self.assertEqual(w.getframerate(), X.SR)
            self.assertEqual(w.getnchannels(), 1)
            self.assertGreater(w.getnframes(), X.SR // 2)

    def test_no_ffmpeg_means_no_decode(self):
        from unittest import mock
        with mock.patch.object(X.shutil, "which", return_value=None):
            self.assertEqual(X._decode_to_wav("anything.m4a"), "")


if __name__ == "__main__":
    unittest.main()
