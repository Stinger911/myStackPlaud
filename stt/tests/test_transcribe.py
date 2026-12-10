import sys
import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import transcribe as t  # noqa: E402


class Progress(unittest.TestCase):
    def test_progress_emits_machine_readable_event(self):
        output = io.StringIO()
        with redirect_stdout(output):
            t.report_progress("transcription", "Decoding me", current=1, total=2)
        prefix, payload = output.getvalue().strip().split(" ", 1)
        self.assertEqual(prefix, "PROGRESS")
        self.assertEqual(json.loads(payload), {
            "stage": "transcription", "message": "Decoding me", "current": 1, "total": 2,
        })


class Regions(unittest.TestCase):
    def test_threshold_is_adaptive_and_bounded(self):
        quiet_room = [-51.0] * 90 + [-32.0] * 10
        self.assertAlmostEqual(t.noise_adaptive_threshold(quiet_room), -43.0)
        self.assertEqual(t.noise_adaptive_threshold([-120.0] * 50), -65.0)   # lower bound
        self.assertEqual(t.noise_adaptive_threshold([-20.0] * 50), -35.0)    # upper bound

    def test_regions_merge_pad_and_drop_blips(self):
        levels = [-60.0] * 10 + [-30.0] * 5 + [-60.0] * 3 + [-30.0] * 5 + [-60.0] * 20 + [-30.0] * 1 + [-60.0] * 10
        regions = t.active_regions(levels, -45.0, pad_s=0.0)
        self.assertEqual(len(regions), 1)               # gap of 0.3 s merged, 0.1 s blip dropped
        self.assertAlmostEqual(regions[0][0], 1.0)
        self.assertAlmostEqual(regions[0][1], 2.3)

    def test_padding_stays_inside_the_file(self):
        regions = t.active_regions([-30.0] * 10, -45.0, pad_s=0.3)
        self.assertEqual(regions, [(0.0, 1.0)])


class Filtering(unittest.TestCase):
    def test_hallucination_in_silence_is_dropped(self):
        regions = [(10.0, 14.0)]
        segs = [t.Segment(10.5, 13.0, "real speech", "me"), t.Segment(40.0, 42.0, "Thanks for watching", "me")]
        kept = t.keep_voiced(segs, regions)
        self.assertEqual([s.text for s in kept], ["real speech"])

    def test_non_speech_markers_are_ignored(self):
        data = {"transcription": [{"offsets": {"from": 0, "to": 1000}, "text": " [BLANK_AUDIO]"},
                                  {"offsets": {"from": 1000, "to": 2500}, "text": " Привет."}],
                "result": {"language": "ru"}}
        segs, lang = t.parse_whisper_cpp_json(data, "me")
        self.assertEqual(lang, "ru")
        self.assertEqual([(s.start, s.end, s.text) for s in segs], [(1.0, 2.5, "Привет.")])

    def test_known_hallucination_dropped_only_when_short(self):
        self.assertTrue(t.is_hallucination(" Bye.", 0.8))
        self.assertTrue(t.is_hallucination("Thank you!", 1.5))
        self.assertFalse(t.is_hallucination("Thank you", 6.0))           # long segment: keep
        self.assertFalse(t.is_hallucination("Thank you for the offer.", 1.0))  # real sentence: keep

    def test_punctuation_only_text_is_ignored(self):
        data = {"transcription": [{"offsets": {"from": 0, "to": 500}, "text": " ."},
                                  {"offsets": {"from": 500, "to": 900}, "text": " ... "}]}
        self.assertEqual(t.parse_whisper_cpp_json(data, "me")[0], [])


class Clipping(unittest.TestCase):
    def test_segment_start_is_trimmed_to_the_first_speech(self):
        regions = [(9.0, 12.0), (14.0, 15.0)]
        segs = [t.Segment(0.0, 15.0, "long", "me")]          # whisper.cpp started it at the window edge
        out = t.clip_to_regions(segs, regions)
        self.assertEqual((out[0].start, out[0].end), (9.0, 15.0))

    def test_clipping_keeps_confidence_and_language(self):
        out = t.clip_to_regions([t.Segment(0.0, 15.0, "long", "me", conf=0.3, lang="ru")], [(9.0, 12.0)])
        self.assertEqual((out[0].conf, out[0].lang), (0.3, "ru"))

    def test_segment_without_speech_is_removed(self):
        self.assertEqual(t.clip_to_regions([t.Segment(30.0, 32.0, "x", "me")], [(9.0, 12.0)]), [])


class Chunks(unittest.TestCase):
    def test_close_regions_are_joined_far_ones_are_not(self):
        levels = [-60.0] * 600
        chunks = t.build_chunks([(1.0, 3.0), (4.0, 6.0), (30.0, 32.0)], levels)
        self.assertEqual(chunks, [(1.0, 6.0), (30.0, 32.0)])

    def test_long_region_is_cut_at_the_quietest_frame(self):
        levels = [-30.0] * 700
        levels[int(25.0 / t.FRAME_S)] = -70.0            # a pause at 25 s, inside the last 6 s window
        chunks = t.build_chunks([(0.0, 40.0)], levels, max_s=28.0)
        self.assertEqual(len(chunks), 2)
        self.assertAlmostEqual(chunks[0][1], 25.0, places=1)
        self.assertAlmostEqual(chunks[1][0], 25.0, places=1)
        self.assertEqual(chunks[1][1], 40.0)

    def test_packing_merges_across_pauses_up_to_the_speech_budget(self):
        levels = [-40.0] * 3000
        regions = [(i * 10.0, i * 10.0 + 4.0) for i in range(10)]      # 4 s of speech every 10 s
        self.assertEqual(len(t.build_chunks(regions, levels)), 10)      # default: one chunk per region
        packed = t.build_chunks(regions, levels, pack_speech_s=25.0)
        self.assertEqual(packed, [(0.0, 54.0), (60.0, 94.0)])           # 6 regions = 24 s, then 4
        self.assertAlmostEqual(sum(b - a for a, b in regions), 40.0)
        for a, b in packed:                                              # every region is inside some chunk
            self.assertTrue(all(any(c <= ra and rb <= d for c, d in packed) for ra, rb in regions))

    def test_packing_respects_the_span_limit_and_keeps_long_pieces_whole(self):
        levels = [-40.0] * 3000
        regions = [(0.0, 2.0), (100.0, 102.0), (200.0, 202.0)]          # 100 s apart
        self.assertEqual(len(t.build_chunks(regions, levels, pack_speech_s=25.0, max_span_s=50.0)), 3)
        self.assertEqual(len(t.build_chunks(regions, levels, pack_speech_s=25.0, max_span_s=120.0)), 2)
        self.assertEqual(len(t.build_chunks(regions, levels, pack_speech_s=25.0, max_span_s=250.0)), 1)
        big = t.build_chunks([(0.0, 40.0), (45.0, 47.0)], levels, pack_speech_s=25.0)
        self.assertGreaterEqual(len(big), 2)                            # a 40 s run is still cut near 28 s

    def test_blips_shorter_than_min_are_dropped(self):
        self.assertEqual(t.build_chunks([(5.0, 5.2)], [-60.0] * 100), [])


class Merging(unittest.TestCase):
    def test_same_speaker_joined_other_speaker_interleaved(self):
        segs = [t.Segment(0, 2, "a", "others"), t.Segment(2.5, 4, "b", "others"),
                t.Segment(3, 5, "c", "me"), t.Segment(20, 22, "d", "others")]
        turns = t.merge_turns(segs)
        self.assertEqual([(x.speaker, x.text) for x in turns],
                         [("others", "a b"), ("me", "c"), ("others", "d")])

    def test_long_run_is_cut_at_the_longest_pause_within_the_limit(self):
        # 10 segments of 10 s, 0.2 s apart except a 1.5 s pause after the 4th: 60 s cap
        segs, x = [], 0.0
        for i in range(10):
            segs.append(t.Segment(x, x + 10, f"s{i}", "others"))
            x += 10 + (1.5 if i == 3 else 0.2)
        turns = t.merge_turns(segs, max_s=60, max_words=150)
        self.assertTrue(all(tn.end - tn.start <= 60 for tn in turns))
        self.assertEqual(turns[0].text, "s0 s1 s2 s3")           # cut at the long pause
        self.assertEqual(turns[1].start, segs[4].start)          # each turn keeps its own timestamp

    def test_word_cap_applies_too(self):
        segs = [t.Segment(i * 3.0, i * 3.0 + 2.9, " ".join(["w"] * 40), "me") for i in range(10)]
        turns = t.merge_turns(segs, max_s=1000, max_words=150)
        self.assertTrue(all(len(tn.text.split()) <= 150 for tn in turns))
        self.assertEqual(sum(len(tn.text.split()) for tn in turns), 400)

    def test_one_huge_segment_is_cut_at_sentence_ends(self):
        text = " ".join(f"Слово{i}." if i % 10 == 9 else f"слово{i}" for i in range(300))
        turns = t.merge_turns([t.Segment(0, 200, text, "others")], max_s=60, max_words=150)
        self.assertGreaterEqual(len(turns), 2)
        self.assertEqual(" ".join(tn.text for tn in turns), text)   # nothing lost
        self.assertTrue(all(len(tn.text.split()) <= 150 and tn.end - tn.start <= 60.01 for tn in turns))
        self.assertTrue(all(tn.text.endswith(".") for tn in turns))
        self.assertAlmostEqual(turns[0].start, 0.0)

    def test_turn_gets_the_language_of_most_of_its_speech(self):
        segs = [t.Segment(0, 6, "a", "me", lang="ru"), t.Segment(6.5, 8, "b", "me", lang="en")]
        self.assertEqual(t.merge_turns(segs)[0].lang, "ru")

    def test_language_shares_and_header(self):
        segs = [t.Segment(0, 300, "x", "me", lang="ru"), t.Segment(300, 330, "y", "me", lang="en"),
                t.Segment(330, 332, "z", "me", lang="de")]
        shares = t.language_shares(segs)
        self.assertEqual(list(shares), ["ru", "en"])            # 'de' is 0.6 %: below the listing floor
        self.assertEqual(t.format_languages(shares), "ru 90%, en 9%")
        self.assertEqual(t.format_languages(t.language_shares([t.Segment(0, 5, "x", "me", lang="pl")])), "pl")
        self.assertEqual(t.format_languages(t.language_shares([t.Segment(0, 5, "x", "me", lang="und")])), "")

    def bc_case(self):
        return [t.Segment(0, 5, "Расскажу про план", "me"), t.Segment(5.2, 5.8, "Mm-hmm.", "others"),
                t.Segment(6.5, 10, "и про сроки", "me"), t.Segment(30, 33, "Да, понятно", "others")]

    def test_backchannel_detection(self):
        self.assertTrue(t.is_backchannel(t.Segment(0, 0.8, "Mm-hmm.", "others")))
        self.assertTrue(t.is_backchannel(t.Segment(0, 0.8, "Угу, угу", "others")))
        self.assertFalse(t.is_backchannel(t.Segment(0, 0.8, "Да.", "others")))          # may be an answer
        self.assertFalse(t.is_backchannel(t.Segment(0, 3.0, "Mm-hmm.", "others")))      # too long
        self.assertFalse(t.is_backchannel(t.Segment(0, 0.8, "Mm-hmm, I see.", "others")))

    def test_backchannel_inline_keeps_the_run_whole(self):
        segs, dropped = t.apply_backchannels(self.bc_case(), "inline")
        self.assertEqual(dropped, [])
        turns = t.merge_turns(segs)
        self.assertEqual([(x.speaker, x.start) for x in turns], [("me", 0), ("others", 30)])
        self.assertIn("_(mm-hmm)_", turns[0].text)
        self.assertEqual(self.bc_case()[1].text, "Mm-hmm.")  # input not mutated

    def test_backchannel_drop_reports_and_keep_changes_nothing(self):
        segs, dropped = t.apply_backchannels(self.bc_case(), "drop")
        self.assertEqual([(s.text, why) for s, why in dropped], [("Mm-hmm.", "backchannel")])
        self.assertEqual(len(segs), 3)
        self.assertEqual([x.speaker for x in t.merge_turns(segs)], ["me", "others"])
        kept, none = t.apply_backchannels(self.bc_case(), "keep")
        self.assertEqual((len(kept), none), (4, []))
        self.assertEqual([x.speaker for x in t.merge_turns(kept)], ["me", "others", "me", "others"])

    def test_own_filler_and_orphan_filler_are_not_folded(self):
        own = [t.Segment(0, 3, "Ну, значит", "me"), t.Segment(3.2, 3.8, "ммм", "me"), t.Segment(4, 7, "посмотрим", "me")]
        segs, dropped = t.apply_backchannels(own, "drop")
        self.assertEqual((len(segs), dropped), (3, []))
        orphan = [t.Segment(100, 100.6, "Ага", "others"), t.Segment(0, 5, "текст", "me")]
        segs, _ = t.apply_backchannels(orphan, "inline")        # the host's turn ended 95 s earlier
        self.assertEqual(len(segs), 2)
        self.assertNotIn("_(", segs[0].text + segs[1].text)

    def test_markdown(self):
        turns = [t.Segment(9, 12, "Привет", "me"), t.Segment(3700, 3705, "поздно", "others")]
        md = t.render_markdown(turns, "R0004", "2026-10-15", 3800, "ru", {"me": "Я", "others": "Остальные"})
        self.assertIn("**[00:09] Я:** Привет", md)
        self.assertIn("**[1:01:40] Остальные:** поздно", md)
        self.assertTrue(md.startswith("---\ntitle: Запись R0004"))

    def test_time_format(self):
        self.assertEqual(t.fmt_time(65), "01:05")
        self.assertEqual(t.fmt_time(3661), "1:01:01")


class Sessions(unittest.TestCase):
    def test_pair_from_name_and_wav_path(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            for n in ("R0004ME.WAV", "R0004OT.WAV"):
                (d / n).write_bytes(b"x" * 1000)
            me, ot, name = t.find_pair("R0004", d)
            self.assertEqual((me.name, ot.name, name), ("R0004ME.WAV", "R0004OT.WAV", "R0004"))
            me, ot, name = t.find_pair(str(d / "R0004OT.WAV"), None)
            self.assertEqual((me.name, ot.name, name), ("R0004ME.WAV", "R0004OT.WAV", "R0004"))
            self.assertEqual(t.find_pair(None, d)[2], "R0004")

    def test_dictation_session_has_no_others_file(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "R0005ME.WAV").write_bytes(b"x" * 1000)
            me, ot, name = t.find_pair("R0005", d)
            self.assertEqual((me.name, ot, name), ("R0005ME.WAV", None, "R0005"))
            me, ot, name = t.find_pair(str(d / "R0005ME.WAV"), None)
            self.assertEqual((me.name, ot, name), ("R0005ME.WAV", None, "R0005"))
            self.assertEqual(t.find_pair(None, d)[1], None)

    def test_note_date_comes_from_the_device_clock(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "R0006ME.WAV").write_bytes(b"x" * 1000)
            (d / "R0006.TXT").write_text(
                "rate=48000\nstart=2026-11-11T14:30:12\nstart_unix=1762871412\n"
                "clock_source=card\nclock_err_s=-1\n", encoding="utf-8")
            meta = t.session_meta(t.find_pair("R0006", d)[0])
            self.assertEqual(t.session_date(meta), "2026-11-11")
            self.assertIn("card", t.clock_note(meta))

    def test_undated_or_missing_txt_leaves_the_date_to_the_caller(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "R0007ME.WAV").write_bytes(b"x" * 1000)
            me = t.find_pair("R0007", d)[0]
            self.assertIsNone(t.session_date(t.session_meta(me)))            # no .TXT at all
            self.assertIsNone(t.clock_note(t.session_meta(me)))
            (d / "R0007.TXT").write_text("start=--\nstart_unix=0\nclock_err_s=-1\n", encoding="utf-8")
            meta = t.session_meta(me)                                        # the clock was never set
            self.assertIsNone(t.session_date(meta))
            self.assertIsNone(t.clock_note(meta))


class Confidence(unittest.TestCase):
    def test_confidence_is_the_mean_token_probability_without_special_tokens(self):
        item = {"tokens": [{"text": "[_BEG_]", "p": 0.1}, {"text": " А", "p": 0.5}, {"text": "га", "p": 1.0},
                           {"text": "[_TT_95]", "p": 0.0}]}
        self.assertAlmostEqual(t.segment_confidence(item), 0.75)
        self.assertEqual(t.segment_confidence({}), 1.0)                  # no tokens: unknown, not low

    def test_parse_carries_confidence_and_language_and_keeps_artifacts_for_the_filter(self):
        data = {"transcription": [{"offsets": {"from": 0, "to": 800}, "text": " Mm-hmm.",
                                   "tokens": [{"text": " Mm", "p": 0.4}, {"text": "-hmm", "p": 0.6}]}],
                "result": {"language": "en"}}
        segs, lang = t.parse_whisper_cpp_json(data, "others")
        self.assertEqual((lang, segs[0].lang), ("en", "en"))
        self.assertAlmostEqual(segs[0].conf, 0.5)


class ArtifactFilter(unittest.TestCase):
    def seg(self, text, dur=1.0, conf=1.0, start=0.0):
        return t.Segment(start, start + dur, text, "others", conf=conf)

    def test_artifacts_and_foreign_greetings_are_dropped_when_short(self):
        for text in ("Gracias.", "Danke.", "I don't know.", "We'll be right back."):
            self.assertEqual(t.drop_reason(self.seg(text), "ru", 0.45), "hallucination", text)
        self.assertIsNone(t.drop_reason(self.seg("Thank you.", dur=6.0), "ru", 0.45))   # long: keep
        # listening sounds are no longer hallucinations: the backchannel policy decides (see Merging)
        self.assertIsNone(t.drop_reason(self.seg("Mm-hmm."), "ru", 0.45))

    def test_subtitle_credits_are_dropped_even_when_whisper_is_confident(self):
        for text in ("Субтитры создавал DimaTorzok", "Субтитры сделал DimaTorzok",
                     "Редактор субтитров А.Семкин Корректор А.Егорова", "Subtitles by the Amara.org community"):
            self.assertEqual(t.drop_reason(self.seg(text, dur=3.0, conf=0.95), "ru", 0.3), "subtitle-credit", text)
        self.assertEqual(t.drop_reason(self.seg("КОНЕЦ"), "ru", 0.3), "hallucination")

    def test_a_real_sentence_about_subtitles_is_kept(self):
        text = "Я включил субтитры на телевизоре, потому что он смотрит ужастики и плохо слышно диалоги"
        self.assertIsNone(t.drop_reason(self.seg(text, dur=7.0, conf=0.9), "ru", 0.3))
        self.assertIsNone(t.drop_reason(self.seg("Нужен корректор текста", dur=3.0, conf=0.9), "ru", 0.3))

    def test_russian_backchannel_is_not_an_artifact(self):
        self.assertIsNone(t.drop_reason(self.seg("Ага."), "ru", 0.45))
        self.assertIsNone(t.drop_reason(self.seg("Угу, понятно."), "ru", 0.45))

    def test_low_confidence_only_matters_for_short_segments(self):
        self.assertEqual(t.drop_reason(self.seg("что-то", conf=0.2), "ru", 0.45), "low-confidence")
        self.assertIsNone(t.drop_reason(self.seg("что-то", dur=10.0, conf=0.2), "ru", 0.45))
        self.assertIsNone(t.drop_reason(self.seg("что-то", conf=0.9), "ru", 0.45))

    def test_foreign_script_short_unsure_is_dropped_sure_is_kept(self):
        self.assertEqual(t.drop_reason(self.seg("Kort minuut", conf=0.6), "ru", 0.45), "foreign-script")
        self.assertIsNone(t.drop_reason(self.seg("Nie, no", conf=0.9), "ru", 0.45))   # confident Polish stays
        self.assertEqual(t.drop_reason(self.seg("ん", conf=0.6), "en", 0.45), "foreign-script")
        self.assertIsNone(t.drop_reason(self.seg("Kort minuut", conf=0.6), "en", 0.45))
        self.assertIsNone(t.drop_reason(self.seg("Kort minuut", conf=0.6), "", 0.45))  # unknown language

    def test_filter_reports_what_it_dropped_and_collapses_repeats(self):
        segs = [self.seg("Ага.", start=0.0), self.seg("Ага.", start=1.1), self.seg("Gracias.", start=5.0),
                self.seg("Да, конечно.", dur=2.0, start=8.0)]
        kept, dropped = t.filter_segments(segs, "ru", 0.45)
        self.assertEqual([s.text for s in kept], ["Ага.", "Да, конечно."])
        self.assertEqual([(s.text, why) for s, why in dropped], [("Ага.", "repeat"), ("Gracias.", "hallucination")])


class LanguageFix(unittest.TestCase):
    def test_short_minority_pieces_are_redone_in_the_dominant_language(self):
        langs = ["ru", "en", "ru", "pl", "en"]
        chars = [400, 8, 300, 40, 300]
        secs = [20.0, 1.0, 15.0, 3.0, 20.0]
        dominant, redo = t.pick_lang_fixes(langs, chars, secs)
        self.assertEqual((dominant, redo), ("ru", [1, 3]))                # the 20 s English piece is left alone

    def test_a_genuinely_mixed_stream_is_not_forced(self):
        dominant, redo = t.pick_lang_fixes(["ru", "pl", "ru", "pl"], [100, 100, 100, 100], [2.0] * 4)
        self.assertEqual(redo, [])

    def test_no_text_no_language(self):
        self.assertEqual(t.pick_lang_fixes(["", ""], [0, 0], [1.0, 1.0]), ("", []))


class Tail(unittest.TestCase):
    def turn(self, start, text):
        return t.Segment(start, start + 3.0, text, "me")

    def test_sparse_end_is_split_off_after_a_pause(self):
        body = [self.turn(i * 4.0, "слово " * 8) for i in range(150)]           # 10 min of dense talk
        closing = [self.turn(600.0, "до встречи")]
        tail = [self.turn(640.0, "шум"), self.turn(900.0, "обрывок")]
        b, tl = t.split_tail(body + closing + tail, duration=1000.0)
        self.assertEqual(len(b), 151)                                           # the goodbye stays in the body
        self.assertEqual([x.text for x in tl], ["шум", "обрывок"])

    def test_dense_recording_has_no_tail(self):
        turns = [self.turn(i * 4.0, "слово " * 8) for i in range(250)]
        b, tl = t.split_tail(turns, duration=1000.0)
        self.assertEqual((len(b), tl), (250, []))

    def test_tail_never_starts_in_the_first_part_of_the_recording(self):
        turns = [self.turn(10.0, "очень редкая речь"), self.turn(500.0, "и ещё")]
        b, tl = t.split_tail(turns, duration=1000.0)
        self.assertEqual(tl, [])

    def test_markdown_puts_the_tail_under_its_own_heading(self):
        turns = [t.Segment(1.0, 2.0, "привет", "me")]
        tail = [t.Segment(700.0, 701.0, "шум", "me")]
        md = t.render_markdown(turns, "R1", "2026-01-01", 800.0, "ru", {"me": "Я", "others": "О"}, tail)
        self.assertIn("tail_from: 11:40", md)
        self.assertLess(md.index("привет"), md.index("## Хвост"))
        self.assertGreater(md.index("шум"), md.index("## Хвост"))
        self.assertNotIn("tail_from", t.render_markdown(turns, "R1", "2026-01-01", 800.0, "ru", {"me": "Я"}))


class BleedGate(unittest.TestCase):
    def seg(self, start, dur, text, speaker="me"):
        return t.Segment(start, start + dur, text, speaker)

    def test_region_db_is_the_mean_of_the_frames(self):
        levels = [-20.0] * 10 + [-60.0] * 10
        self.assertEqual(t.region_db(levels, [(0.0, 1.0), (1.0, 2.0)]), [-20.0, -60.0])

    def test_text_containment_finds_an_echo_inside_a_longer_segment(self):
        said = "Да, слышно, я наушники включил Давай начнем с отчета за прошлую неделю"
        self.assertGreaterEqual(t.text_containment(said, "Давай начнём с отчёта за прошлую неделю"), 0.9)
        self.assertLess(t.text_containment(said, "Совсем другое предложение здесь"), 0.3)
        self.assertEqual(t.text_containment("", "что-то"), 0.0)

    def test_quiet_microphone_speech_inside_the_host_turn_is_dropped(self):
        me = [self.seg(1.0, 3.0, "мои слова"), self.seg(10.0, 3.0, "чужие слова")]
        ot = [self.seg(10.0, 3.0, "совершенно другой текст", "others")]
        kept, dropped = t.bleed_filter(me, ot, [(1.0, 4.0), (10.0, 13.0)], [-18.0, -35.0], [(10.0, 13.0)])
        self.assertEqual([s.text for s in kept], ["мои слова"])
        self.assertEqual([(s.text, why) for s, why in dropped], [("чужие слова", "bleed-level")])

    def test_echoed_words_are_dropped_even_at_a_normal_level(self):
        me = [self.seg(10.0, 3.0, "да слышно я наушники включил давай начнем с отчета")]
        ot = [self.seg(10.0, 3.0, "Давай начнем с отчета", "others")]
        kept, dropped = t.bleed_filter(me, ot, [(10.0, 13.0)], [-18.0], [(10.0, 13.0)])
        self.assertEqual(kept, [])
        self.assertEqual(dropped[0][1], "bleed-duplicate")

    def test_a_real_overlap_with_different_words_is_kept(self):
        me = [self.seg(10.0, 3.0, "я в это время говорил совсем другое")]
        ot = [self.seg(10.0, 3.0, "Давай начнем с отчета", "others")]
        kept, dropped = t.bleed_filter(me, ot, [(10.0, 13.0)], [-18.0], [(10.0, 13.0)])
        self.assertEqual(len(kept), 1)
        self.assertEqual(dropped, [])

    def test_microphone_speech_while_the_host_is_silent_is_never_touched(self):
        me = [self.seg(1.0, 3.0, "мои слова", "me")]
        ot = [self.seg(10.0, 3.0, "чужие слова", "others")]
        kept, dropped = t.bleed_filter(me, ot, [(1.0, 4.0)], [-60.0], [(10.0, 13.0)])
        self.assertEqual(len(kept), 1)
        self.assertEqual(dropped, [])

    def test_a_dictation_session_has_no_others_and_no_gate(self):
        self.assertEqual(t.bleed_filter([self.seg(1.0, 2.0, "текст")], [], [(1.0, 3.0)], [-30.0], []),
                         ([self.seg(1.0, 2.0, "текст")], []))

    def test_the_segment_level_not_the_region_hides_quiet_bleed(self):
        levels = [-60.0] * 300
        for i in range(10, 40):
            levels[i] = -18.0                      # own speech 1.0-4.0 s
        for i in range(100, 130):
            levels[i] = -45.0                      # the echo, 10.0-13.0 s
        me = [self.seg(1.0, 3.0, "мои слова"), self.seg(10.0, 3.0, "тихий отзвук")]
        ot = [self.seg(10.0, 3.0, "совершенно другой текст", "others")]
        regions = [(0.5, 13.1)]                    # one region: own speech and echo merged
        kept_without, _ = t.bleed_filter(me, ot, regions, [-20.0], [(10.0, 13.0)])
        self.assertEqual(len(kept_without), 2)     # the merged region hides it
        kept, dropped = t.bleed_filter(me, ot, regions, [-20.0], [(10.0, 13.0)], me_levels=levels)
        self.assertEqual([s.text for s in kept], ["мои слова"])
        self.assertEqual(dropped[0][1], "bleed-level")

    def test_speech_decoded_on_bare_noise_while_the_host_talks_is_dropped(self):
        me = [self.seg(10.0, 3.0, "invented english line")]
        ot = [self.seg(10.0, 3.0, "Давай начнем с отчета", "others")]
        kept, dropped = t.bleed_filter(me, ot, [(10.0, 13.0)], [-59.0], [(10.0, 13.0)],
                                       me_levels=[-60.0] * 300)
        self.assertEqual(kept, [])
        self.assertEqual(dropped[0][1], "bleed-floor")


if __name__ == "__main__":
    unittest.main()


class SessionHealth(unittest.TestCase):
    def pairs(self, text):
        return [tuple(x.strip() for x in line.partition("=")[::2]) for line in text.strip().splitlines() if "=" in line]

    def test_clean_session_has_no_warning(self):
        p = self.pairs("rate=48000\nstop_reason=normal\ndropped_audible=0\ndrop_events_me=1\ndrop_me=1000,480,0")
        self.assertEqual(t.session_health(p), {})
        self.assertEqual(t.session_health([]), {})

    def test_audible_loss_is_reported_with_where_and_silent_loss_is_not(self):
        p = self.pairs("rate=48000\nstop_reason=normal\ndropped_audible=72000\n"
                       "drop_events_me=2\ndrop_me=2880000,48000,900\ndrop_me=9999,480,0\n"
                       "drop_events_others=1\ndrop_others=48000,24000,300")
        h = t.session_health(p)
        self.assertEqual(h["lost_s"], 1.5)
        self.assertEqual([(e["stream"], e["at_s"], e["lost_s"]) for e in h["events"]],
                         [("me", 60.0, 1.0), ("others", 1.0, 0.5)])
        self.assertEqual(t.health_warnings(h), ["warning: 1.5 s of audio lost (me 1 s at 01:00, others 0.5 s at 00:01)"])

    def test_early_stop_is_reported_and_old_firmware_falls_back_to_events(self):
        h = t.session_health(self.pairs("rate=48000\nstop_reason=sd_full\ndrop_me=0,96000,500"))
        self.assertEqual((h["lost_s"], h["stop_reason"]), (2.0, "sd_full"))
        self.assertEqual(len(t.health_warnings(h)), 2)
        only_stop = t.session_health(self.pairs("stop_reason=battery"))
        self.assertEqual(t.health_warnings(only_stop), ["warning: recording stopped early (battery)"])

    def test_repeated_keys_survive_in_read_txt_but_meta_keeps_the_first(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "R0001.TXT").write_text("drop_me=1,2,3\ndrop_me=4,5,6\nstart=2026-12-01T10:00:00\n")
            me = Path(td) / "R0001ME.WAV"
            self.assertEqual([v for k, v in t.read_txt(me) if k == "drop_me"], ["1,2,3", "4,5,6"])
            self.assertEqual(t.session_meta(me)["drop_me"], "1,2,3")

    def test_header_carries_the_warnings(self):
        md = t.render_markdown([], "R1", "2026-01-01", 60.0, "ru", {"me": "Я"}, None, ["warning: 2 s of audio lost"])
        self.assertIn("source: R1\nwarning: 2 s of audio lost\ntags:", md)


class Stitching(unittest.TestCase):
    group = [(10.0, 14.0), (30.0, 32.0), (100.0, 105.0)]

    def test_table_and_map_back_are_exact_inside_pieces(self):
        table = t.group_table(self.group, gap_s=0.08)
        self.assertEqual([round(x[0], 2) for x in table], [0.0, 4.08, 6.16])
        self.assertAlmostEqual(t.map_back(0.0, table), 10.0)
        self.assertAlmostEqual(t.map_back(3.0, table), 13.0)
        self.assertAlmostEqual(t.map_back(4.5, table), 30.42)
        self.assertAlmostEqual(t.map_back(8.0, table), 101.84)
        self.assertAlmostEqual(t.map_back(99.0, table), 105.0)      # past the end: the end of the last piece

    def test_time_in_a_gap_goes_to_the_next_piece_for_a_start_and_the_previous_for_an_end(self):
        table = t.group_table(self.group, gap_s=0.08)
        self.assertAlmostEqual(t.map_back(4.04, table, "next"), 30.0)
        self.assertAlmostEqual(t.map_back(4.04, table, "prev"), 14.0)

    def test_segment_inside_one_piece_keeps_its_text_and_gets_real_times(self):
        table = t.group_table(self.group)
        out = t.place_segment(t.Segment(4.2, 5.8, "второй кусок", "me", conf=0.8, lang="ru"), table)
        self.assertEqual([(round(x.start, 1), round(x.end, 1), x.text, x.conf) for x in out],
                         [(30.1, 31.7, "второй кусок", 0.8)])

    def test_segment_across_pieces_is_split_where_the_recording_has_a_pause(self):
        table = t.group_table(self.group)
        # stitched 2.0 .. 5.0: the last 2 s of piece 1 and the first 0.9 s of piece 2
        seg = t.Segment(2.0, 5.0, "Привет, как дела? Я нормально, спасибо.", "others", conf=0.9, lang="ru")
        out = t.place_segment(seg, table)
        self.assertEqual(len(out), 2)
        self.assertEqual(" ".join(x.text for x in out), seg.text)                # nothing lost
        self.assertEqual(out[0].text, "Привет, как дела?")                        # cut moved to the sentence end
        self.assertAlmostEqual(out[0].start, 12.0)
        self.assertAlmostEqual(out[0].end, 14.0)
        self.assertAlmostEqual(out[1].start, 30.0)
        self.assertLess(out[0].end, out[1].start)                                 # the pause is back
        self.assertEqual((out[1].conf, out[1].lang), (0.9, "ru"))

    def test_split_never_produces_empty_text(self):
        three = t.split_by_weights(t.Segment(0, 5, "один два три", "me"), [(0, 1), (10, 14), (20, 21)])
        self.assertEqual([x.text for x in three], ["один", "два", "три"])      # as many words as pieces
        fewer = t.split_by_weights(t.Segment(0, 5, "один два", "me"), [(0, 1), (10, 14), (20, 21)])
        self.assertEqual([x.text for x in fewer], ["один два"])                # too few words to cut: kept whole
        self.assertEqual((fewer[0].start, fewer[0].end), (0, 21))

    def test_groups_are_one_piece_each_without_packing(self):
        levels = [-40.0] * 2000
        g = t.build_chunk_groups([(1.0, 3.0), (10.0, 12.0)], levels)
        self.assertEqual(g, [[(1.0, 3.0)], [(10.0, 12.0)]])
        g = t.build_chunk_groups([(1.0, 3.0), (10.0, 12.0)], levels, pack_speech_s=25.0)
        self.assertEqual(g, [[(1.0, 3.0), (10.0, 12.0)]])
