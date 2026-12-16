"""Unit tests for the label rules that cannot be covered by `--check`.

`--check` validates artifacts; these tests validate behaviour. They are
stdlib-only (`python -m unittest`), need no model, no audio and no GPU, and
run in under a second.

The pure tag rules live in `app.core.explorer.choose_tags()`.
"""
import unittest

from app.core import explorer as X


class TestFilenameGenre(unittest.TestCase):
    """The file-name hint: token-aware, never a classification."""

    def test_matches_whole_words(self):
        cases = {
            "Bensound - The Elevator Bossa Nova.mp3": "Bossa nova",
            "Hip-Hop Beat.mp3": "Hip hop",
            "hip hop thing.mp3": "Hip hop",
            "Drum & Bass.mp3": "Drum and bass",
            "DNB.mp3": "Drum and bass",
            "Lo-Fi.mp3": "Lo-fi",
            "R&B.mp3": "R&B",
            "Café Jazz.mp3": "Jazz",
            "Rock_n_Roll.mp3": "Rock",
        }
        for name, want in cases.items():
            with self.subTest(name=name):
                self.assertEqual(X.filename_genre(name), want)

    def test_ignores_substrings(self):
        # "Popular" contains no genre token; "Rocket" is not "Rock".
        for name in ("Popular Song.mp3", "Rocket Man.mp3", "Soulful.mp3",
                     "Rockstar.mp3", "Japanese Traditional.mp3"):
            with self.subTest(name=name):
                self.assertEqual(X.filename_genre(name), "")

    def test_ambiguous_titles_are_a_known_hint_noise(self):
        # Documented false positives: a hint, never an override.
        self.assertEqual(X.filename_genre("House of Cards.mp3"), "House")
        self.assertEqual(X.filename_genre("March of the Pigs.mp3"), "March")

    def test_labels_are_canonical(self):
        for name in ("Jazz.mp3", "Techno.mp3", "Ambient.mp3", "Waltz.mp3",
                     "Orchestral.mp3", "Hip-Hop.mp3", "DNB.mp3"):
            with self.subTest(name=name):
                value = X.filename_genre(name)
                self.assertTrue(value == "" or value in set(X.FILENAME_GENRES.values()),
                                f"{value!r} is not canonical")


class TestChristmasKeyword(unittest.TestCase):
    def test_basename_only(self):
        self.assertTrue(X.has_christmas_keyword("Christmas Song.mp3"))
        self.assertTrue(X.has_christmas_keyword("The Christmas Waltz.mp3"))
        self.assertTrue(X.has_christmas_keyword("xmas-medley.wav"))
        # A FOLDER named Christmas must never make a track Christmas.
        self.assertFalse(X.has_christmas_keyword("Christmas/Ordinary Song.mp3"))
        self.assertFalse(X.has_christmas_keyword("C:/Music/Christmas/Jazz.mp3"))

    def test_ordinary_titles(self):
        for name in ("Snowfall Serenade.mp3", "Winter Light.mp3",
                     "Ordinary Song.mp3"):
            with self.subTest(name=name):
                self.assertFalse(X.has_christmas_keyword(name))

    def test_holiday_is_deliberately_a_christmas_keyword(self):
        # Broad on purpose: "holiday" is a Christmas-season word in this library.
        self.assertTrue(X.has_christmas_keyword("Holiday Road.mp3"))


class TestMoodVector(unittest.TestCase):
    def test_weighted_max_per_mood(self):
        rec = {"moodtheme": {"happy": 0.8, "sad": 0.6, "calm": 0.5}}
        vec = X.mood_vector(rec)
        self.assertEqual(len(vec), len(X.MOODS))
        by_mood = dict(zip(X.MOODS, vec))
        self.assertAlmostEqual(by_mood["Cheerful / Funny"], 0.8)
        self.assertAlmostEqual(by_mood["Emotional / Sad"], 0.6)
        # calm*1.0 = 0.5, and no other Relaxing label is present
        self.assertAlmostEqual(by_mood["Relaxing / Minimal"], 0.5)
        self.assertAlmostEqual(by_mood["Upbeat / Active"], 0.0)

    def test_strongest_label_wins_without_dilution(self):
        # One confident label beats ten weak ones (weighted max, not mean).
        rec = {"moodtheme": {"happy": 0.9, "fun": 0.1, "children": 0.1,
                             "positive": 0.1, "uplifting": 0.1, "summer": 0.1}}
        self.assertAlmostEqual(X.mood_vector(rec)[1], 0.9)

    def test_empty_record_is_all_zero(self):
        self.assertEqual(X.mood_vector({}), [0.0] * len(X.MOODS))


class TestChooseTags(unittest.TestCase):
    """SPEC criterion 4, exhaustively."""

    NAMES = list(X.MOODS)
    RELAX, CHEER, SAD, UPBEAT, EPIC, XMAS = range(len(X.MOODS))

    def _vec(self, **kw):
        """Build (z, raw) rows: unset moods sit at zero."""
        z = [0.0] * len(self.NAMES)
        raw = [0.0] * len(self.NAMES)
        for key, value in kw.items():
            idx = self.NAMES.index(key)
            z[idx], raw[idx] = value
        # A baseline raw high enough that z alone decides, unless overridden.
        return z, raw

    def _row(self, **kw):
        z, raw = self._vec(**kw)
        for i in range(len(raw)):
            if raw[i] == 0.0:
                raw[i] = 0.5
        return z, raw

    def test_forced_best_when_nothing_clears(self):
        z, raw = self._row()
        z[self.CHEER] = 0.1
        z[self.SAD] = -0.2
        tags = X.choose_tags(z, raw, self.NAMES)
        self.assertEqual(tags, [self.NAMES[self.CHEER]])

    def test_extra_tags_need_both_bars(self):
        z, raw = self._row()
        z[self.CHEER] = 1.4
        z[self.UPBEAT] = 0.9     # above THRESH
        z[self.EPIC] = 0.6       # above THRESH
        raw[self.UPBEAT] = 0.20  # above MIN_RAW
        raw[self.EPIC] = 0.05    # below MIN_RAW -> must be rejected
        tags = X.choose_tags(z, raw, self.NAMES)
        self.assertEqual(tags, [self.NAMES[self.CHEER], self.NAMES[self.UPBEAT]])

    def test_z_bar_is_enforced(self):
        z, raw = self._row()
        z[self.CHEER] = 1.0
        z[self.SAD] = 0.49       # just under THRESH
        raw[self.SAD] = 0.9
        self.assertEqual(X.choose_tags(z, raw, self.NAMES),
                         [self.NAMES[self.CHEER]])

    def test_max_three_tags(self):
        z, raw = self._row()
        for i, value in enumerate([1.5, 1.4, 1.3, 1.2, 1.1]):
            z[i], raw[i] = value, 0.5
        tags = X.choose_tags(z, raw, self.NAMES)
        self.assertEqual(len(tags), X.MAX_TAGS)
        self.assertEqual(tags, [self.NAMES[0], self.NAMES[1], self.NAMES[2]])

    def test_christmas_leads_and_is_threshold_exempt(self):
        z, raw = self._row()
        z[self.CHEER] = 3.0
        raw[self.CHEER] = 0.9
        z[self.XMAS] = 0.0       # weak audio evidence, as measured on real songs
        raw[self.XMAS] = 0.03
        tags = X.choose_tags(z, raw, self.NAMES, christmas_keyword=True)
        self.assertEqual(tags[0], X.CHRISTMAS_MOOD)
        self.assertEqual(tags[1], self.NAMES[self.CHEER])

    def test_christmas_alone_when_only_tag(self):
        z, raw = self._row()
        tags = X.choose_tags(z, raw, self.NAMES, christmas_keyword=True)
        self.assertEqual(tags, [X.CHRISTMAS_MOOD])

    def test_christmas_never_added_twice(self):
        z, raw = self._row()
        z[self.XMAS] = 2.0
        raw[self.XMAS] = 0.9
        tags = X.choose_tags(z, raw, self.NAMES, christmas_keyword=False)
        self.assertNotIn(X.CHRISTMAS_MOOD, tags,
                         "audio alone must never produce a Christmas tag")

    def test_no_uncertain_and_tags_are_known_moods(self):
        z, raw = self._row()
        scenarios = [
            (z, raw),
            ([2.0] + [0.0] * 5, [0.5] * 6),
            ([0.0, 0.0, 0.3] + [0.0] * 3, [0.5] * 6),
            ([-1.0] * 6, [0.0] * 6),
        ]
        for z_row, raw_row in scenarios:
            tags = X.choose_tags(z_row, raw_row, self.NAMES)
            self.assertTrue(tags)
            self.assertLessEqual(len(tags), X.MAX_TAGS)
            self.assertNotIn("Uncertain", tags)
            self.assertTrue(set(tags) <= set(self.NAMES))

    def test_best_tag_is_highest_z(self):
        z, raw = self._row()
        for i, value in enumerate([0.2, 1.1, 0.7, -0.5, 0.4, -1.0]):
            z[i], raw[i] = value, 0.5
        tags = X.choose_tags(z, raw, self.NAMES)
        self.assertEqual(tags[0], self.NAMES[self.CHEER])

    def test_degenerate_names_raise_instead_of_fabricating_christmas(self):
        # A names list with no non-Christmas mood cannot place a track without
        # inventing a Christmas tag, which criterion 4 forbids. Unreachable
        # with the six configured moods; raising keeps the rule honest.
        with self.assertRaises(ValueError):
            X.choose_tags([0.0], [0.0], [X.CHRISTMAS_MOOD])

    def test_boundaries_are_inclusive(self):
        z, raw = self._row()
        z[self.CHEER], raw[self.CHEER] = 0.8, 0.5
        # exactly at both bars: must qualify as an extra tag
        z[self.UPBEAT], raw[self.UPBEAT] = X.THRESH, X.MIN_RAW
        self.assertEqual(X.choose_tags(z, raw, self.NAMES),
                         [self.NAMES[self.CHEER], self.NAMES[self.UPBEAT]])
        # one epsilon under the raw floor: rejected
        raw[self.UPBEAT] = X.MIN_RAW - 0.001
        self.assertEqual(X.choose_tags(z, raw, self.NAMES),
                         [self.NAMES[self.CHEER]])
        # one epsilon under the z bar: rejected
        z[self.UPBEAT], raw[self.UPBEAT] = X.THRESH - 0.001, 0.5
        self.assertEqual(X.choose_tags(z, raw, self.NAMES),
                         [self.NAMES[self.CHEER]])


class TestSettings(unittest.TestCase):
    def test_thresholds_are_the_documented_ones(self):
        self.assertEqual(X.MAX_TAGS, 3)
        self.assertEqual(X.THRESH, 0.5)
        self.assertEqual(X.MIN_RAW, 0.08)
        self.assertEqual(X.CHRISTMAS_MOOD, X.MOODS[-1])
        self.assertEqual(len(X.MOODS), 6)

    def test_no_uncertain_mood_exists(self):
        self.assertNotIn("Uncertain", X.MOODS)


if __name__ == "__main__":
    unittest.main()
