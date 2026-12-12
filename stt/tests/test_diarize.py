import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import diarize as dz  # noqa: E402
import transcribe as t  # noqa: E402

S = t.Segment


def turns(*spec):
    return [dz.Turn(a, b, k) for a, b, k in spec]


class AssignTest(unittest.TestCase):
    label = staticmethod(lambda k: f"others#{k + 1}")

    def test_each_segment_takes_the_speaker_it_overlaps(self):
        segs = [S(0.0, 3.0, "Привет, как дела?", "others"), S(3.5, 6.0, "Хорошо, спасибо.", "others")]
        out, n = dz.assign(segs, turns((0.0, 3.1, 0), (3.4, 6.2, 1)), self.label, t.split_by_weights)
        self.assertEqual([s.speaker for s in out], ["others#1", "others#2"])
        self.assertEqual(n, 0)
        self.assertEqual([s.text for s in out], [s.text for s in segs])   # text untouched

    def test_a_segment_across_a_speaker_change_is_split_at_a_sentence_end(self):
        seg = S(0.0, 8.0, "Ты придёшь завтра на встречу? Да, приду к десяти утра.", "others", conf=0.8, lang="ru")
        out, n = dz.assign([seg], turns((0.0, 4.0, 0), (4.3, 8.0, 1)), self.label, t.split_by_weights)
        self.assertEqual(n, 1)
        self.assertEqual([(s.speaker, s.text) for s in out],
                         [("others#1", "Ты придёшь завтра на встречу?"), ("others#2", "Да, приду к десяти утра.")])
        self.assertTrue(all(s.lang == "ru" and s.conf == 0.8 for s in out))
        self.assertAlmostEqual(out[0].end, out[1].start)

    def test_a_short_overlap_does_not_split(self):
        seg = S(0.0, 5.0, "Длинная фраза одного человека без перерыва.", "others")
        out, n = dz.assign([seg], turns((0.0, 4.6, 0), (4.6, 9.0, 1)), self.label, t.split_by_weights)
        self.assertEqual((n, [s.speaker for s in out]), (0, ["others#1"]))

    def test_unmatched_segment_goes_to_a_near_turn_or_keeps_its_stream(self):
        near = S(5.0, 5.5, "Ага.", "others")
        far = S(30.0, 31.0, "Что?", "others")
        out, _ = dz.assign([near, far], turns((0.0, 4.0, 0)), self.label, t.split_by_weights)
        self.assertEqual([s.speaker for s in out], ["others#1", "others"])

    def test_one_word_cannot_be_split(self):
        seg = S(0.0, 4.0, "Да.", "others")
        out, n = dz.assign([seg], turns((0.0, 2.0, 0), (2.0, 4.0, 1)), self.label, t.split_by_weights)
        self.assertEqual((n, len(out)), (0, 1))


class OwnerAndProfilesTest(unittest.TestCase):
    def test_loudest_cluster_is_the_owner_only_with_a_clear_margin(self):
        self.assertEqual(dz.pick_owner({0: -40.0, 1: -28.0, 2: -41.0}), 1)
        self.assertIsNone(dz.pick_owner({0: -30.0, 1: -31.5}))
        self.assertEqual(dz.pick_owner({3: -50.0}), 3)

    def test_cluster_levels_are_the_median_of_their_frames(self):
        levels = [-60.0] * 10 + [-20.0] * 10 + [-45.0] * 10
        got = dz.cluster_levels(turns((1.0, 1.9, 0), (2.0, 2.9, 1)), levels, 0.1)
        self.assertEqual(got, {0: -20.0, 1: -45.0})

    def test_profiles_match_one_to_one_above_the_threshold(self):
        prof = {"me": [1.0, 0.0, 0.0], "Анна": [0.0, 1.0, 0.0]}
        cent = {0: [0.1, 0.99, 0.0], 1: [0.95, 0.1, 0.1], 2: [0.0, 0.0, 1.0]}
        self.assertEqual({k: v[0] for k, v in dz.match_profiles(cent, prof).items()}, {0: "Анна", 1: "me"})
        # two clusters close to one voice: only the closer one gets the name
        cent = {0: [0.9, 0.1, 0.0], 1: [0.99, 0.0, 0.0]}
        self.assertEqual({k: v[0] for k, v in dz.match_profiles(cent, prof).items()}, {1: "me"})

    def test_profile_is_a_running_mean_and_private(self):
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.dict("os.environ", {"MYPLAUD_VOICES": d}):
            dz.save_profile("me", [1.0, 0.0], 30)
            p = dz.save_profile("me", [0.0, 1.0], 30)
            self.assertEqual(oct(p.stat().st_mode & 0o777), "0o600")
            prof = dz.load_profiles()["me"]
            self.assertAlmostEqual(prof[0], prof[1])          # blended, not replaced
            dz.save_profile("me", [0.0, 1.0], 5, update=False)
            self.assertEqual(dz.load_profiles()["me"], [0.0, 1.0])


class LabelsTest(unittest.TestCase):
    def test_targets(self):
        self.assertEqual(t.diarize_targets("auto", True), ["others"])
        self.assertEqual(t.diarize_targets("auto", False), ["me"])
        self.assertEqual(t.diarize_targets("both", True), ["me", "others"])
        self.assertEqual(t.diarize_targets("others", False), [])
        self.assertEqual(t.diarize_targets("off", True), [])

    def test_owner_profile_and_numbering(self):
        names, nxt = t.label_speakers("me", [0, 1, 2], {2: ("Анна", 0.8)}, 1, "Я", "Собеседник", 1)
        self.assertEqual(names, {0: "Собеседник 1", 1: "Я", 2: "Анна"})
        names, nxt = t.label_speakers("others", [0, 1], {}, None, "Я", "Собеседник", nxt)
        self.assertEqual(names, {0: "Собеседник 2", 1: "Собеседник 3"})

    def test_markdown_lists_speakers_in_order_of_appearance(self):
        turns_ = [S(0, 1, "a", "me"), S(2, 3, "b", "others#2"), S(4, 5, "c", "others#1")]
        names = {"me": "Я", "others#1": "Собеседник 2", "others#2": "Собеседник 1"}
        order = t.speaker_order(turns_, names)
        self.assertEqual(order, ["Я", "Собеседник 1", "Собеседник 2"])
        md = t.render_markdown(turns_, "R1", "2026-01-01", 10, "ru", names, speakers=order)
        self.assertIn("speakers: [Я, Собеседник 1, Собеседник 2]", md)
        self.assertIn("**[00:02] Собеседник 1:** b", md)


class SpillTest(unittest.TestCase):
    table = [(0.0, 1.0, 6.4), (5.48, 20.2, 25.1)]   # two pieces stitched from 1.0-6.4 and 20.2-25.1

    def test_a_crammed_sentence_end_goes_back_to_the_previous_piece(self):
        segs = [S(2.9, 6.4, "Давайте начнем встречу по", "me"), S(20.2, 20.36, "проекту.", "me"),
                S(20.36, 25.0, "По серверу есть задержка.", "me")]
        out = t.repair_spill(segs, self.table)
        self.assertEqual([x.text for x in out], ["Давайте начнем встречу по проекту.", "По серверу есть задержка."])
        self.assertEqual(out[0].end, 6.4)

    def test_a_real_short_reply_is_left_alone(self):
        segs = [S(2.9, 6.4, "Ты придёшь", "me"), S(20.2, 20.6, "Да.", "me")]           # normal speed
        self.assertEqual(len(t.repair_spill(segs, self.table)), 2)
        segs = [S(2.9, 6.4, "Ты придёшь?", "me"), S(20.2, 20.3, "Да.", "me")]          # previous one is complete
        self.assertEqual(len(t.repair_spill(segs, self.table)), 2)
        segs = [S(2.9, 6.4, "Ты придёшь", "me"), S(22.0, 22.1, "Да.", "me")]           # not at a piece start
        self.assertEqual(len(t.repair_spill(segs, self.table)), 2)


class ExportTest(unittest.TestCase):
    def _touch(self, p, size=2048):
        p.write_bytes(b"\0" * size)

    def test_txt_path_and_folder_select_the_session(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            for n in ("R0010ME.WAV", "R0010OT.WAV"):
                self._touch(d / n)
            (d / "R0010.TXT").write_text("start=2026-12-01T10:00:00\n")
            self.assertEqual(t.find_pair(str(d / "R0010.TXT"), None), (d / "R0010ME.WAV", d / "R0010OT.WAV", "R0010"))
            self.assertEqual(t.find_pair(str(d), None)[2], "R0010")

    def test_renamed_export_is_understood(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            self._touch(d / "meeting-me.wav")
            self._touch(d / "meeting-ot.wav")
            (d / "meeting.txt").write_text("start=2026-12-01T10:00:00\nrate=48000\n")
            me, ot, name = t.find_pair(str(d / "meeting.txt"), None)
            self.assertEqual((me.name, ot.name, name), ("meeting-me.wav", "meeting-ot.wav", "meeting"))
            self.assertEqual(t.session_meta(me)["start"], "2026-12-01T10:00:00")
            self.assertEqual(t.find_pair(str(d), None)[:2], (me, ot))

    def test_single_wav_export_is_a_dictation(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            self._touch(d / "visit.wav")
            (d / "visit.txt").write_text("mode=mic-only\n")
            me, ot, name = t.find_pair(str(d / "visit.txt"), None)
            self.assertEqual((me.name, ot, name), ("visit.wav", None, "visit"))

    def test_ambiguous_export_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            self._touch(d / "a.wav")
            self._touch(d / "b.wav")
            with self.assertRaises(SystemExit):
                t.find_pair(str(d), None)


import unittest.mock  # noqa: E402

if __name__ == "__main__":
    unittest.main()
