"""Zones: clustering on the 2D map, distinctiveness-based names, nesting.

`zones()` is pure - it takes the finished track rows (x, y, tags, vocals) - so
every invariant can be checked without a model, audio or a disk. The fixtures
are tight blobs with a little deterministic jitter, which is what the real map
looks like after UMAP.
"""
import math
import unittest

from app.core import explorer as X


def track(x, y, genre="", styles="", instruments="", voice=0.1,
          mood="Cheerful / Funny"):
    return {
        "x": x, "y": y,
        "essentia_genre": genre,
        "essentia_styles": styles,
        "essentia_instruments": instruments,
        "voice_prob": voice,
        "vocals": "vocals" if voice >= X.VOICE_THRESH else "instrumental",
        "best_tag": mood,
        "tags": [mood],
    }


def blob(cx, cy, count, **kw):
    """A tight round cluster; the jitter is deterministic (no RNG)."""
    out = []
    for i in range(count):
        angle = 2 * math.pi * i / count
        radius = 0.008 + 0.01 * ((i * 7) % 5)
        out.append(track(round(cx + radius * math.cos(angle), 4),
                         round(cy + radius * math.sin(angle), 4), **kw))
    return out


def four_blobs(count=40):
    return (blob(0.18, 0.20, count, genre="electronic", styles="techno",
                 instruments="synthesizer", mood="Upbeat / Active")
            + blob(0.80, 0.22, count, genre="classical", styles="orchestral",
                   instruments="piano", mood="Relaxing / Minimal")
            + blob(0.22, 0.80, count, genre="rock", styles="alternative rock",
                   instruments="electric guitar", mood="Emotional / Sad")
            + blob(0.82, 0.78, count, genre="jazz", styles="swing",
                   instruments="saxophone", mood="Relaxing / Minimal"))


class TestZoneShape(unittest.TestCase):
    def setUp(self):
        self.tracks = four_blobs()
        self.zones = X.zones(self.tracks)

    def test_every_track_lands_in_exactly_one_zone(self):
        self.assertTrue(self.zones)
        self.assertEqual(sum(z["n"] for z in self.zones), len(self.tracks))

    def test_sub_zones_nest_inside_their_zone(self):
        for zone in self.zones:
            self.assertTrue(zone["subs"], zone["name"])
            self.assertEqual(sum(s["n"] for s in zone["subs"]), zone["n"])
            for sub in zone["subs"]:
                self.assertTrue(sub["name"].startswith(zone["name"] + " — "),
                                f"{sub['name']!r} does not carry {zone['name']!r}")

    def test_sub_zones_are_not_too_small(self):
        for zone in self.zones:
            for sub in zone["subs"]:
                self.assertGreaterEqual(sub["n"], 5, sub["name"])

    def test_names_are_unique(self):
        names = [z["name"] for z in self.zones]
        self.assertEqual(len(set(names)), len(names))

    def test_outlines_are_polygons_inside_the_map(self):
        for zone in self.zones:
            for hull in [zone["hull"]] + [s["hull"] for s in zone["subs"]]:
                self.assertGreaterEqual(len(hull), 3)
                for x, y in hull:
                    self.assertGreaterEqual(x, -0.06)
                    self.assertLessEqual(x, 1.06)
                    self.assertGreaterEqual(y, -0.06)
                    self.assertLessEqual(y, 1.06)

    def test_sub_terms_do_not_repeat_the_parent(self):
        for zone in self.zones:
            for sub in zone["subs"]:
                self.assertFalse(set(sub["terms"]) & set(zone["terms"]), sub["name"])

    def test_clustering_is_deterministic(self):
        self.assertEqual(X.zones(self.tracks), self.zones)

    def test_a_tiny_library_gets_no_zones(self):
        self.assertEqual(X.zones(self.tracks[:5]), [])


class TestZoneNames(unittest.TestCase):
    def test_each_blob_is_named_by_its_own_terms(self):
        zones = X.zones(four_blobs())
        names = " ".join(z["name"] for z in zones)
        for term in ("electronic", "classical", "rock", "jazz"):
            self.assertIn(term, names)
        # The blob's instrument is the second term, not a library-wide habit.
        self.assertIn("piano", names)

    def test_a_term_every_track_has_names_nothing(self):
        tracks = (blob(0.2, 0.2, 40, genre="pop", styles="house")
                  + blob(0.8, 0.2, 40, genre="pop", styles="classical")
                  + blob(0.5, 0.8, 40, genre="pop", styles="rock"))
        names = [z["name"] for z in X.zones(tracks)]
        self.assertTrue(any("house" in n for n in names), names)
        self.assertFalse(any(n == "pop" or n.startswith("pop,") for n in names), names)

    def test_generic_score_is_omitted_without_requiring_a_second_term(self):
        for style, expected in (("Stage & Screen---Score", ["cello"]),
                                ("Stage & Screen --- Score", ["cello"]),
                                ("Stage & Screen---Film Score", ["film score", "cello"])):
            with self.subTest(style=style):
                members = [{"essentia_styles": style, "essentia_instruments": "cello"}] * 2
                self.assertEqual(X.distinctive_terms(members, members + [{}, {}]), expected)

    def test_shared_names_get_the_dominant_mood(self):
        tracks = (blob(0.15, 0.20, 40, genre="rock", mood="Cheerful / Funny")
                  + blob(0.85, 0.20, 40, genre="rock", mood="Emotional / Sad")
                  + blob(0.50, 0.80, 40, genre="jazz", mood="Relaxing / Minimal"))
        zones = X.zones(tracks)
        self.assertEqual(len(zones), 3)
        self.assertEqual(len({z["name"] for z in zones}), 3)
        rock = [z for z in zones if z["name"].startswith("rock")]
        self.assertEqual(len(rock), 2)
        for zone in rock:
            self.assertIn("(" + zone["mood"] + ")", zone["name"])

    def test_vocal_type_thresholds(self):
        self.assertEqual(X.vocal_type(0.0), "instrumental")
        self.assertEqual(X.vocal_type(0.2), "instrumental")
        self.assertEqual(X.vocal_type(0.21), "mixed vocals")
        self.assertEqual(X.vocal_type(0.59), "mixed vocals")
        self.assertEqual(X.vocal_type(0.6), "vocals")
        self.assertEqual(X.vocal_type(1.0), "vocals")

    def test_zones_report_their_vocal_share(self):
        mixed = [track(0.5, 0.8 + (i % 20) * 0.001, genre="c",
                       voice=0.9 if i % 2 else 0.1, mood="Relaxing / Minimal")
                 for i in range(40)]
        tracks = (blob(0.2, 0.2, 40, genre="a", voice=0.1, mood="Upbeat / Active")
                  + blob(0.8, 0.2, 40, genre="b", voice=0.9, mood="Cheerful / Funny")
                  + mixed)
        zones = X.zones(tracks)
        self.assertEqual(len(zones), 3)
        self.assertEqual(sorted(z["vocal"] for z in zones),
                         ["instrumental", "mixed vocals", "vocals"])
        shares = sorted(z["v"] for z in zones)
        self.assertEqual(shares[0], 0)
        self.assertEqual(shares[1], 0.5)
        self.assertEqual(shares[2], 1)


if __name__ == "__main__":
    unittest.main()
