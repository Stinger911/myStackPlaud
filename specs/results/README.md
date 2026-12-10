# Results

One file per measured run, written by `python3 stt/evaluate.py --label <name>`; never edited by hand.

`<date>-<label>.json` holds:

| Field | Meaning |
|---|---|
| `label`, `created` | the run's name and wall-clock time |
| `environment` | whisper.cpp and ffmpeg versions, CPU, cores, **load average**, OS |
| `args` | `--model`, `--lang`, `--threads` and the pass-through `--arg` values |
| `results[]` | one entry per fixture (below) |
| `skipped[]` | fixtures that did not run, with the reason (missing audio, `status` not `ready`) |
| `pass` | true when every fixture met its thresholds |

Per fixture: `audio_s`, `wall_s`, `rtf`, `turns`, `language`, `wer`, `cer`, `per_stream` (reference
words, word errors, WER, CER), `silent_violations` (a line inside a span that must be silent),
`invented` (lines that are a known Whisper artifact), `latin_only`, `key_phrases` (found/missing),
`turn_s` (p90/max), `dropped` (what the pipeline itself filtered, with its reason), `checks` (per
threshold), `pass`, and `turn_text` — the rendered transcript, which is what `--compare` diffs.

Reading the numbers:

- `load_1min` and `timing_reliable` are recorded per fixture: when the machine was busier than its
  core count, `wall_s` and `rtf` are marked with `*` in the summary and are not a verdict on the
  pipeline. Quality metrics (WER, CER, violations) are unaffected by load.
- RTF on a clip shorter than about a minute is dominated by two model loads (~9 s each on this M3 with
  whisper.cpp 1.9.5), not by decoding. Judge A2/A6 on R0007/R0017-length audio, not on the synthetic
  fixtures.
- WER and CER compare normalised text (case, punctuation, whitespace ignored, `ё` folded to `е`),
  so they do not measure punctuation, casing or numbers-as-digits; read them as "how much of the
  speech reached the note", not as a product-quality score.
- A regression gate is `--compare <old> <new>` plus the exit status of a plain run.
