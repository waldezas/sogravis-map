"""Integration tests: five real tracks through the real analysis pipeline.

This is the one test that touches real state (`cache/embeddings.npz` and
`analysis/essentia_tags.json`). It does NOT load CLAP or read audio: it feeds the
cached vectors and the tagger evidence straight into `analyze()`, which is
where the evidence lookup, z-scoring, tag selection, folder derivation and
row assembly happen. It is skipped on a clone without those files.

The fallback tests below need no disk at all: they use fake absolute paths
and a synthetic evidence dict.
"""
import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from app.core import explorer as X


def _five_real_tracks():
    """Five (path, embedding, essentia_map) taken from the real artifacts."""
    cache = X.load_cache()
    essentia, _ = X.load_essentia(quiet=True)
    if not cache or not essentia:
        return None
    base = X.MUSIC_DIR.rstrip("\\/")
    by_name = {}
    for key in essentia:
        by_name.setdefault(os.path.basename(key).lower(), []).append(key)
    picked = []
    for path, (_, _, emb) in cache.items():
        key = X.evidence_key(path, base)
        name = os.path.basename(path).lower()
        matches = by_name.get(name, [])
        if len(matches) != 1:
            continue
        if key not in essentia:
            key = matches[0]
        if key not in essentia:
            continue
        picked.append((path, emb))
        if len(picked) == 5:
            break
    return picked, essentia


class TestFiveRealTracks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        found = _five_real_tracks()
        if not found:
            raise unittest.SkipTest("cache/ or analysis/ missing - nothing to integrate")
        cls.picked, essentia = found
        cls.essentia = essentia
        cls.paths = [p for p, _ in cls.picked]
        cls.E = np.stack([e for _, e in cls.picked]).astype(np.float32)
        with contextlib.redirect_stdout(io.StringIO()):
            cls.names, cls.tracks = X.analyze(cls.paths, cls.E, None, essentia)

    def test_row_per_track(self):
        self.assertEqual(len(self.tracks), 5)
        self.assertEqual(self.names, X.MOODS)

    def test_incremental_layout_keeps_anchors_and_is_bounded(self):
        paths = ["a","b","c","d"]
        vectors = np.array([[1.,0],[0,1],[.999,.001],[.001,.999]])
        anchors = {"a":[.1,.2],"b":[.8,.6]}
        xy = X.anchored_layout(paths, vectors, anchors)
        np.testing.assert_array_equal(xy[:2], list(anchors.values()))
        self.assertLess(np.linalg.norm(xy[2]-xy[0]), .02)
        self.assertLess(np.linalg.norm(xy[3]-xy[1]), .02)
        self.assertTrue(np.all((xy >= xy[0]) & (xy <= xy[1])))
        np.testing.assert_array_equal(xy, X.anchored_layout(paths, vectors, anchors))
        one_anchor = X.anchored_layout(paths[:3], vectors[:3], {"a":[.12,.23]})
        np.testing.assert_array_equal(one_anchor[0], [.12,.23])
        self.assertTrue(np.all((one_anchor >= 0) & (one_anchor <= 1)))

    def test_persisted_layout_migrates_and_tracks_stable_ids(self):
        import json
        import tempfile
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as temp:
            state_path = Path(temp) / "layout.json"
            html_path = Path(temp) / "explorer.html"
            ids = {"renamed.mp3":"stable-a", "b.mp3":"stable-b"}
            state = {"version":1, "settings":X.layout_settings(),
                     "tracks":{"stable-a":[.1,.2], "stable-b":[.8,.7]}}
            state_path.write_text(json.dumps(state), encoding="utf-8")
            with patch.object(X, "LAYOUT_STATE", state_path):
                self.assertEqual(
                    X.load_layout_anchors(["renamed.mp3","b.mp3"], ids),
                    {"renamed.mp3":[.1,.2], "b.mp3":[.8,.7]})
                self.assertEqual(
                    X.load_layout_anchors(["renamed.mp3"], ids, full_rebuild=True), {})
                state["settings"]["clip_count"] += 1
                state_path.write_text(json.dumps(state), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "Rebuild All"):
                    X.load_layout_anchors(["renamed.mp3"], ids)
                state_path.unlink()
                payload = {"tracks":[{"path":"old.mp3","trackId":"stable-a",
                                      "x":.25,"y":.4}]}
                html_path.write_text("const DATA = "+json.dumps(payload), encoding="utf-8")
                with patch.object(X, "OUT_HTML", html_path):
                    self.assertEqual(
                        X.load_layout_anchors(["renamed.mp3"], ids),
                        {"renamed.mp3":[.25,.4]})

    def test_failed_staged_map_write_preserves_last_artifacts(self):
        import tempfile
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            csv_path, html_path = root/"clap_ranked.csv", root/"explorer.html"
            state_path = root/"coordinates"/"layout.json"
            state_path.parent.mkdir()
            csv_path.write_bytes(b"old csv")
            html_path.write_bytes(b"old map")
            def staged_csv(*args):
                X.OUT_CSV.write_bytes(b"new csv")
            with patch.object(X, "OUT_CSV", csv_path), \
                 patch.object(X, "OUT_HTML", html_path), \
                 patch.object(X, "LAYOUT_STATE", state_path), \
                 patch.object(X, "write_csv", side_effect=staged_csv), \
                 patch.object(X, "write_html", side_effect=OSError("fixture failure")):
                with self.assertRaisesRegex(OSError, "fixture failure"):
                    X.write_build_outputs([], [], [], {})
            self.assertEqual(csv_path.read_bytes(), b"old csv")
            self.assertEqual(html_path.read_bytes(), b"old map")
            self.assertFalse(state_path.exists())

    def test_custom_group_fixture(self):
        from app.core.library_groups import validate
        import copy
        for count in (1, 50):
            defs = [{"id": f"g{i}", "name": f"Group {i}", "color": "#123456",
                     "genres": [], "labels": {}, "keywords": [Path(self.paths[0]).name]}
                    for i in range(count)]
            tracks = copy.deepcopy(self.tracks)
            names = X.assign_groups(validate(defs), tracks, self.essentia)
            self.assertEqual(tracks[0]["tags"], names[:X.MAX_TAGS])
            self.assertEqual(tracks[1]["tags"], ["Ungrouped"])
            self.assertEqual(set(tracks[0]["cos"]), set(names))
        self.assertTrue(X.preset_rules(validate(X.group_defaults())))
        self.assertTrue(X.preset_rules(list(reversed(X.group_defaults()))))
        with self.assertRaises(ValueError):
            validate(defs + [dict(defs[-1], id="extra", name="Extra")])

    def test_duplicate_current_names_do_not_inherit_evidence(self):
        paths = [str(Path(X.MUSIC_DIR) / f / "intro.mp3") for f in ("A", "B")]
        tracks = [{"path": p} for p in paths]
        group = dict(id="jazz", name="Jazz", color="#abcdef", genres=["Jazz"], labels={}, keywords=[])
        X.assign_groups([group], tracks, {"A/intro.mp3": {"genre": "Jazz", "genre_score": 0.9}})
        self.assertEqual([t["tags"] for t in tracks], [["Jazz"], ["Ungrouped"]])

    def test_shared_mood_thresholds_and_filename_priority(self):
        self.assertEqual(X.select_moods([2,.4,1],[.03,.9,.3],["Noise","Flat","Euphoria"],set(),set()),
                         ["Euphoria"])
        self.assertEqual(X.select_moods([2,.4,1],[.03,.9,.3],["Noise","Flat","Euphoria"],{"Flat"},{"Flat"}),
                         ["Flat","Euphoria"])

    def test_returning_to_default_restores_preset_assignments(self):
        import copy
        tracks = copy.deepcopy(self.tracks)
        defs = X.group_defaults()
        custom = dict(id="euphoria",name="Euphoria",color="#abc123",labels={"happy":1},
                      genres=[],keywords=[])
        X.apply_mood_rules(defs+[custom],tracks,self.essentia)
        X.apply_mood_rules(defs,tracks,self.essentia,explain=True)
        self.assertEqual([t["tags"] for t in tracks],[t["tags"] for t in self.tracks])

    def test_profile_storage_and_validation(self):
        from app.core.library_groups import map_settings, profile_dir, profile_file, store
        import json
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            folder = profile_dir(root,"map")
            with self.assertRaises(ValueError):
                profile_file(folder,"../outside")
            view = dict(k=1,ox=0,oy=0,opacity=.8,width=390,recent=3,
                        query="",vocals="all",group="",sort="title")
            file = profile_file(folder,"Overview")
            store(file,map_settings(view))
            self.assertEqual(map_settings(json.loads(file.read_text())),view)
            self.assertNotEqual(profile_dir(root,"mood"), folder)

    def test_history_survives_restart_and_move(self):
        import json
        from app.core.library_groups import batches, store
        state = batches(None, ["baseline"], [])
        state = batches(state, ["baseline", "first"], [])
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "history.json"
            store(path, state)
            state = batches(json.loads(path.read_text()), ["baseline", "renamed"], [("first", "renamed")])
        self.assertEqual(state["sequence"], 1)
        state = batches(state, ["baseline", "renamed", "second"], [])
        self.assertEqual(state["paths"], {"baseline": 0, "renamed": 1, "second": 2})
        from app.core.library_groups import track_ids
        ids = track_ids({"first":"original"}, ["first","renamed"], [("first","renamed")])
        self.assertEqual(ids["renamed"], "original")
        self.assertNotEqual(ids["first"], "original")

    def test_new_since_scan_marks_only_this_runs_embeddings(self):
        # Nothing was added on the warm path: every row is 0.
        self.assertEqual([t["new_since_scan"] for t in self.tracks], [0] * 5)
        added = {self.paths[0]}
        with contextlib.redirect_stdout(io.StringIO()):
            _, tracks = X.analyze(self.paths, self.E, None, self.essentia, added)
        flags = {t["path"]: t["new_since_scan"] for t in tracks}
        self.assertEqual(flags[self.paths[0]], 1)
        self.assertEqual(sum(flags.values()), 1)
        self.assertEqual(flags[self.paths[1]], 0)

    def test_every_track_is_placed_in_vocabulary(self):
        for t in self.tracks:
            with self.subTest(track=t["title"]):
                self.assertTrue(t["tags"])
                self.assertLessEqual(len(t["tags"]), X.MAX_TAGS)
                self.assertTrue(set(t["tags"]) <= set(X.MOODS))
                self.assertNotIn("Uncertain", t["tags"])
                self.assertEqual(t["best_tag"], t["tags"][0])

    def test_best_scores_match_the_chosen_tag(self):
        for t in self.tracks:
            with self.subTest(track=t["title"]):
                self.assertAlmostEqual(t["best_z"], t["z"][t["best_tag"]], places=2)
                self.assertAlmostEqual(t["best_cos"], t["cos"][t["best_tag"]], places=3)

    def test_z_scores_are_library_relative_standardised(self):
        # Guards the z computation itself: `z = raw - mean` (a plausible
        # refactor mistake) preserves ordering and would slip past every tag
        # assertion, but not past this one.
        zs = np.array([[t["z"][m] for m in X.MOODS] for t in self.tracks])
        raws = np.array([[t["cos"][m] for m in X.MOODS] for t in self.tracks])
        for j, mood in enumerate(X.MOODS):
            with self.subTest(mood=mood):
                if raws[:, j].std() < 1e-9:
                    continue                     # flat mood: z is defined as 0
                self.assertAlmostEqual(float(zs[:, j].mean()), 0.0, delta=0.02)
                self.assertAlmostEqual(float(zs[:, j].std()), 1.0, delta=0.02)

    def test_christmas_only_from_the_file_name(self):
        for t in self.tracks:
            kw = X.has_christmas_keyword(t["path"])
            with self.subTest(track=t["title"], keyword=kw):
                if kw:
                    self.assertEqual(t["tags"][0], X.CHRISTMAS_MOOD)
                else:
                    self.assertNotIn(X.CHRISTMAS_MOOD, t["tags"])

    def test_folder_and_path_agree(self):
        base = X.MUSIC_DIR.rstrip("\\/")
        for t in self.tracks:
            with self.subTest(track=t["title"]):
                self.assertTrue(t["path"].startswith(base))
                rel = os.path.relpath(os.path.dirname(t["path"]), base)
                want = rel.split(os.sep)[0] if rel != "." else os.path.basename(base)
                self.assertEqual(t["folder"], want)
                self.assertTrue(t["url"].startswith("file:"))

    def test_evidence_and_hint_fields_are_populated(self):
        for t in self.tracks:
            with self.subTest(track=t["title"]):
                self.assertEqual(t["source"], "essentia")
                self.assertTrue(t["essentia_mood"])
                self.assertEqual(t["filename_genre"], X.filename_genre(t["path"]))
                self.assertIn(t["christmas_keyword"], (0, 1))


class TestEvidenceLookup(unittest.TestCase):
    """Folder independence, with no disk access: analyse fake paths."""

    REC = {"moodtheme": {"happy": 0.9, "sad": 0.2}, "genre": "Jazz",
           "genre_score": 0.4, "mood": "happy", "mood_score": 0.9,
           "voice_score": 0.1, "top_genres": [], "top_styles": [],
           "top_instruments": []}

    def setUp(self):
        self.enterContext(patch.object(X, "MUSIC_DIR", str(X.BASE_DIR / "fixture-library")))

    def _fake(self, *parts):
        return os.path.join(X.MUSIC_DIR, *parts)

    def _analyze_one(self, path, essentia):
        E = np.zeros((1, 4), dtype=np.float32)
        with contextlib.redirect_stdout(io.StringIO()):
            _, tracks = X.analyze([path], E, None, essentia)
        return tracks[0]

    def test_relative_path_hit(self):
        path = self._fake("Some Folder", "Track One.mp3")
        track = self._analyze_one(path, {"Some Folder/Track One.mp3": self.REC})
        self.assertEqual(track["source"], "essentia")
        self.assertEqual(track["essentia_genre"], "Jazz")

    def test_unique_basename_fallback_after_folder_rename(self):
        path = self._fake("New Folder", "Track One.mp3")
        track = self._analyze_one(path, {"Old Folder/Track One.mp3": self.REC})
        self.assertEqual(track["source"], "essentia",
                         "a unique file name must survive a folder rename")

    def test_ambiguous_basename_stays_unmatched(self):
        path = self._fake("Folder", "Same Name.mp3")
        track = self._analyze_one(path, {
            "A/Same Name.mp3": self.REC,
            "B/Same Name.mp3": self.REC,
        })
        self.assertEqual(track["source"], "clap",
                         "an ambiguous name must not borrow another folder's record")

    def test_missing_record_falls_back_to_clap_labels(self):
        path = self._fake("Folder", "Nobody.mp3")
        track = self._analyze_one(path, {"Elsewhere/Other.mp3": self.REC})
        self.assertEqual(track["source"], "clap")
        self.assertTrue(track["tags"])

    def test_folder_column_is_the_folder_name_not_evidence(self):
        # A folder called "Christmas" must not make the track Christmas.
        path = self._fake("Christmas", "Ordinary Song.mp3")
        track = self._analyze_one(path, {})
        self.assertEqual(track["christmas_keyword"], 0)
        self.assertNotIn(X.CHRISTMAS_MOOD, track["tags"])


if __name__ == "__main__":
    unittest.main()
