# M2. Proposals: transcript quality and speed

Status: proposal, 2026-11-10
Companion to `M2-transcript-quality.md`: requirements are referenced by number (R2.1 ... R2.9), never restated. Each proposal below says which requirement and which acceptance test it serves.

## How this was produced

Read: `stt/transcribe.py` (436 lines, as of `2a2bd6f`), `stt/tests/test_transcribe.py`, `M2-transcript-quality.md`, `PLAN.md`, `INTENT.md`, `firmware/README.md` (the `.TXT` fields).
Measured: the only transcript artifact still on this Mac, `~/Library/Mobile Documents/com~apple~CloudDocs/myPlaud/R0007.json` (plus its `.md`); `whisper-cli --help` and the flags it actually forwards (`examples/cli/cli.cpp@v1.9.5`), the no-speech rule in `src/whisper.cpp@v1.9.5`; `ffmpeg` filter set; the unit suite (`python3 -m unittest discover -s stt/tests` — 17 tests, pass).

Environment the numbers refer to: Apple M3, 8 cores (4P+4E), macOS 27.0.1, whisper.cpp 1.9.5 (brew), ffmpeg 9.0.2, models `large-v3-turbo-q5_0` and `silero-v5.1.2`.

Known gap: the R0016 and R0017 sessions (WAV and output) are not on this Mac — the card is not mounted and iCloud holds only R0007. Everything quantitative below is therefore from R0007, whose microphone stream is bleed-heavy (see P5). R0016 is the best negative test available (5 min of Russian call, then an English video with no one speaking into the microphone) and should be copied back before tuning starts.

### State on disk, 2026-11-10 13:37 (uncommitted)

`stt/transcribe.py` changed in the working tree while this document was being written (436 -> 608 lines; `stt/tests` 17 -> 31 tests; suite passes). Already present there, in the terms of this document:

- `segment_confidence`, `--min-conf` — P6 layer 1;
- `drop_reason`, `filter_segments`, `script_mismatch`, `--keep-artifacts` — P6 layers 2-5;
- `pick_lang_fixes`, `--no-lang-fix` — P7 phase 2;
- `-ojf` — P3;
- `split_tail`, `--no-tail` — an idea this document did not have: a sparse end of the recording (below 15 words per minute for at least 2 min, starting after 60 % of the duration) is moved under its own heading instead of passing for part of the conversation. Nothing is deleted, so it is compatible with the audit rule of P2.

Still absent from the working tree: the bleed gate (P5), the turn-length cap (P8), parallel decode and the chunk cache (P9), `evaluate.py` and `--explain` (P1, P2), `.TXT` parsing and the date source (P11), language shares in the header (P7 phase 1), per-stage timings, and any use of `-bs`, `-lpt`, `-nf` or `--prompt` (P3).

## Evidence from R0007 that changes the plan

| Observation | Number |
|---|---|
| Turns | 197 (69 "Я", 128 "Остальные") |
| Turn length | mean 8.8 s, median 4.2 s, p90 20.9 s, **max 130.8 s / 244 words** |
| Latin-only turns | 45 |
| "Я" turns with "others" speaking at the same time (>= 30 % overlap) | **41 of 69 (228 s of 330 s of "Я" speech)** |
| Same pairs, textual similarity | < 0.45 — the words do **not** match the OT stream |
| Surviving fabricated lines in "Я" | `"We'll be right back."` 0.3 s x3, `"God bless you."` 0.5 s, `"BAM!"` 0.7 s, `"I'm going to go."` 0.7 s **and 2.8 s**, `"I don't know what you're going to do."` (repeated to 24.6 s) |

Two conclusions the spec does not yet state:

1. **Bleed is not an echo, it is invention.** Because the "Я" text does not match the OT text, subtracting the OT stream from the microphone stream will not help. The right tool is a gate plus a confidence filter (P5, P6).
2. **The turn problem is not only R0016's.** R0007 has a 130.8 s / 244-word turn with the current 2 s merge gap and no length cap (R2.7 is unimplemented, not merely untuned).

## P0. Measure before tuning

### P1. Evaluation harness and fixtures — `stt/evaluate.py`, `specs/results/`

Serves: R2.3, R2.4, R2.5, R2.7; makes A1-A6 checkable. Nothing in M2 can currently be decided by data: there is no reference text, no fixture, no scoreboard, and each tuning attempt costs a full 30-minute transcription.

- Fixtures: 60-120 s clips cut from real sessions, each with a hand-corrected reference text. Start with four: RU dialogue, RU with an English video (R0016), PL, mixed RU/PL/EN. Store the generator script and a small manifest (`fixtures.json`: clip path, source session, time span, languages, reference text, key phrases) in git; keep the WAVs out of git.
- Metrics per run, written to `specs/results/<date>-<label>.json`: CER and WER on the reference spans, number of lines inside spans known to be silent (R0016 after 05:44 — binary, free to check), Latin-only lines in an RU-only session, turn length p90/max, wall time and RTF (wall / audio seconds), per-stage timings.
- A `--compare` mode that takes two result files and prints the turn-level diff, so a flag or model change is judged by what changed, not by re-reading a note.

Acceptance: `python3 stt/evaluate.py --label baseline` writes one result file; two baselines on the same fixture differ only in timing.

**Status 2026-11-11: implemented.** `stt/evaluate.py`, `stt/fixtures.json`, `stt/tests/test_evaluate.py` (16 tests), results in `specs/results/`. First baseline on M3, 8 cores, load 3.96:

| fixture | WER | CER | silent-span lines | turns | RTF | verdict |
|---|---|---|---|---|---|---|
| `syn-ru-call` (30 s RU, host stream bleeding into the mic at -16 dB) | 0.425 | 0.417 | 1 | 7 | 0.65 | FAIL (wer, cer, silent) |
| `syn-pl-short` (16 s PL, clean streams) | 0.000 | 0.000 | 0 | 4 | 1.44 | PASS |

Per stream on the RU fixture: "me" WER 0.739 (17 of 23 words wrong), "others" 0.000 — the microphone stream carries the host's sentences verbatim, which is exactly the failure P5 targets and which nothing in the pipeline currently removes. `syn-pl-short` is clean, so the harness is not inflating error rates.

The harness immediately paid for itself: it caught a bug in its own bleed mixer (the host stream was mixed in at the default -18 dB even for fixtures without `bleed_db`, so the PL fixture first read WER 0.478), and it produced the cost breakdown that changes P9 (below).

### P2. `--explain`: every decision in `Rnnnn.json`

Serves: R2.2 (auditability), R2.7, and the tuning loop. Today the pipeline prints three counters and discards the reasoning. Record per stream: frame threshold and its inputs, each speech region, each chunk, each raw ASR segment with its confidence, and the verdict for each segment (`kept`, `dropped: hallucination-phrase`, `dropped: low-confidence`, `dropped: outside-speech`, `dropped: bleed`, `dropped: foreign-script`) with its reason values. Also record dropped segments for R2.6 sessions.

Acceptance: for any session the note can be reconstructed from the JSON plus the recorded decisions; no line appears in the note without a corresponding `kept` entry.

## P3. Flags that whisper.cpp already offers and the pipeline does not use

Verified against `whisper-cli --help` (1.9.5) and `examples/cli/cli.cpp` in that tag.

| Flag | Now | Proposal | Why |
|---|---|---|---|
| `-ojf` | `-oj` | full JSON | per-token `p` exists only in full JSON (`cli.cpp:792`); P6 needs it |
| `-bs` / `-bo` | unset, so beam 5 | `-bs 1` (greedy) | the strategy becomes beam search whenever `beam_size > 1`; greedy is the biggest single speed lever. Measure the CER cost on P1 fixtures before adopting |
| `-lpt` | -1.0 | -0.5 ... -0.8 | whisper.cpp calls a segment no-speech only when `no_speech_prob > -nth` **and** `avg_logprobs < -lpt` (`whisper.cpp:7780`). Raising `-nth` alone is a no-op, and `-lpt` is the only usable knob |
| `-et` | 2.4 | try 2.2-2.6 | controls when the decoder declares failure and retries at a higher temperature; interacts with `-nf` |
| `-nf` | off | try on | removes temperature-fallback repetition loops ("I don't know what you're going to do." repeated to 24.6 s is that failure mode) |
| `--prompt` | none | per-session glossary | `-mc 0` correctly kills the rolling context, but that also removes vocabulary bias, which is why names, product codes and terms come out garbled. A glossary as initial prompt restores it without the contamination |
| `--carry-initial-prompt` | off | with the glossary | keeps the bias for every chunk instead of only the first |
| `-sow` + `-ml` | off | with P8 | split on word, so turn splitting never cuts mid-word |
| `-sns` | on | keep | already correct |
| `--suppress-regex` | unused | optional | token-level suppression of chronic junk ("субтитр", "подписывайтесь"); weaker than P6, so only if a pattern survives |

Note on `-vt`: the CLI default is 0.50, the pipeline passes 0.15. Both are defensible, but the value is currently untested against either — P1 should sweep it (0.10/0.15/0.25/0.50) with the level gate in place.

## P4. One VAD, one segmentation

Serves: R2.2, A4; reduces the paths where a word can be lost.

Today a single stream passes through two gates with different criteria: 100 ms RMS frames, threshold at the 10th percentile + 4 dB (8 dB without the VAD), regions padded 0.3 s and merged at 0.6 s (`transcribe.py:113-142`), pieces of 28 s cut at the quietest frame (`transcribe.py:173`), then Silero inside whisper at `-vt 0.15`, then `keep_voiced` and `clip_to_regions` trim each segment to the RMS regions (`transcribe.py:149-170`).

Problems: the RMS gate is far less sensitive than Silero on soft onsets, so `clip_to_regions` can shave a real onset or coda that Silero accepted; and the same audio is analysed by ffmpeg 1 + N times per stream (`frame_levels`, `prepare_for_asr`, one cut per chunk).

Proposal: prepare the stream once, give whisper the whole prepared file with its own VAD segmenting (`--vad -vm silero -vt <swept> -vmsd 28 -vsd 100 -vspd 250 -vp 30 -vo 0.1`), and keep the RMS levels for exactly two purposes: the bleed gate (P5) and the "outside detected speech" audit in `--explain`. Drop `clip_to_regions` for segments above the coverage threshold; when it is needed, clip to region + pad rather than to the region edge.

Open sub-question: per-chunk files are what make language detection per chunk possible; feeding one file per stream moves detection to once per stream. Decide together with P7 — if P7 pins the language explicitly, per-chunk files lose their only remaining advantage.

## P5. Bleed gate (R2.1)

Serves: R2.1, A1, A5. Highest quality value in this document.

Evidence: 228 of 330 s of "Я" speech in R0007 coincides with OT speech, and the text does not match, so this is not one audio captured twice.

Two signals, because level alone is ambiguous:

1. **Level, with the right reference.** ME frame below (ME noise floor + margin) while OT frame is above its own threshold. Measure the ME noise floor on frames where **OT is silent**, not on the global 10th percentile — in a call where OT speaks half the time the global percentile is contaminated by bleed itself, which is how R0007's "Я" stream could pass a gate tuned on it.
2. **Coherence.** `ffmpeg axcorrelate` exists in this build (no `soxr`, but `axcorrelate` is available). True bleed correlates with the OT stream at a fixed lag; independent overlapping speech does not. Prototype on R0007 06:25-10:36: if the correlation is high there and low in genuine ME-only turns, it is a reliable gate; if it is low, that stretch was probably recorded without headphones and the gate must rest on level alone.
3. **Text overlap (cheap, and measured).** In `syn-ru-call` the bleed produced verbatim duplicates: the same sentence appears in "Я" at 00:00 and in "Остальные" at 00:04, in "Я" at 00:06 and in "Остальные" at 00:09. So a ME turn that overlaps an OT turn in time and whose normalised text is a near-duplicate (token-set similarity above ~0.7, or edit distance under ~20 % of length) is bleed and can be dropped without any audio analysis. This works on true echo and does not help on R0007, where the "Я" text does not match the OT text — so it complements the two signals above rather than replacing them.

Action: mark `bleed: true` and keep the text in `Rnnnn.json`, never in the note. Never silently delete (R2.2 audit rule). Gate off for `mode=mic-only` dictation sessions and behind `--no-bleed-gate`.

Options: margin over the ME noise floor (default proposed 6 dB), window (100 ms frames), and whether a partially bleed-covered segment is split at the boundary or dropped whole (proposal: split, so the user's own words over a loud video survive).

Acceptance: R0016 after 05:44 produces zero lines in "Я"; R0007 loses `"We'll be right back."`, `"God bless you."`, `"BAM!"`, and the 06:25-10:36 English block; ME-only turns of R0007 are unchanged.

**Status 2026-11-11: first version implemented.** `bleed_filter`, `region_db`, `span_db`, `percentile` and `text_containment` in `stt/transcribe.py`; `--no-bleed-gate`, `--bleed-margin` (10 dB), `--bleed-similarity` (0.7); every removed line is in the JSON under `dropped` with reason `bleed-floor`, `bleed-level` or `bleed-duplicate`.

Measured with the P1 harness (fixture `syn-ru-call`, host stream at -16 dB in the microphone):

| | before | after |
|---|---|---|
| WER, "me" stream | 0.739 | 0.000 |
| WER / CER, whole fixture | 0.425 / 0.417 | 0.000 / 0.000 |
| lines inside the silent span | 1 | 0 |

`--compare` shows exactly three changed lines and all three are in "Я" — nothing else moved; `syn-pl-short` stayed at 0.000, so the gate does not touch clean audio.

Design notes from the first version:

- The speaker's own level is a high percentile (p80) of the "me" region levels, not the median: in a stream that is half bleed the median sits between the two, and a median over "regions where the host is silent" is unavailable exactly when the host talks all the time (R0016). Below three clean regions the whole stream is used.
- A segment's level is measured over its own span, not over the surrounding speech region: regions merge the speaker's words with the echo, which hides the quiet part the rule is looking for.
- The floor rule (`bleed-floor`) exists for R0016's invented lines on room noise; the level rule is what fired on the fixture (three segments, all `bleed-level`), and the text rule stays as the second line. The coherence signal (`axcorrelate`) turned out not to be needed for echo and is still untested.
- The level rule only started working once it measured the segment's own span: with the surrounding region (which merges the speaker's words with the echo) nothing was flagged at any margin.
- Real bleed is still unverified: R0007's WAVs are not on the disk. The fixture is echo — same words in both streams — while R0007's "Я" holds invented English that matches nothing, so the floor rule is the half with only unit tests behind it.
- Falsification check: with `--no-bleed-gate` the echo lines come back (the host's sentence appears twice in the note, once in "Я"), with the gate on once, in "Остальные".

## P6. Confidence filter instead of a phrase list (R2.2)

Serves: R2.2, A1, A6. `is_hallucination` (`transcribe.py:199-206`) normalises the whole text and compares it to a set of 13 phrases, only for segments <= `SHORT_SEGMENT_S = 2.0` s. Every miss observed is a near-miss of that design: the 2.8 s `"I'm going to go."` survives on duration alone; `"We'll be right back."`, `"God bless you."`, `"BAM!"`, `"Tchau."`, `"Muito."`, `"Gracias."`, `"Merci."`, `"Ja."`, `"Ну да, это субтитры."` were never in the list.

Layers, in order of strength:

1. **Confidence.** With `-ojf`, each segment carries per-token `p`. Drop a short segment (<= 4 s) whose geometric-mean `p` is below ~0.45 or whose minimum token `p` is below ~0.2. This is the signal Whisper's own no-speech rule is built on, and it catches phrases nobody enumerated. Thresholds to be swept on P1 fixtures, both reported.
2. **Script gate** (A6). If the detected session languages are {ru}, drop turns whose text has no Cyrillic and only Latin words, except an explicit allow-list (product names, URLs, codes). This alone removes the 157-of-633 Latin-only turns of R0017.
3. **Phrase backstop.** Keep a list, extended with everything observed so far, but match by token-set containment plus a rate check (words per second above 6 is fabricated, not read) rather than string equality.
4. **Duration limit** 4 s, not 2 s.
5. **Audit.** Every drop to `.json` with `filtered: "<reason>"` (R2.2 and P2).

Acceptance: on the P1 fixture set, no fabricated line on the known-silent spans, and no genuine line lost in the RU reference text (CER unchanged).

## P7. Language handling in two phases (R2.4, R2.8)

Serves: R2.4, R2.8, A3, A5. Today every 28 s chunk is auto-detected and the header takes a character-weighted argmax over chunks (`transcribe.py:296-310`, `420-423`): `language: en` for a call that starts with 5 min of Russian (R0016), one value only, and the per-chunk flips are exactly what produced "Gracias.", "Merci.", "Ja", "(Tchau, Muito)".

Proposal:

- Phase 1, cheap: `whisper-cli -dl` on 3-5 evenly spaced 30 s samples per stream (about a second each) gives a language distribution before any decoding.
- Phase 2: pin the dominant language (`-l ru`) unless a chunk's own detection disagrees and that language holds a real share of session speech. Allow at most two languages per session; a third is filtered as noise, not rendered.
- Header: `language: ru 91%, en 9%`; single-language sessions keep one value (R2.8). Per-turn `lang` in `.json` (R2.4).
- Pinning is also faster than `auto`, which is a free contribution to P9.

Acceptance: A3 language-per-turn >= 90 %; A5 header lists `ru, en` with shares for R0016; no turn in another language in an RU-only session except the allow-list of P6.

## P8. Turn structure and backchannels (R2.7, R0017 #8)

Serves: R2.7, A5. `merge_turns` (`transcribe.py:320`) joins same-speaker segments within 2 s with no cap — hence R0007's 130.8 s / 244-word turn.

- Cap at 60 s or 150 words (CLI option), split at the largest inter-word gap inside the limit, else at a sentence end, else at a word boundary (`-sow`, token timestamps).
- Backchannels: pure fillers ("Mm-hmm", "Yeah", "Ага", "Угу") shorter than ~1 s. Proposal: instead of a separate turn or a silent drop, fold them into the previous turn as an inline `_(mm-hmm)_` — the transcript still reads like a conversation and the note does not drown in one-word turns. Keep the R2.2 policy switchable (`--backchannels drop|inline|keep`), default `inline`.
- Requires word timestamps, which `-sow`/`-ml` already produce; no extra decode cost.

Acceptance: no turn above the limit in R0016/R0017; a unit test for each of the three backchannel policies.

**Status 2026-11-17: turn cap and backchannel policy implemented.** `merge_turns` now cuts each speaker run at the longest pause that leaves a piece within `--max-turn-s` (60) / `--max-turn-words` (150); a single segment above the limit is cut at sentence ends, else at words, with time shared by word count (segment-level, not token-level: no `-sow` yet, so the cut inside one segment is an estimate). Each turn keeps its start time and a `lang`. Nothing is lost (tested: joined text equals input). 

`--backchannels inline|drop|keep` (default `inline`): `apply_backchannels` runs before `merge_turns`. A backchannel is at most 3 words, all from a fixed filler set (mm/hmm/uh-huh/yeah/ага/угу/ммм...), at most 1.5 s; "да", "yes" and "right" are deliberately not in the set because they can be an answer. `inline` folds it into the latest segment of the *other* speaker as `_(mm-hmm)_` (so it no longer splits that speaker's run into two turns; if nobody spoke within 15 s before it, it stays a turn of its own); `drop` removes it and records it in the JSON `dropped` with reason `backchannel`; `keep` changes nothing. A filler inside the speaker's own speech (their own non-filler segment within 2 s) is never touched. The old `HALLUCINATIONS` list no longer contains mm-hmm/uh-huh/hmm/yeah: it silently dropped them before the policy could see them; the confidence, script and bleed filters still apply. Open: whether R0017's ~every-10-30-s backchannels are real listening or hallucinated on breath cannot be told from level frames; needs a listen-through of a real session.

P7 phase 2 header: `language_shares` / `format_languages` give `ru 90%, en 9%` by speech time (languages under 5 % are not listed), single language stays `ru`; `Rnnnn.json` gets `languages` and per-turn `lang`, `language` stays the dominant one for `evaluate.py`. Phase 1 (`-dl` sampling) is not started. Not yet measured on real audio: R0007/R0016 are not on this Mac.

## P9. Speed (R2.3, A2, A6)

Serves: R2.3, A2, A6. Current state: R0007 30 min for 32 min (0.94x), R0017 about 30 min for 62.5 min (0.48x) — the second only just meets A6. The decode is sequential: stream "me", then stream "others", one process, beam 5.

Cheapest first:

1. `-bs 1 -nf` (P3): expect 1.4-2x on Metal; the CER cost must be measured, and on a 2-language fixture it may be zero.
2. Run the two streams concurrently (independent by construction, `-t 4` each), then a worker pool over chunk files (2-3 workers x `-t 2`). Chunks are already independent files, so this is a process pool, not a rewrite.
3. Gate before decode: with P5, R0007 would have skipped ~230 s of ME speech. Order of stages matters — currently everything is decoded and filtered afterwards.
4. Per-chunk cache keyed by `(sha256(chunk audio), model, flags)`. During tuning this is the largest real saving: an unchanged chunk is never decoded twice across runs.
5. Benchmark `q5_0` vs **f16**: with `-fa` on by default in 1.9.5, f16 is often faster than q5_0 on Metal despite being 1.4 GB larger. Nobody has measured it on this machine.
6. If the target is 0.25x RTF rather than 0.5x, the structural option is `mlx-whisper` (typically 2-4x whisper.cpp for large-v3-turbo on Apple Silicon). It breaks "standard library only", so it belongs behind `--backend mlx`, with `whisper-cpp` staying the reference.

Also print per-stage timings (analysis, prepare, decode, post-process) — R2.3 asks for it and P1 needs it as a metric.

**Measured cost structure** (M3, whisper.cpp 1.9.5, load 3.96, `syn-ru-call`, from an instrumented run): ffprobe 0.1 s, all ffmpeg work together 1.6 s (level analysis, loudnorm resample, two chunk cuts), whisper-cli 27.5 s in two invocations of 10.4 s and 16.2 s. A run over a 6 s chunk costs about as much as a run over 18 s, so the fixed part dominates: the 574 MB model load is roughly 9 s per invocation. Consequences:

- the pipeline pays that twice per session (one invocation per stream); on a 30 s clip it is the entire wall time, on a 60-min meeting it disappears into the decode;
- a design that spawns one process per chunk pays ~9 s per chunk and will be slower than today — chunk-level workers only pay off when each worker's decode exceeds the model load;
- the language fix spawns one extra invocation per batch of re-decoded pieces, so it roughly doubles the model-load cost on streams where it triggers;
- parallelising the two streams is therefore the cheapest speed win at the short end (two loads overlap instead of following each other), and a per-chunk cache pays from the second run of the same audio;
- A2 and A6 cannot be judged on short fixtures: the synthetic ones check RTF at 1.0 and 2.5 audio seconds for that reason, and the real targets belong to R0007- and R0017-length audio.

**Status 2026-12-03: per-stage timings implemented; the "parallel streams" idea measured and refuted on this machine.** Every run prints `time: <total> s, <rtf>x real time (...); me: analysis, prepare, decode, filter; others: ...` and writes the same under `timings` in `Rnnnn.json` (`total_s`, `streams_wall_s`, `rtf`, per-stream `stages_s`). `--parallel` runs the two streams side by side with the threads split; it is **off by default**.

Measured on the `syn-ru-call` fixture (30 s), Apple M3, whisper.cpp 1.9.5, load about 2.3, three paired runs, wall time:

| run | sequential | parallel |
|---|---|---|
| 1 | 16.7 s | 16.2 s |
| 2 | 17.0 s | 16.2 s |
| 3 | 21.0 s | 24.3 s |

On `syn-pl-short` (16 s): 13.1 s vs 13.0 s. In sequence a stream's decode takes 6.3-7.6 s; side by side each takes 12.6-22.9 s, i.e. the two whisper-cli processes finish together as if they had run one after the other. So the model load (about 9 s per invocation per the earlier breakdown) does not overlap on this hardware, probably because it and the Metal decode are serialised on the GPU / memory bandwidth, and splitting the threads slows the CPU part. The earlier claim in this section that parallelising the two streams "is the cheapest speed win at the short end" is wrong for this machine. WER/CER were identical in both modes (0.000 on both fixtures; `specs/results/2026-12-03-speed-*.json`; those two files used the then-default flags, parallel second).

What this leaves: the real levers are fewer model loads (one invocation for both streams, so the 574 MB model is read once, but that needs a single process, i.e. a whisper server or a Python binding), `-bs 1 -nf` (P3), and the chunk cache. A long session is the real test: the load is a fixed cost, so on 30-60 min of audio decode dominates and parallelism could behave differently; not measured because R0007/R0016/R0017 audio is not on this Mac.

**Status 2026-12-03 (later): the speed lever is the number of chunks, not the decoder flags.** Three measurements, all `stt/fixtures-long.json` (5 min synthetic RU dialogue, 60 chunks as the pipeline used to cut it), Apple M3, load about 2.4:

| change | RTF | WER |
|---|---|---|
| baseline (beam 5, fallback on) | 0.82 | 0.000 |
| `-bs 1` (greedy) | 0.86 | 0.000 |
| `-bs 1 -nf` | 0.87 | 0.000 |
| both streams in ONE whisper-cli run | 0.88 -> 0.90 sequential | same |
| chunks packed by speech, own stitching (11 chunks) | **0.16** | 0.000 |

- `-bs 1` and `-nf` buy nothing here: whisper-cli's own timings for one 28 s chunk are encoder 1.36 s, decoder (batch) 0.23 s, model load 0.2 s warm, so the beam search is about 12 % of a chunk. They stay as options (`--beam-size`, `--no-fallback`), default off. Not measured on hard speech, where `-nf` may matter for loops rather than speed.
- One run for both streams (`transcribe_whisper_batch`, default; `--separate-runs` for the old way) saves about one model load: 263 s against 268 s on 5 min. Real but small. Correction to the section above: a warm model load is about 0.2 s, not 9 s; the 9 s seen on the first short clips was a cold start (file cache, Metal), which does not recur within a session.
- What costs is the encoder pass: **every chunk file is a full 30 s window, however short the speech in it.** `build_chunks` only joined regions closer than 1.5 s, so a conversation with a pause every few seconds became one chunk per utterance (60 chunks for 220 s of speech, 4 s each, 252 s of decode). R0017 has 633 turns, so hundreds of chunks: that is what its 0.48x real time was made of.
- Fix: `--pack-speech-s 25` (default; 0 = off; needs the VAD model) packs pieces into a chunk while their speech adds up to 25 s and the chunk spans at most 120 s. The pieces are cut and joined by `cut_group` with a 0.08 s gap, and times are mapped back from our own table (`group_table`, `map_back`), a segment that straddles two pieces is split at the pause (`place_segment`, words shared in proportion to speech, cut moved to a sentence end).
- Why our own stitching: the first version let whisper.cpp's VAD remove the silences and map the times back. That mapping drifted by seconds once a chunk held several pauses (a line said at 21 s came out at 18.3 s, and "Привет... Давай начнём..." from 4 s and 9.5 s became one segment before the other speaker's reply), which breaks the order of a conversation. With the 0.08 s gap (below the VAD's 100 ms split) nothing is stripped and the mapping is exact: start-time error against the known TTS onsets is a median 0.04 s, p90 0.30 s.
- Result on all fixtures: WER/CER 0.000, no silent-span lines. RTF: 5-min clip 0.82 -> 0.16, `syn-ru-call` 0.57 -> 0.29, `syn-pl-short` 0.83 -> 0.48 (`specs/results/2026-12-03-*`).

Open, and the reason this is not yet "done": the audio is clean TTS and there is no real session on this Mac. The things that can go wrong on real speech and are untested: (1) the proportional word split of a segment that crosses a pause is approximate (a wrong cut moves a word to the neighbouring piece, never loses it); (2) whisper now decodes up to 25 s of unrelated utterances in one window, so context bleed between pieces (a wrong guess carried over) is possible although `-mc 0` is set; (3) language detection is per chunk and now covers more speech, which should reduce flips but is unchecked; (4) A2 and A6 need R0007/R0017-length audio. First thing to do once R0017 is back: run it with `--pack-speech-s 0` and `25` and compare with `evaluate.py --compare`.

Acceptance: A2 on the R0007 fixture set; A6 with the time printed.

## P10. Audio preparation

Serves: R2.1, R2.3 (indirect). Small but free:

- `loudnorm` in single pass is dynamic (it adapts across a short window) and pumps; for ASR a static gain measured on speech-level frames, plus a peak limiter, is better. Keep `loudnorm` only where the level swings genuinely (a phone call through a laptop speaker).
- `afftdn` for the ME stream only, and only when P5 flags bleed. The OT stream is digital and needs no denoising — denoising it can only hurt.
- `highpass=f=80` stays. This ffmpeg build has **no** `soxr`; do not plan on `aresample=resampler=soxr` without rebuilding.
- Resample once on the prepared file (already done) and cut chunks from it, not from the 48 kHz source.

## P11. Session metadata contract (`Rnnnn.TXT`)

Serves: R2.6, R2.9, A5, and P5 (cheap evidence). The `.TXT` already carries `dropped_audible`, `dropped_me`, `dropped_others`, `drop_*=start,length,peak`, `stop_reason`, `sd_khz`, `chunk_samples`, `slow_sec=` (see `firmware/README.md`). The pipeline reads none of it.

- Parse `dropped_audible` / `drop_*` into the note header: `warning: N s lost` (R2.6), and into `.json`.
- `stop_reason` into the header, so an interrupted session is obvious.
- Recording date (R2.9): cheapest step now is the earliest plausible mtime of `ME`/`OT` (after 2020); the proper fix is a `date=` / `start_epoch=` line written by the desktop app at copy time or over USB CDC. The header states which source was used.
- Optional, device-side, later: a per-second ME/OT level trace in the `.TXT` would let the pipeline gate without a second ffmpeg pass; not worth firmware work before P5 is proven on the host.

**Status 2026-12-03: R2.6 implemented (header and JSON), date source unchanged.** `read_txt` keeps repeated keys; `session_health` turns `dropped_audible` (samples, at `rate`), `drop_me|others=start,length,peak` (peak 0 = silence, ignored) and `stop_reason` into `lost_s`, a list of events with their position, and `stop_reason`. The header gets `warning: 1.5 s of audio lost (me 1 s at 01:00, others 0.5 s at 00:01)` (first 5 events listed) and `warning: recording stopped early (sd_full)`; both are in `Rnnnn.json` under `health`. A clean session adds nothing. The recorder logs at most 32 events per stream, so the list can be partial while `lost_s` stays complete. Tested with unit tests and a stub-backend run on a synthetic session; not yet seen on a real `.TXT` with drops. Date: `session_date` already reads `start=` (written by the new firmware clock); the mtime fallback is still not done.

## P12. Model comparison (R2.5)

Serves: R2.5. Bake off on the same P1 fixtures, one result file each: `large-v3-turbo-q5_0`, `large-v3-turbo` f16, `large-v3` (q5_0), and — as the INTENT open question — a locally runnable audio model (Gemma 3n, or an ASR-specialised model such as Qwen3-ASR if it runs on this Mac). Score CER on RU/PL/EN key phrases plus RTF.

Position on the audio-LLM branch: treat it as a cleanup/summary tool, not an ASR replacement. It returns no word timestamps, and it invents fluent text on silence — the exact failure mode this whole milestone exists to remove. A fair test is a short clip where a human has written the reference.

## Sequencing

| Batch | Content | Est. | Unblocks |
|---|---|---|---|
| 1 | P1 harness + fixtures, P2 explain, P3 flags (`-ojf`, `-bs`, `-lpt`, `-nf`, `--prompt`), per-stage timings | half a day | numbers for everything else; A2 partially |
| 2 | P5 bleed gate, P6 confidence filter, P7 language phases, P8 turn cap | 1-2 days | A1, A5, A6, most of A3 |
| 3 | P9 parallel decode + chunk cache; P4 unify the VAD; P10 prep | 1 day | A2, A6 margins |
| 4 | P11 metadata, P12 bake-off, decision written back into `M2-transcript-quality.md` and `INTENT.md` | half a day | R2.5, R2.6, R2.9 |

Dependency: P1 first, always — batches 2-4 are guesses without it, and R2.5 explicitly wants recorded results. P5 before P9's "gate before decode", because the gate defines what may be skipped. P7 before P4's decision about per-chunk files.

## Verification

Today, only the first line runs; the rest are the commands these proposals are meant to make real.

    python3 -m unittest discover -s stt/tests                 # unit suite, 17 tests today
    python3 stt/evaluate.py --fixtures stt/fixtures.json --label baseline        # P1
    python3 stt/evaluate.py --compare specs/results/<a>.json specs/results/<b>.json
    python3 stt/transcribe.py R0007 --explain --out /tmp/m2   # decisions, no note rewrite  # P2

## Considered and rejected

- **Subtract the OT stream from ME (AEC).** R0007 shows the bleed text does not match the OT text (similarity < 0.45), so there is no aligned signal to subtract; and a level/coherence gate reaches the same result without a filter that can smear genuine speech.
- **Remote ASR as the default.** Contradicts the local-first constraint of `INTENT.md` for work conversations. Keep it as the M5 fallback, not as an M2 tuning target.
- **Diarization inside a stream.** Out of scope in M2 and unnecessary: the device already separates the two streams.
- **Rewriting `transcribe.py` into modules.** 436 lines is manageable; the seam that matters (`process_stream` -> segments -> `merge_turns`) is already pure, which is why P2 can be added without a refactor.

## Open questions

- Was R0007 recorded with speakers rather than headphones? The 06:25-10:36 block reads as one room, and it decides whether P5 rests on level alone or on coherence as well.
- Does `axcorrelate` give a usable bleed signal on real material, or is it too sensitive to room reverb? Prototype before adopting.
- Is `-bs 1` acceptable on mixed RU/PL/EN, where the beam may matter most? P1 decides.
- Can R0016 and R0017 be recovered, and is hand-correcting 4 x 90 s of reference text acceptable? Without it, P1 measures against R0007 only and A3/A6 stay unverified.
