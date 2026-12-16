import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import numpy as np

from app.core import explorer as X, portable_map as P


class TestPortableMap(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.roots = [self.base / name for name in ("A", "B", "C")]
        self.dest = self.base / "ALFA"
        for path in [*self.roots, self.dest]:
            path.mkdir()
        self.data = self.base / "app" / "data"
        self.cache = self.base / "app" / "cache"
        output = self.base / "app" / "output"
        self.env = self.base / "app" / ".env"
        self.env.parent.mkdir()
        self.env.write_text("CLAP_CLIPS=6\n", encoding="utf-8")
        context = patch.multiple(X, BASE_DIR=self.data.parent, DATA_DIR=self.data, CACHE_DIR=self.cache,
                                 CACHE=self.cache / "embeddings.npz", OUT_CSV=output / "clap_ranked.csv",
                                 OUT_HTML=output / "explorer.html", LAYOUT_STATE=self.data / "coordinates" / "layout.json",
                                 TAGS_JSON=self.data / "essentia_tags.json",
                                 MOODS_PATH=self.data / "moods.json", MAP_BACKUP_DIR=self.data / "map-import-backups")
        context.start()
        self.addCleanup(context.stop)
        self.defs = X.group_defaults()
        names = [g["name"] for g in self.defs]
        self.rows, self.embeddings, self.evidence, self.local = [], {}, {}, []
        for i in range(5):
            original = self.roots[i % 3] / f"track-{i}.mp3"
            original.write_bytes(bytes([i]) * (100 + i))
            dest = self.dest / f"renamed-{i}.mp3"
            shutil.copyfile(original, dest)
            self.local.append(dest)
            stat = original.stat()
            vector = np.zeros(512, dtype=np.float32)
            vector[i] = 1
            self.embeddings[str(original)] = (stat.st_mtime_ns, stat.st_size, vector)
            scores = {n: 0.1 for n in names}
            self.rows.append(dict(
                path=str(original), trackId=f"id-{i}", x=i / 5, y=i / 6, source="essentia",
                vocals="instrumental", confidence=0.8, voice_prob=0.1, genre="ambient",
                tags=[names[0]], best_tag=names[0], best_z=0.0, best_cos=0.1, z=scores,
                cos=scores, vocal_score=0.0, vocal_cos=-0.8, essentia_mood="relaxing",
                essentia_genre="ambient", essentia_genre_score=0.8, essentia_confidence=0.8,
                essentia_styles="ambient", essentia_instruments="piano", addition_age=i,
                override={"userVocal": "vocals"} if i == 0 else {}))
            key = X.evidence_key(str(original), str(self.roots[0]))
            self.evidence[key] = {"moodtheme": {"relaxing": 0.8}, "genre": "ambient",
                                  "genre_score": 0.8, "voice_score": 0.1,
                                  "mtime": stat.st_mtime, "size": stat.st_size}

    def archive(self):
        with patch.object(X, "saved_map", return_value={"tracks": self.rows, "groups": self.defs}), \
             patch.object(X, "load_cache", return_value=self.embeddings), \
             patch.object(X, "load_essentia", return_value=(self.evidence, {"fingerprint": {"version": 2}})):
            return P.make_archive(X, [str(root) for root in self.roots])

    def test_local_fast_matching_requires_verified_unchanged_files(self):
        bundle = P.read_archive(self.archive(), X)
        self.cache.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.cache / "clap-history.sqlite")) as db, db:
            db.execute("CREATE TABLE files (path TEXT, size INTEGER, stamp INTEGER, hash TEXT)")
            for item in bundle["tracks"]:
                path = Path(item["path"])
                stat = path.stat()
                db.execute("INSERT INTO files VALUES (?,?,?,?)",
                           (str(path), stat.st_size, stat.st_mtime_ns, item["sha256"]))
        with patch.object(X, "scan_sources", side_effect=AssertionError("unexpected scan")), \
             patch.object(P, "_digest", side_effect=AssertionError("unexpected audio read")):
            matches = P._local_matches(X, bundle, [str(root) for root in self.roots])
            self.assertEqual(len(matches), 5)
            with patch.object(X, "saved_map", return_value={"tracks": self.rows, "groups": self.defs}), \
                 patch.object(X, "load_cache", return_value=self.embeddings), \
                 patch.object(X, "load_essentia", return_value=(self.evidence, {"fingerprint": {"version": 2}})):
                P.make_archive(X, [str(root) for root in self.roots], local_fast=True)
            result = P.install(X, bundle, [str(root) for root in self.roots], self.env, "", local_fast=True)
            self.assertEqual((result["matched"], result["unmatched"]), (5, 0))
        changed = Path(bundle["tracks"][0]["path"])
        before = changed.stat()
        os.utime(changed, ns=(before.st_atime_ns, before.st_mtime_ns + 1000000000))
        with patch.object(P, "find_matches", wraps=P.find_matches) as full_match:
            result = P.install(X, bundle, [str(root) for root in self.roots], self.env, "", local_fast=True)
            self.assertEqual(result["matched"], 5)
            full_match.assert_called_once()
        changed.write_bytes(b"changed")
        self.assertIsNone(P._local_matches(X, bundle, [str(root) for root in self.roots]))
        changed.unlink()
        self.assertIsNone(P._local_matches(X, bundle, [str(root) for root in self.roots]))
        self.assertIsNone(P._local_matches(X, bundle, [str(self.dest)]))

    def test_many_roots_to_one_and_renamed_audio_preserve_evidence_and_coordinates(self):
        blob = self.archive()
        self.assertEqual(json.loads(blob)["format"], P.SCHEMA)
        self.assertRegex(P.filename(5),
                         r"^\d{8}_\d{6}_\(5 tracks\)_Sogravis Map Coordinates\.json$")
        bundle = P.read_archive(blob, X)
        local_groups = [{"id": "local-mood", "name": "Local mood", "color": "#123456",
                         "labels": {}, "genres": [], "keywords": ["renamed"]}]
        self.data.mkdir()
        local_moods = self.data / "moods.json"
        local_moods.write_text(json.dumps(local_groups), encoding="utf-8")
        profile = self.data / "mood_profiles" / "Local Profile.json"
        profile.parent.mkdir()
        profile.write_bytes(local_moods.read_bytes())
        expected = local_moods.read_bytes()
        bundle["tracks"][0]["track"]["override"]["userGroup"] = self.defs[0]["id"]
        # Same-name and same-size content is not enough.
        self.local[4].write_bytes(b"x" * self.local[4].stat().st_size)
        before = {p: p.read_bytes() for p in self.local}
        result = P.install(X, bundle, [str(self.dest)], self.env, "http://127.0.0.1:8765")
        self.assertEqual((result["matched"], result["unmatched"]), (4, 1))
        self.assertEqual(before, {p: p.read_bytes() for p in self.local})
        rows = {row["trackId"]: row for row in X.saved_map()["tracks"]}
        self.assertEqual(X.saved_map()["groups"], local_groups)
        self.assertEqual(rows["id-0"]["tags"], ["Local mood"])
        self.assertEqual(local_moods.read_bytes(), expected)
        self.assertEqual(profile.read_bytes(), expected)
        self.assertEqual(rows["id-3"]["x"], self.rows[3]["x"])
        self.assertEqual(rows["id-0"]["override"], {"userVocal": "vocals"})
        self.assertEqual(rows["id-0"]["path"], str(self.local[0]))
        tags = json.loads(X.TAGS_JSON.read_text(encoding="utf-8"))
        self.assertEqual(tags["tracks"][self.local[1].name]["genre"], "ambient")
        self.assertEqual(len(tags["history"]), 5)
        cached = X.load_cache()
        np.testing.assert_array_equal(cached[str(self.local[1])][2], next(
            v[2] for p, v in self.embeddings.items() if p.endswith("track-1.mp3")))
        with closing(sqlite3.connect(X.CACHE_DIR / "clap-history.sqlite")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM vectors").fetchone()[0], 5)
        self.assertIn("CLAP_CLIPS=6", self.env.read_text(encoding="utf-8"))
        self.assertIn(str(self.dest), self.env.read_text(encoding="utf-8"))
        self.assertTrue((self.data / "map-import-backups" / result["backup"] / "manifest.json").exists())

    def test_import_rejects_invalid_json_and_does_not_guess_duplicate_copies(self):
        for bad in (b"not JSON", b"PK\x03\x04", b'{"format":"unrelated"}'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                P.read_archive(bad, X)
        bundle = P.read_archive(self.archive(), X)
        shutil.copyfile(self.local[0], self.dest / "duplicate.mp3")
        matches = P.find_matches(X, bundle, [str(self.dest)])
        self.assertEqual({record["track"]["trackId"] for record, _, _ in matches},
                         {"id-1", "id-2", "id-3", "id-4"})
        self.assertFalse(X.OUT_HTML.exists())

    def test_import_rolls_back_map_and_preserves_existing_configuration_on_write_failure(self):
        bundle = P.read_archive(self.archive(), X)
        X.OUT_CSV.parent.mkdir()
        X.OUT_CSV.write_bytes(b"old csv")
        X.OUT_HTML.write_bytes(b"old map")
        old_env = self.env.read_bytes()
        replace = os.replace

        def fail_stage(src, destination):
            if Path(destination) == X.LAYOUT_STATE:
                raise OSError("injected failure")
            return replace(src, destination)

        with patch.object(P.os, "replace", side_effect=fail_stage):
            with self.assertRaisesRegex(OSError, "injected failure"):
                P.install(X, bundle, [str(self.dest)], self.env, "")
        self.assertEqual(self.env.read_bytes(), old_env)
        self.assertEqual(X.OUT_CSV.read_bytes(), b"old csv")
        self.assertEqual(X.OUT_HTML.read_bytes(), b"old map")
        self.assertFalse(X.CACHE.exists())
