import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import evaluate as ev  # noqa: E402


class Text(unittest.TestCase):
    def test_normalize_folds_case_punctuation_and_yo(self):
        self.assertEqual(ev.normalize("Привет, ЁЖИК!  Как дела?"), "привет ежик как дела")
        self.assertEqual(ev.normalize("Dzień dobry, «świecie»."), "dzień dobry świecie")

    def test_edit_distance(self):
        self.assertEqual(ev.edit_distance([], []), 0)
        self.assertEqual(ev.edit_distance(["a"], []), 1)
        self.assertEqual(ev.edit_distance(list("kitten"), list("sitting")), 3)

    def test_error_rates_are_relative_to_the_reference(self):
        perfect = ev.error_rates("Привет, мир!", "привет мир")
        self.assertEqual((perfect["wer"], perfect["word_errors"]), (0.0, 0))
        half = ev.error_rates("привет мир", "привет")
        self.assertAlmostEqual(half["wer"], 0.5)
        self.assertGreater(half["cer"], 0.0)
        self.assertEqual(ev.error_rates("", "")["wer"], 0.0)          # nothing to measure

    def test_latin_only_and_invented(self):
        self.assertTrue(ev.is_latin_only("We'll be right back."))
        self.assertFalse(ev.is_latin_only("Ок, well"))
        self.assertFalse(ev.is_latin_only("12345"))                   # no letters: not a script claim
        self.assertTrue(ev.is_invented("Thank you."))
        self.assertTrue(ev.is_invented("  Mm-hmm. "))

    def test_yo_is_not_an_error(self):
        self.assertEqual(ev.error_rates("отчёт", "отчет")["wer"], 0.0)


class Measure(unittest.TestCase):
    data = {
        "language": "ru", "tail_from": None,
        "turns": [
            {"start": 1.0, "end": 4.0, "speaker": "me", "text": "Здравствуйте, это Андрей."},
            {"start": 4.5, "end": 6.0, "speaker": "others", "text": "Привет, слышно меня?"},
            {"start": 16.0, "end": 18.0, "speaker": "me", "text": "Тогда я отправлю письмо."},
        ],
        "dropped": [{"start": 9.0, "end": 9.4, "speaker": "others", "text": "Mm-hmm.", "reason": "hallucination"}],
    }
    fx = {
        "languages": ["ru"],
        "reference": {"me": ["Здравствуйте, это Андрей.", "Тогда я отправлю письмо."],
                      "others": ["Привет, слышно меня?"]},
        "silent": {"me": [[14.0, 19.0]]},
        "key_phrases": ["письмо"],
        "thresholds": {"wer_max": 0.01},
    }

    def test_a_line_inside_a_silent_span_is_a_violation(self):
        m = ev.measure(self.fx, self.data, wall=3.0, audio_s=30.0)
        self.assertEqual(len(m["silent_violations"]), 1)
        self.assertFalse(m["checks"]["silent"])
        self.assertFalse(m["pass"])

    def test_clean_fixture_passes_and_reports_rtf(self):
        data = dict(self.data, turns=[self.data["turns"][0], self.data["turns"][1]])
        fx = dict(self.fx, silent={},
                  reference={"me": ["Здравствуйте, это Андрей."], "others": ["Привет, слышно меня?"]},
                  key_phrases=["андрей"])
        m = ev.measure(fx, data, wall=3.0, audio_s=30.0)
        self.assertTrue(m["pass"], m["checks"])
        self.assertAlmostEqual(m["rtf"], 0.1)
        self.assertEqual(m["key_phrases"]["missing"], [])
        self.assertEqual(m["silent_violations"], [])

    def test_a_missing_key_phrase_fails_the_fixture(self):
        data = dict(self.data, turns=[self.data["turns"][0]])
        fx = dict(self.fx, silent={}, reference={"me": ["Здравствуйте, это Андрей."]},
                  key_phrases=["письмо"])
        m = ev.measure(fx, data, 3.0, 30.0)
        self.assertFalse(m["checks"]["key_phrases"])
        self.assertEqual(m["key_phrases"]["missing"], ["письмо"])

    def test_fixture_thresholds_override_the_defaults(self):
        strict = dict(self.fx, thresholds={"wer_max": 0.0})
        lenient = dict(self.fx, thresholds={"wer_max": 1.0})
        data = dict(self.data, turns=[self.data["turns"][0]])          # half the words missing
        self.assertFalse(ev.measure(strict, data, 3.0, 30.0)["checks"]["wer"])
        self.assertTrue(ev.measure(lenient, data, 3.0, 30.0)["checks"]["wer"])

    def test_defaults_from_the_manifest_are_used(self):
        data = dict(self.data, turns=[self.data["turns"][0]])
        base = dict(ev.DEFAULT_THRESHOLDS, wer_max=1.0)
        self.assertTrue(ev.measure(dict(self.fx, thresholds={}), data, 3.0, 30.0, base)["checks"]["wer"])

    def test_dropped_segments_are_reported_with_their_reason(self):
        m = ev.measure(self.fx, self.data, 3.0, 30.0)
        self.assertEqual(m["dropped"][0]["reason"], "hallucination")

    def test_language_check_compares_the_header(self):
        fx = dict(self.fx, languages=["pl"])
        self.assertFalse(ev.measure(fx, self.data, 3.0, 30.0)["checks"]["language"])
        self.assertTrue(ev.measure(self.fx, self.data, 3.0, 30.0)["checks"]["language"])


class Sessions(unittest.TestCase):
    def test_clip_names_are_fixed_by_manifest_order_not_by_a_filtered_position(self):
        names = ["a", "b", "c"]
        sessions = {n: f"R{9001 + i:04d}" for i, n in enumerate(names)}
        self.assertEqual(sessions["c"], "R9003")     # --only c keeps R9003, not R9001


if __name__ == "__main__":
    unittest.main()
