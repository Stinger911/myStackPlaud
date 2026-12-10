#!/usr/bin/env python3
"""Measure transcript quality and speed on fixtures (M2, P1 of `specs/M2-proposals.md`).

A fixture is a short two-stream clip with a hand-written reference:

    {
      "name": "syn-ru-call",
      "languages": ["ru"],                     # expected session language(s), first = dominant
      "source": {"synthetic": {...}}           # TTS-generated, runs anywhere on macOS
              | {"session": "R0017", "dir": "..."},   # a real session on disk
      "span": [120, 210],                      # for a real session: which part to cut
      "reference": {"me": ["..."], "others": ["..."]},
      "silent": {"me": [[140, 160]]},           # spans where this stream must produce no line
      "key_phrases": ["..."],                  # must survive into the transcript
      "thresholds": {"wer_max": 0.3}           # optional, overrides "defaults"
    }

Metrics are computed against the pipeline's own `Rnnnn.json`, never against its internals, so a
bug in the filter cannot hide itself in the metric. Reference text is normalised (case, punctuation,
whitespace) before comparison; WER and CER are edit distances divided by the reference length.

    python3 stt/evaluate.py --label baseline              # run every runnable fixture
    python3 stt/evaluate.py --dry-run                     # build clips, no ASR
    python3 stt/evaluate.py --only syn-ru-call --label x
    python3 stt/evaluate.py --compare specs/results/a.json specs/results/b.json

Results go to `specs/results/<date>-<label>.json`; the exit status is 1 when a fixture fails its
thresholds, so this doubles as a gate. Standard library only; external tools: ffmpeg, ffprobe, say.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import unicodedata
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
TRANSCRIBE = HERE / "transcribe.py"
RESULT_DIR = REPO / "specs" / "results"
CACHE_DIR = HERE / ".cache"
SAMPLE_RATE = 48000

# Metric-side copy of the phrases Whisper invents. Deliberately independent of the pipeline's own
# list: a metric that imports the filter's dictionary cannot notice a missing entry.
KNOWN_INVENTED = {
    "bye", "thank you", "thanks", "thanks for watching", "you", "okay", "ok", "so",
    "продолжение следует", "спасибо", "пока", "до свидания", "субтитры",
    "mmhmm", "mhm", "uhhuh", "hmm", "mm", "gracias", "danke", "obrigado", "merci",
    "i dont know", "well be right back", "i appreciate it", "yeah", "wow",
}
CYRILLIC_LANGS = {"ru", "uk", "be", "bg", "sr", "mk"}

DEFAULT_THRESHOLDS = {
    "wer_max": 0.30,
    "cer_max": 0.20,
    "silent_violations_max": 0,
    "invented_max": 0,
    "latin_only_max": None,      # None = not checked; 0 is the rule for a Russian-only fixture
    "key_phrase_recall_min": 1.0,
    "rtf_max": 0.5,
}


# --------------------------------------------------------------------------- text metrics

def normalize(text: str) -> str:
    """Case-folded, punctuation-free, single-spaced text: the form both reference and hypothesis
    are compared in. `ё` is folded to `е`, as ASR writes either and the difference is not an error."""
    text = unicodedata.normalize("NFC", text).casefold().replace("ё", "е")
    text = re.sub(r"[^\w\s]", " ", text, flags=re.UNICODE)   # \w keeps letters, digits and _
    return re.sub(r"\s+", " ", text).strip()


def edit_distance(a: list, b: list) -> int:
    """Levenshtein distance between two sequences, two rows of memory."""
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i]
        for j, y in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (x != y)))
        prev = cur
    return prev[-1]


def error_rates(ref: str, hyp: str) -> dict:
    """Word and character error rate of one stream (0.0 = perfect, 1.0 = everything wrong)."""
    r_words, h_words = normalize(ref).split(), normalize(hyp).split()
    r_chars, h_chars = list(normalize(ref)), list(normalize(hyp))
    d_words, d_chars = edit_distance(r_words, h_words), edit_distance(r_chars, h_chars)
    return {
        "ref_words": len(r_words),
        "word_errors": d_words,
        "wer": d_words / len(r_words) if r_words else 0.0,
        "cer": d_chars / len(r_chars) if r_chars else 0.0,
    }


def is_latin_only(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    return bool(letters) and not any("\u0400" <= c <= "\u04ff" for c in letters)


_INVENTED_COMPACT = {re.sub(r"\s+", "", p) for p in KNOWN_INVENTED}


def is_invented(text: str) -> bool:
    """Match on the compacted form, so "Mm-hmm.", "mm hmm" and "MHM" are one entry."""
    return re.sub(r"\s+", "", normalize(text)) in _INVENTED_COMPACT


# --------------------------------------------------------------------------- fixture audio

def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=True, capture_output=True, text=True, **kw)


def media_duration(path: Path) -> float:
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
               "-of", "default=nw=1:nk=1", str(path)]).stdout.strip()
    return float(out)


def tts(text: str, voice: str, dst: Path) -> Path:
    run(["say", "-v", voice, "-o", str(dst), "--data-format=LEF32@48000", text])
    return dst

def mix_stream(dst: Path, duration: float, clips: list[tuple[Path, float]], noise: bool,
               bleed: Path | None = None, bleed_db: float = -18.0) -> Path:
    """Silence of `duration` seconds + each (clip, offset) at its offset, optional pink noise and
    optional bleed from another stream."""
    cmd = ["ffmpeg", "-hide_banner", "-v", "error", "-y",
           "-f", "lavfi", "-t", f"{duration:.3f}", "-i", f"anullsrc=r={SAMPLE_RATE}:cl=mono"]
    chain, labels, n = [], ["[0:a]"], 1
    for clip, at in clips:
        cmd += ["-i", str(clip)]
        chain.append(f"[{n}:a]aresample={SAMPLE_RATE},aformat=channel_layouts=mono,"
                     f"adelay={int(at * 1000)}:all=1[c{n}]")
        labels.append(f"[c{n}]")
        n += 1
    if noise:
        cmd += ["-f", "lavfi", "-t", f"{duration:.3f}", "-i",
                f"anoisesrc=r={SAMPLE_RATE}:c=pink:a=0.004"]   # about -60 dBFS, a quiet room
        chain.append(f"[{n}:a]aformat=channel_layouts=mono[nz]")
        labels.append("[nz]")
        n += 1
    if bleed is not None:
        cmd += ["-i", str(bleed)]
        chain.append(f"[{n}:a]aresample={SAMPLE_RATE},aformat=channel_layouts=mono,"
                     f"volume={bleed_db}dB[bl]")
        labels.append("[bl]")
        n += 1
    chain.append("".join(labels) + f"amix=inputs={len(labels)}:normalize=0:duration=first[mix]")
    cmd += ["-filter_complex", ";".join(chain), "-map", "[mix]",
            "-ar", str(SAMPLE_RATE), "-ac", "1", "-c:a", "pcm_s16le", str(dst)]
    run(cmd)
    return dst


def build_synthetic(fx: dict, out_dir: Path, session: str) -> tuple[Path | None, Path | None]:
    """Two WAVs from TTS, on one clock, optionally with the other stream bleeding into the mic."""
    spec = fx["source"]["synthetic"]
    duration = float(spec.get("duration", 24.0))
    voices = spec.get("voices", {})
    utts = spec.get("utterances", [])
    bleed_db = spec.get("bleed_db")
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        built = {}
        for speaker in ("others", "me"):          # others first: its file may bleed into "me"
            own = [(u, tts(u["text"], voices.get(speaker, "Milena"), Path(td) / f"{speaker}{k}.wav"))
                   for k, u in enumerate(u for u in utts if u["speaker"] == speaker)]
            if not own and not (speaker == "me" and bleed_db is not None):
                continue
            dst = out_dir / f"{session}{'ME' if speaker == 'me' else 'OT'}.WAV"
            mix_stream(dst, duration, [(clip, float(u.get("at", 0.0))) for u, clip in own],
                       noise=spec.get("noise", speaker == "me"),
                       bleed=built.get("others") if (speaker == "me" and bleed_db is not None) else None,
                       bleed_db=float(bleed_db if bleed_db is not None else -18.0))
            built[speaker] = dst
    return built.get("me"), built.get("others")


def cut_real(fx: dict, out_dir: Path, session: str, source_dir: Path | None) -> tuple[Path, Path | None]:
    """Cut `span` seconds out of a real session, both streams at the same offset."""
    src = fx["source"]
    base = Path(src.get("dir")).expanduser() if src.get("dir") else source_dir
    if base is None:
        raise FileNotFoundError("fixture has no source dir and --source-dir was not given")
    a, b = (float(x) for x in fx.get("span", [0, 0]))
    if b <= a:
        raise ValueError("a real fixture needs a span [start, end]")
    out_dir.mkdir(parents=True, exist_ok=True)
    out = []
    for suffix in ("ME", "OT"):
        src_wav = Path(base).expanduser() / f"{src['session']}{suffix}.WAV"
        if not src_wav.exists():
            if suffix == "OT" and not src.get("require_others"):
                out.append(None)
                continue
            raise FileNotFoundError(src_wav)
        dst = out_dir / f"{session}{suffix}.WAV"
        run(["ffmpeg", "-hide_banner", "-v", "error", "-y", "-ss", f"{a:.3f}", "-t", f"{b - a:.3f}",
             "-i", str(src_wav), "-ar", str(SAMPLE_RATE), "-ac", "1", "-c:a", "pcm_s16le", str(dst)])
        out.append(dst)
    return out[0], out[1]


def ensure_clip(fx: dict, cache: Path, session: str, source_dir: Path | None,
                rebuild: bool = False) -> tuple[Path | None, Path | None]:
    out_dir = cache / "fixtures" / fx["name"]
    me = out_dir / f"{session}ME.WAV"
    if not rebuild and me.exists():
        ot = out_dir / f"{session}OT.WAV"
        return me, ot if ot.exists() else None
    if "synthetic" in fx["source"]:
        return build_synthetic(fx, out_dir, session)
    return cut_real(fx, out_dir, session, source_dir)


# --------------------------------------------------------------------------- pipeline run

def run_pipeline(clip_dir: Path, session: str, out_dir: Path, args) -> tuple[dict, float, str]:
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(TRANSCRIBE), session, "--dir", str(clip_dir), "--out", str(out_dir)]
    if args.model:
        cmd += ["--model", args.model]
    if args.lang:
        cmd += ["--lang", args.lang]
    if args.threads:
        cmd += ["--threads", str(args.threads)]
    for extra in args.arg or []:
        cmd += extra.split()
    t0 = time.perf_counter()
    res = subprocess.run(cmd, capture_output=True, text=True)
    wall = time.perf_counter() - t0
    data = out_dir / f"{session}.json"
    if res.returncode != 0 or not data.exists():
        raise RuntimeError(f"pipeline failed ({res.returncode}):\n{(res.stderr or res.stdout)[-1500:]}")
    return json.loads(data.read_text(encoding="utf-8")), wall, res.stdout


# --------------------------------------------------------------------------- one fixture

def measure(fx: dict, data: dict, wall: float, audio_s: float, base: dict | None = None) -> dict:
    turns = data.get("turns", [])
    body = [t for t in turns if data.get("tail_from") is None or t["start"] < data["tail_from"]]
    thresholds = dict(base or DEFAULT_THRESHOLDS, **(fx.get("thresholds") or {}))
    languages = fx.get("languages") or []

    per_stream, total_err, total_ref = {}, 0, 0
    for speaker, refs in (fx.get("reference") or {}).items():
        ref = " ".join(refs)
        hyp = " ".join(t["text"] for t in turns if t["speaker"] == speaker)
        rates = error_rates(ref, hyp)
        per_stream[speaker] = rates
        total_err += rates["word_errors"]
        total_ref += rates["ref_words"]
    wer = total_err / total_ref if total_ref else 0.0
    cer_values = [r["cer"] for r in per_stream.values()]
    cer = statistics.mean(cer_values) if cer_values else 0.0

    violations = []
    for speaker, spans in (fx.get("silent") or {}).items():
        for a, b in spans:
            for t in turns:
                if t["speaker"] == speaker and min(t["end"], b) - max(t["start"], a) > 0:
                    violations.append({"speaker": speaker, "span": [a, b], "start": t["start"],
                                       "text": t["text"]})

    invented = [t["text"] for t in turns if is_invented(t["text"])]
    latin_only = ([t["text"] for t in turns if is_latin_only(t["text"])]
                  if languages and languages[0] in CYRILLIC_LANGS else [])
    whole = normalize(" ".join(t["text"] for t in turns))
    phrases = fx.get("key_phrases") or []
    found = [p for p in phrases if normalize(p) in whole]
    durations = [t["end"] - t["start"] for t in turns]

    checks = {
        "wer": wer <= thresholds["wer_max"],
        "cer": cer <= thresholds["cer_max"],
        "silent": len(violations) <= thresholds["silent_violations_max"],
        "invented": len(invented) <= thresholds["invented_max"],
        "language": (not languages) or data.get("language") == languages[0],
        "key_phrases": (not phrases) or len(found) / len(phrases) >= thresholds["key_phrase_recall_min"],
        "rtf": (wall / audio_s if audio_s else 0.0) <= thresholds["rtf_max"],
    }
    if thresholds["latin_only_max"] is not None:
        checks["latin_only"] = len(latin_only) <= thresholds["latin_only_max"]

    dropped = data.get("dropped") or []
    return {
        "audio_s": round(audio_s, 2),
        "wall_s": round(wall, 2),
        "rtf": round(wall / audio_s, 3) if audio_s else None,
        "turns": len(turns),
        "body_turns": len(body),
        "tail_from": data.get("tail_from"),
        "language": data.get("language"),
        "wer": round(wer, 4),
        "cer": round(cer, 4),
        "per_stream": {k: {m: (round(v, 4) if isinstance(v, float) else v) for m, v in r.items()}
                       for k, r in per_stream.items()},
        "silent_violations": violations,
        "invented": invented,
        "latin_only": latin_only,
        "key_phrases": {"found": found, "missing": [p for p in phrases if p not in found]},
        "turn_s": {"p90": round(sorted(durations)[int(0.9 * (len(durations) - 1))], 1) if durations else 0,
                   "max": round(max(durations), 1) if durations else 0},
        "dropped": [{"start": round(d["start"], 1), "text": d["text"], "reason": d["reason"]} for d in dropped],
        "checks": checks,
        "pass": all(checks.values()),
        "turn_text": [f"{int(t['start'] // 60):02d}:{int(t['start'] % 60):02d} "
                      f"{t['speaker']}: {t['text']}" for t in turns],
    }


def evaluate(fixtures: list[dict], args, defaults: dict | None = None,
             sessions: dict[str, str] | None = None) -> dict:
    cache = Path(args.cache).expanduser() if args.cache else CACHE_DIR
    results, skipped = [], []
    for i, fx in enumerate(fixtures, start=1):
        session = (sessions or {}).get(fx["name"]) or f"R{9000 + i:04d}"
        if fx.get("status", "ready") != "ready":
            skipped.append({"name": fx["name"], "why": fx.get("status")})
            print(f"- {fx['name']}: skipped ({fx.get('status')})")
            continue
        print(f"- {fx['name']} ({session})")
        try:
            me, _ot = ensure_clip(fx, cache, session, Path(args.source_dir).expanduser()
                                  if args.source_dir else None, rebuild=args.rebuild)
        except (FileNotFoundError, ValueError) as e:
            skipped.append({"name": fx["name"], "why": str(e)})
            print(f"    cannot build the clip: {e}")
            continue
        if me is None:
            skipped.append({"name": fx["name"], "why": "the fixture built no microphone stream"})
            print("    no microphone stream in the fixture")
            continue
        audio_s = media_duration(me)
        if args.dry_run:
            print(f"    clip ok: {me} ({audio_s:.1f} s), {len(fx.get('reference') or {})} stream(s)")
            results.append({"name": fx["name"], "session": session, "audio_s": round(audio_s, 2),
                            "dry_run": True})
            continue
        out_dir = cache / "out" / fx["name"]
        load_before = os.getloadavg()[0] if hasattr(os, "getloadavg") else 0.0
        data, wall, stdout = run_pipeline(me.parent, session, out_dir, args)
        load = max(load_before, os.getloadavg()[0] if hasattr(os, "getloadavg") else 0.0)
        measured = measure(fx, data, wall, audio_s, defaults)
        # Wall time is only a verdict on the pipeline when the machine was not already busy.
        measured.update({"name": fx["name"], "session": session,
                         "load_1min": round(load, 2),
                         "timing_reliable": load <= (os.cpu_count() or 1),
                         "stdout": [l for l in stdout.splitlines() if l.strip()][-40:]})
        results.append(measured)
        verdict = "PASS" if measured["pass"] else "FAIL " + \
            ",".join(k for k, v in measured["checks"].items() if not v)
        print(f"    {verdict}  wer {measured['wer']:.3f}  cer {measured['cer']:.3f}  "
              f"{measured['turns']} turns  {measured['wall_s']:.1f}s "
              f"({measured['rtf']:.2f}x real time)")
        if measured["silent_violations"]:
            print(f"    {len(measured['silent_violations'])} line(s) inside silent spans")
    return {
        "label": args.label,
        "created": dt.datetime.now().isoformat(timespec="seconds"),
        "fixtures_file": str(Path(args.fixtures).resolve()),
        "environment": environment(),
        "args": {"model": args.model, "lang": args.lang, "threads": args.threads, "extra": args.arg},
        "results": results,
        "skipped": skipped,
        "pass": all(r.get("pass", True) for r in results),
    }


def environment() -> dict:
    def out(cmd: list[str]) -> str:
        try:
            return run(cmd).stdout.strip().splitlines()[0]
        except (subprocess.CalledProcessError, FileNotFoundError, IndexError):
            return ""
    load = os.getloadavg()[0] if hasattr(os, "getloadavg") else 0.0
    return {
        "whisper": out(["whisper-cli", "--version"]),
        "ffmpeg": out(["ffmpeg", "-version"]),
        "python": sys.version.split()[0],
        "cpu": out(["sysctl", "-n", "machdep.cpu.brand_string"]),
        "cores": os.cpu_count(),
        "load_1min": round(load, 2),
        "machine": f"{os.uname().sysname} {os.uname().machine}",
    }


def print_summary(result: dict) -> None:
    rows = [r for r in result["results"] if not r.get("dry_run")]
    if not rows:
        return
    print(f"\n{'fixture':22} {'wer':>6} {'cer':>6} {'silent':>7} {'invented':>9} {'turns':>6} {'rtf':>6}  verdict")
    busy = False
    for r in rows:
        reliable = r.get("timing_reliable", True)
        busy = busy or not reliable
        print(f"{r['name'][:22]:22} {r['wer']:6.3f} {r['cer']:6.3f} {len(r['silent_violations']):7d} "
              f"{len(r['invented']):9d} {r['turns']:6d} {(r['rtf'] or 0):6.2f}  "
              f"{'PASS' if r['pass'] else 'FAIL'}{'' if reliable else ' *'}")
    failed = [r["name"] for r in rows if not r["pass"]]
    print(f"\n{len(rows) - len(failed)}/{len(rows)} fixtures pass"
          + (f"; failing: {', '.join(failed)}" if failed else ""))
    if busy:
        print("* the machine was busier than its core count during that run: wall time and RTF are "
              "not a verdict on the pipeline, re-run when idle")


def compare(a_path: Path, b_path: Path) -> int:
    a, b = (json.loads(p.read_text(encoding="utf-8")) for p in (a_path, b_path))
    print(f"A: {a['label']} ({a['created']})\nB: {b['label']} ({b['created']})\n")
    index = {r["name"]: r for r in b["results"]}
    print(f"{'fixture':22} {'wer A->B':>16} {'cer A->B':>16} {'turns':>12} {'rtf':>14}")
    for ra in a["results"]:
        rb = index.get(ra["name"])
        if not rb or ra.get("dry_run") or rb.get("dry_run"):
            continue
        print(f"{ra['name'][:22]:22} {ra['wer']:6.3f} -> {rb['wer']:6.3f} "
              f"{ra['cer']:6.3f} -> {rb['cer']:6.3f} {ra['turns']:5d} -> {rb['turns']:5d} "
              f"{ra['rtf'] or 0:5.2f} -> {rb['rtf'] or 0:5.2f}")
        added = [l for l in rb["turn_text"] if l not in ra["turn_text"]]
        removed = [l for l in ra["turn_text"] if l not in rb["turn_text"]]
        if added or removed:
            print(f"    turns added {len(added)}, removed {len(removed)}")
            for l in removed[:6]:
                print(f"      - {l[:110]}")
            for l in added[:6]:
                print(f"      + {l[:110]}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fixtures", default=str(HERE / "fixtures.json"), help="fixture manifest")
    ap.add_argument("--label", default="baseline", help="name of this run (used in the result file)")
    ap.add_argument("--only", action="append", help="run these fixtures only (repeatable)")
    ap.add_argument("--source-dir", help="folder holding real sessions for fixtures that name one")
    ap.add_argument("--cache", help=f"clip and output cache (default: {CACHE_DIR})")
    ap.add_argument("--rebuild", action="store_true", help="rebuild the clips even if they exist")
    ap.add_argument("--dry-run", action="store_true", help="build the clips, skip the ASR")
    ap.add_argument("--compare", nargs=2, metavar=("A", "B"), help="diff two result files")
    ap.add_argument("--model")
    ap.add_argument("--lang")
    ap.add_argument("--threads", type=int)
    ap.add_argument("--arg", action="append", help="extra transcribe.py argument string (repeatable)")
    ap.add_argument("--json", type=Path, help="write the result here instead of specs/results/")
    ap.add_argument("--no-fail", action="store_true", help="exit 0 even when a fixture fails")
    args = ap.parse_args(argv)

    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            raise SystemExit(f"{tool} not found (brew install ffmpeg)")
    if args.compare:
        return compare(Path(args.compare[0]), Path(args.compare[1]))

    raw = json.loads(Path(args.fixtures).read_text(encoding="utf-8"))
    manifest = {"fixtures": raw} if isinstance(raw, list) else raw
    all_fixtures = manifest.get("fixtures") or []
    # Session names are fixed per fixture in manifest order, so `--only` keeps the same clip names.
    sessions = {fx["name"]: f"R{9001 + i:04d}" for i, fx in enumerate(all_fixtures)}
    fixtures = all_fixtures
    if args.only:
        wanted = set(args.only)
        fixtures = [f for f in fixtures if f["name"] in wanted]
        if not fixtures:
            raise SystemExit(f"no fixture named {', '.join(sorted(wanted))}")
    if not fixtures:
        raise SystemExit(f"no fixtures in {args.fixtures}")

    result = evaluate(fixtures, args, {**DEFAULT_THRESHOLDS, **(manifest.get("defaults") or {})}, sessions)
    print_summary(result)
    if args.dry_run:
        return 0
    dst = args.json or RESULT_DIR / f"{dt.date.today().isoformat()}-{args.label}.json"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"wrote {dst}")
    return 0 if (result["pass"] or args.no_fail) else 1


if __name__ == "__main__":
    sys.exit(main())
