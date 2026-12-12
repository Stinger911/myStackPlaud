# stt: recordings -> speaker-labelled transcript

`transcribe.py` (installed as the `myplaud` command) turns a myPlaud export — `R<nnnn>.TXT` plus one or two
WAV files — into one Markdown note with one label per speaker.

    R0004ME.WAV  (microphone: "Я", or everyone in the room)  \
                                                              > ASR per stream -> diarization -> merge -> "2026-10-15 R0004.md"
    R0004OT.WAV  (host audio: Собеседник 1, 2, 3 ...)         /
    R0004.TXT    (date, drops, stop reason)

Which file a phrase is in separates the owner from the host's audio; speaker diarization then splits a
stream that holds several people (the remote participants of a call, or a doctor and the owner in a
microphone-only session). External tools: `ffmpeg` and `whisper-cli` (whisper.cpp). Diarization adds two
Python packages (`sherpa-onnx`, `numpy`) and about 35 MB of models; without them the tool still runs on the
standard library and labels by stream only.

## Setup (once)

    brew install whisper-cpp ffmpeg                            # whisper-cli (Metal on Apple silicon); Linux: build whisper.cpp
    uv tool install --from ./stt 'myplaud-stt[diarize]'        # the `myplaud` command, with diarization
    #   or: pip install './stt[diarize]'   or, without installing: python3 stt/transcribe.py ...
    myplaud --download-model large-v3-turbo-q5_0               # ~570 MB into ~/.cache/myplaud/models
    myplaud --download-model silero-v5.1.2                     # ~1 MB voice-activity model (recommended)
    myplaud --download-model diarization                       # ~35 MB speaker models (sherpa-onnx releases)

## Use

    myplaud                                # newest session on the SD card (/Volumes/M5CARD/MYPLAUD, /media/$USER/*/MYPLAUD)
    myplaud R0004                          # a given session
    myplaud /path/to/R0004.TXT             # an export: the .TXT and its WAV files beside it
    myplaud /path/to/export-folder         # a folder with one export (also renamed files: x.txt, x-me.wav, x-ot.wav)
    myplaud R0004 --lang ru --out ~/Documents/notes --speakers 3 --speaker-names "Анна,Пётр,Ольга"

The note goes to `~/Library/Mobile Documents/com~apple~CloudDocs/myPlaud/` on a Mac (iCloud Drive, readable
on the phone) and `~/Documents/myPlaud/` elsewhere; change it with `--out` or `MYPLAUD_OUT`.

## Speakers (diarization)

`--diarize auto` (default) splits the host stream into its participants, and in a microphone-only session
the microphone stream into everyone in the room. `others`, `me`, `both` and `off` choose explicitly
(`both`: a headset session where someone else also spoke into the device's microphone).

- Labels: the owner is `Я` (`--me-name`), everyone else `Собеседник 1`, `Собеседник 2`, ... in order of first
  appearance (`--speaker-label`); a host stream with one person is just `Собеседник`. `--speaker-names
  "Анна,Пётр"` names them in that order. The front matter lists them: `speakers: [Я, Собеседник 1, ...]`.
- Number of people: estimated by clustering; `--speakers N` fixes it for the diarized stream (and
  `--speakers-me N` for the microphone with `--diarize both`). `--diar-threshold` (default 0.7) moves the
  estimate: higher merges similar voices, lower splits more.
- Who is "Я" in a microphone-only session: the cluster that matches the owner's voice profile, else the
  clearly loudest one (the person wearing the device, at least 3 dB above the rest), else nobody is named
  `Я` and everyone is numbered. The JSON says which rule decided (`diarization.streams.me.owner_by`).
- Voice profiles (`~/.cache/myplaud/voices`, `MYPLAUD_VOICES`): every two-stream session updates the owner's
  profile `me` from the microphone stream, where only the owner talks (`--no-learn-voice` skips it).
  `myplaud --enroll "Анна" anna.wav` stores a profile from a clip of someone speaking (10-60 s is plenty);
  that person is then named in every session where they are recognised. `--list-voices` shows them.
  Profiles are voice embeddings, not audio; they never leave the machine and are not in the transcript.
- Engine: sherpa-onnx (pyannote segmentation-3.0 + WeSpeaker ResNet34 embeddings), CPU-only: about 6.4 s per
  minute of diarized audio on a 4-core desktop (measured on 10 min, 4 speakers, all found). A Whisper segment that spans a speaker change is split at the
  change, the words shared out by time and the cut moved to a nearby sentence end.
- Without `sherpa-onnx` installed, `auto` prints a note and labels by stream (`Я` / `Остальные`); an explicit
  mode fails instead.

## For a GUI / the desktop app

The command line is the interface: a front end runs `myplaud <export> --out DIR [options]` and reads
stdout. Every stage prints one line `PROGRESS {"stage": ..., "message": ...}` (stages: `starting`,
`analysis`, `preparation`, `transcription`, `postprocessing`, `diarization`, `writing`, `complete`); the
`complete` event carries the paths of the `.md` and `.json` and the speaker names. Exit status 0 means the
note was written; anything else comes with a message on stderr. The `.json` holds the turns with stable
speaker ids (`me`, `others#1`, ...) and their display names under `speakers`, so a GUI can offer renaming
and re-render the note without running the ASR again. The note date comes from the session's own `start=` in
`R<nnnn>.TXT` when the device clock had a source, else from today (`--date` to override); the log line
also prints `clock_source` and `clock_err_s`, so a dated session can be told from a guessed one.

## Audacity projects

Create an Audacity project from a session metadata file and its adjacent `ME.WAV` / `OT.WAV` files:

    python3 stt/audacity_project.py /Volumes/M5CARD/MYPLAUD/R0024.TXT
    python3 stt/audacity_project.py /Volumes/M5CARD/MYPLAUD/R0024.TXT --format aup

The default `--format aup3` creates the modern single-file Audacity project; `--format aup` requests the
legacy Audacity 2.x format. The requested format must match the running Audacity version. Audacity must
be open with `mod-script-pipe` enabled in Modules preferences. The project is saved beside the TXT by
default; `--output` changes its path. Existing projects are never overwritten. Session dropout events
and logged SD slow-write seconds are imported as timeline labels. The project contains audio, so it can
be large; the TXT files in `test.nogit.d` are metadata examples only and need their paired WAV files to
build a project.

`--backend stub` skips the ASR and prints a placeholder per detected speech region: it exercises
everything else and needs no model.

## How it works

1. Per stream, the level of every 100 ms frame is measured; the speech threshold is the 10th percentile
   (the room noise) plus 8 dB (4 dB when the VAD model is present), bounded to -65...-35 dBFS. Frames above it become speech regions.
2. Each stream is high-passed, loudness-normalised, resampled to 16 kHz and given to `whisper-cli`
   (language auto-detect unless `--lang`).
3. Each speech region (merged into pieces of at most 28 s) is cut out and all pieces go to one
   `whisper-cli` run, so timestamps are anchored to real speech and the language is detected per piece.
   With the Silero VAD model present, tones, key clicks and room noise are not decoded at all; without it
   Whisper invents text on non-speech ("Thank you.", "Okay."). Text without a letter or digit and
   segments outside detected speech are dropped as well. `--vad-threshold` (default 0.15) trades missing
   quiet speech against letting noise through.
4. Language fix (`--lang auto` only; off with `--no-lang-fix`): when one language holds at least 60 % of a
   stream's text, pieces up to 6 s that were detected as another language are decoded again in the dominant
   one. A short Russian "Ага" is otherwise often heard as English "Mm-hmm". A truly mixed stream is left alone.
5. Artifact filter (`--keep-artifacts` turns it off): short segments are dropped when they are a known
   Whisper artifact ("Mm-hmm", "Gracias", "Thank you" ...), when they look like a subtitle credit up to 8 s
   and 10 words long ("Субтитры создавал DimaTorzok", "Редактор субтитров ... Корректор А.Егорова": Whisper is
   confident about these, so the probability gate cannot catch them; forcing the language makes them more
   frequent), when they are up to 3 s long, in another writing
   system than the session's language and whisper is unsure of them (mean token probability < 0.7), when
   they are up to 3 s long with probability below `--min-conf` (default 0.3), or when they repeat the previous
   segment. Everything dropped is listed with its reason under `dropped` in the JSON, and the pre-merge
   segments with their `conf` and `lang` under `segments`, so a too-eager filter can be audited.
6. Bleed gate (`--no-bleed-gate` turns it off): the microphone picks up the host's audio (speakers instead of
   headphones), and the "me" stream then holds the other participants' words. A microphone segment is dropped
   when it overlaps a host turn and (a) it is within 6 dB of the microphone's own noise floor — nothing was
   said, so the words were invented; (b) it is 10 dB below this speaker's usual level (`--bleed-margin`); or
   (c) its words are what the host says at the same time (`--bleed-similarity`, token containment, at least
   three words). Dropped lines go to `dropped` in the JSON as `bleed-floor`, `bleed-level` or
   `bleed-duplicate`, never silently.
7. Backchannels (`--backchannels inline|drop|keep`, default `inline`): short listening sounds ("Mm-hmm",
   "Ага", at most 3 words and 1.5 s) are folded into the other speaker's turn as `_(mm-hmm)_`, dropped
   (listed in the JSON as `backchannel`), or kept as turns of their own.
8. Segments of the two streams are merged by start time; consecutive segments of one speaker within 2 s
   are joined into one turn, and a run is cut into turns of at most 60 s / 150 words (`--max-turn-s`,
   `--max-turn-words`) at the longest pause. The header lists languages by share of speech time
   (`language: ru 90%, en 9%`).
9. Session health (R2.6): from `Rnnnn.TXT`, audible audio the recorder lost and an early stop are listed in the
   front matter (`warning: 1.5 s of audio lost (me 1 s at 01:00)`, `warning: recording stopped early (sd_full)`)
   and in the JSON under `health`. Lost silence is not reported; a clean session adds nothing.
10. Chunking and speed: every ASR chunk costs a full 30 s encoder pass, so speech is packed into chunks of up
    to 25 s of speech (`--pack-speech-s`, 0 = off; needs the VAD model). The pieces are joined by this script
    with a 0.08 s gap and the times mapped back exactly; a segment that straddles two pieces is split at the
    pause. Both streams go through one whisper-cli run (`--separate-runs` for one per stream). `--beam-size 1` /
    `--no-fallback` are passed to whisper; they did not speed anything up on the fixtures.
11. Timing: each run prints and stores (`timings` in the JSON) wall time, real-time factor and seconds per stage
    and stream. `--parallel` processes the two streams side by side; it is off because it measured no faster.
12. Tail (`--no-tail` turns it off): the sparse end of a recording (under 15 words per minute over at least
   2 minutes, not starting in the first 60 %) is set apart under `## Хвост (после основной части)` after the
   last pause of 10 s or more, and `tail_from` is added to the front matter. Nothing is deleted.

## Measuring quality (M2)

`evaluate.py` runs the pipeline on fixtures with a hand-written reference and scores the result:

    python3 stt/evaluate.py --label baseline        # every runnable fixture, result in specs/results/
    python3 stt/evaluate.py --dry-run               # build the clips, no ASR
    python3 stt/evaluate.py --only syn-ru-call --label tune-1
    python3 stt/evaluate.py --compare specs/results/a.json specs/results/b.json
    python3 stt/evaluate.py --arg "--no-lang-fix"   # pass an option through to transcribe.py

A fixture in `fixtures.json` is a short clip with `reference` text per stream, `silent` spans that must
produce no line at all, `key_phrases` that must survive, and optional `thresholds`. Synthetic fixtures
are built from `say` (voices `Milena` ru, `Zosia` pl) so the harness runs on any Mac; `syn-ru-call` puts
the host's stream into the microphone at -16 dB to reproduce the bleed of a speakers-instead-of-headphones
session. Real fixtures name a session and are skipped with a message until its WAVs are on the disk.
`specs/results/*.json` holds the metric per run (WER, CER, silent-span violations, invented lines,
Latin-only lines, key phrases, turn length, wall time and RTF) plus the turns themselves, which is what
`--compare` diffs. The exit status is 1 when a fixture misses its thresholds.

## Limits (known)

- Tried on a handful of short Russian recordings only (large-v3-turbo q5, Apple silicon: about 18 s for
  26 s of two-stream audio). Not tried on Polish, English or mixed speech, nor on a real call.
  Unit tests: `python3 -m unittest discover -s stt/tests`.
- The language is detected per piece (up to 28 s), so mixing inside one piece will be uneven.
- Streams are aligned to one 10 ms block on the device; acoustic leakage of the host audio into the
  microphone (speaker instead of headphones) can produce duplicate lines in the "me" stream. The bleed
  gate removes leakage that overlaps a host turn and is either quieter than the speaker or repeats the
  host's words; leakage that matches neither signal survives.
- Remote ASR fallback (see `INTENT.md`) is not implemented yet.
