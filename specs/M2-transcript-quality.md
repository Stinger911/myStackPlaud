# M2. Transcript quality and speed

Status: draft, 2026-10-16
Companion: `M2-proposals.md` (2026-11-10) — how to get from here to the requirements below, with the evidence that changed the plan (R0007 bleed is invention, not echo).

## Goal
A usable speaker-labelled transcript within about half the meeting length after the card is read, with no isolated fake lines, for Russian, Polish, English and mixed speech.

## Evidence (why)
R0007 (32 min): 197 turns, 30 min 39 s wall time (338 s CPU user, 19% CPU, so mostly waiting on a single whisper run), 318 ME and 274 OT speech regions. "Я" contains isolated English lines ("Thank you.", "Fire!", "I'm going to go.") that were not said. PL/EN/mixed speech was never tested.

R0016 (28.5 min, 61 turns, about 9 min wall time; 5 min of a Russian call, then the host played an English video for the rest): speech recognition itself is good, but five problems were observed.
1. **Garbage in "Я" while OT is loud.** In the video part ME holds only room noise and bleed, and Whisper invents lines in other languages and fillers: a Korean sentence, "Thank you.", "All right.", "Yeah.", "I don't know." (same class as R0007; see R2.1, R2.2).
2. **Fake short lines in "Остальные" inside a Russian call:** "Yeah.", "I don't know.", "Right.", "Mm-hmm." and the typical "Ну да, это субтитры." (subtitle-credit hallucination) from quiet spans that passed the VAD (R2.2, language-aware filter).
3. **Huge turns.** After 05:44 the OT speech is merged into blocks several minutes long (about 3 000 words in one turn), unreadable and hard to search (R2.7).
4. **Header language.** `language: en` for a recording that starts with 5 min of Russian; a single value is wrong for mixed content (R2.4, R2.8).
5. **Note date.** The device has no clock, so the note carries the processing date, not the recording date (R2.9).

R0017 (62.5 min two-way Russian call, 0 dropped samples; 633 turns: 294 "Я", 339 "Остальные"; 2 536 s of ME speech, 1 972 s of OT speech; wall time not measured, roughly 30 min judging by file times, i.e. about 0.5x real time, which would just meet R2.3): a normal dialogue reads well, no huge turns (longest line about 1 100 characters, so problem 3 of R0016 needs long monologues), header `language: ru` is right. Remaining problems, all in the short lines (157 of 633 turns are Latin-script only, up to about 40 characters):
6. **Foreign-language fillers in "Остальные":** "Gracias.", "Merci.", "Ich meine, das ist gut.", "Aha, schon wieder.", "Ja.", plus the Whisper marker "laughter laughter" and English guesses ("I don't know what this is."). A Russian-only session should not contain them; the language-aware filter of R2.2 (restrict to the session's languages) covers it.
7. **Invented lines in "Я" again:** "I'm going to go." twice (43:46, 58:56; same text as in R0007), "Thank you." (57:09), "Ah ah, non mais..." (49:31) (R2.1, R2.2).
8. **Backchannels.** "Mm-hmm." / "Mm-hm, mm-hm." appear in "Остальные" about every 10-30 s from the first minute. Some may be genuine listening sounds, some hallucinated on breath or noise; the 100 ms level frames cannot tell. Policy to decide: drop pure backchannels (default) or keep them behind an option (R2.2).

## Requirements
1. **R2.1 Bleed gate.** A ME region is dropped or merged when the OT stream is loud in the same span and the ME level is below a margin over the ME noise floor (microphone picking up speakers). Margin and window are CLI options with defaults tuned on R0007.
2. **R2.2 Hallucination filter.** Extend the short-phrase filter and make it language-aware; add per-stream VAD threshold (`--vad-threshold-me`, `--vad-threshold-others`). Filtered lines go to `Rnnnn.json` with a `filtered: true` flag instead of being lost (so tuning is auditable).
3. **R2.3 Speed.** Target full transcription of a 32-min recording in under 15 min on the author's Mac. Measures, by evidence: several `whisper-cli` processes in parallel (threads split), skipping long non-speech spans, merging pieces to fill the 28 s window, a smaller model for ME. Print per-stage timing.
4. **R2.4 Languages.** Recording samples of 1-2 min each in Polish, English and mixed RU/PL/EN are added as fixtures (outside git if large; a small script generates them from real WAV and a manifest with expected key phrases). Language is chosen per piece; mixed pieces are not forced into one language. Report the language of each turn in `.json`.
5. **R2.5 Model comparison.** On the same fixtures compare `large-v3-turbo q5_0` against at least one other local model (candidate: an audio-capable Gemma, to be verified available); record word error on key phrases and time in `specs/results/`. Decision is written back to `myPlaud.md` and `INTENT.md` open questions.
6. **R2.6 Drop-aware timing.** Sessions with drops from M1 old format (no zero-fill) are flagged in the Markdown header (`warning: N s lost`).
7. **R2.7 Turn length.** A continuous speech run of one speaker is split into turns of at most about 60 s or 150 words, at the longest pause or sentence end inside the limit; each turn keeps its own timestamp. Limit is a CLI option.
8. **R2.8 Header language.** The note header lists the languages found (`language: ru, en`) with their share of speech time, not the language of one piece. Single-language notes keep one value.
9. **R2.9 Recording date.** The note date is taken from, in order: `--date`, a `date=` line in `Rnnnn.TXT` (once the device or desktop app writes one), the WAV file's modification time when it is plausible (after 2020), then the processing date. The header says which source was used.

## Acceptance tests
- A1: R0007: no turn in "Я" shorter than 1.5 s whose text is a known filler; manual spot check of 20 random turns finds no invented text.
- A2: R0007 total time < 15 min.
- A3: PL, EN and mixed fixtures: all key phrases present; language per turn correct for >= 90% of turns.
- A4: unit tests cover bleed gate, filter flags and the new options; all tests pass.
- A5: R0016: no line in "Я" after 05:44 (the host plays a video, ME has no speech), no "Ну да, это субтитры." or isolated English filler in "Остальные" during the Russian part, no turn longer than the R2.7 limit, header lists `ru, en`.
- A6: R0017: no line made only of Latin-script words in a session whose detected languages are Russian only, except an allow-listed set; "I'm going to go.", "Thank you." and "Ah ah, non mais..." are gone from "Я"; the backchannel policy is implemented and covered by a unit test; transcription time is printed and below 0.5x real time (31 min for this recording).

## Out of scope
Summaries (M3). Diarization within one stream was out of scope here; it is now done in `stt/diarize.py` (several remote participants in "others", several people in a microphone-only session).

## Open questions
- Is an audio-capable Gemma runnable locally on this Mac with acceptable speed?
- Is there a second remote participant case (several "others" in one stream) that needs diarization later?
