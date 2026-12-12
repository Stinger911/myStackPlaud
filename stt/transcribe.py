#!/usr/bin/env python3
"""Turn a myPlaud export (R<nnnn>.TXT + one or two WAV files) into a speaker-labelled transcript.

The device writes two aligned mono WAV files per session (one in microphone-only mode):
    R<nnnn>ME.WAV  - the microphone ("me")
    R<nnnn>OT.WAV  - what the host played ("others"), absent in a dictation session
    R<nnnn>.TXT    - session metadata (date, drops, stop reason)
Each stream is transcribed on its own, silent stretches are dropped (Whisper hallucinates on silence),
and speaker diarization (diarize.py, optional packages) splits a stream that holds several people: the
remote participants in the host stream, everyone in the room in a microphone-only session. The streams
are merged by time into one Markdown note with one label per speaker.

Local by default: whisper.cpp (`whisper-cli`) + ffmpeg, plus sherpa-onnx for diarization. Without the
diarization packages the tool still runs on the Python standard library and labels by stream only.

Front ends (a GUI, the desktop app) drive it through the command line: arguments in, `PROGRESS {json}`
lines on stdout while it works, the `.md` and `.json` it writes, and the exit status (0 = written).
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, asdict
from pathlib import Path

DEFAULT_MODEL = "large-v3-turbo-q5_0"
MODEL_DIR = Path(os.environ.get("MYPLAUD_MODELS", Path.home() / ".cache" / "myplaud" / "models"))
MODEL_URL = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-{name}.bin"
VAD_NAME = "silero-v5.1.2"
VAD_URL = "https://huggingface.co/ggml-org/whisper-vad/resolve/main/ggml-{name}.bin"
_ICLOUD = Path.home() / "Library" / "Mobile Documents" / "com~apple~CloudDocs"
DEFAULT_OUT = Path(os.environ.get(
    "MYPLAUD_OUT", _ICLOUD / "myPlaud" if sys.platform == "darwin" else Path.home() / "Documents" / "myPlaud"))
_USER = os.environ.get("USER", "")
CARD_DIRS = [Path("/Volumes/M5CARD/MYPLAUD"), *sorted(Path("/media").glob(f"{_USER}/*/MYPLAUD")),
             *sorted(Path("/run/media").glob(f"{_USER}/*/MYPLAUD"))] if _USER else [Path("/Volumes/M5CARD/MYPLAUD")]

FRAME_S = 0.1  # analysis frame for the activity detector


@dataclass
class Segment:
    start: float
    end: float
    text: str
    speaker: str
    conf: float = 1.0   # mean token probability reported by whisper (1.0 when unknown)
    lang: str = ""      # language whisper used for the piece this segment came from


# --------------------------------------------------------------------------- input files

def find_pair(arg: str | None, directory: Path | None) -> tuple[Path, Path | None, str]:
    """Return (me_path, others_path, session_name) for `R0004`, `R0004ME.WAV` or a path to either.

    A dictation session (`mode=mic-only`) has no OT file: others_path is then None."""
    if arg is not None and Path(arg).is_dir():      # an export folder
        directory, arg = Path(arg), None
    search = [directory] if directory else [d for d in CARD_DIRS if d.exists()] + [Path.cwd()]
    if arg is None and directory is not None and not any(directory.glob("R[0-9][0-9][0-9][0-9]ME.WAV")):
        return generic_export(directory)
    if arg is None:
        # newest session with audio in its microphone file (and in its OT file, if it has one)
        found = {}
        for d in search:
            for p in d.glob("R[0-9][0-9][0-9][0-9]ME.WAV"):
                ot = p.with_name(p.name.replace("ME.WAV", "OT.WAV"))
                if p.stat().st_size <= 512 or (ot.exists() and ot.stat().st_size <= 512):
                    continue
                found[p.name[:5]] = (p, ot if ot.exists() else None)
        if not found:
            raise SystemExit("no recordings found; pass a session name like R0004 or --dir")
        name = sorted(found)[-1]
        return (*found[name], name)
    p = Path(arg)
    if p.suffix.lower() == ".txt":       # the session's metadata file: its WAVs sit beside it
        if not p.exists():
            raise SystemExit(f"{p} not found")
        for cand in (p.with_name(p.stem + "ME.WAV"), p.with_name(p.stem + "me.wav")):
            if cand.exists():
                p = cand
                break
        else:
            return generic_export(p.parent, txt=p)
    if p.suffix.lower() == ".wav":
        base = re.sub(r"(ME|OT)\.WAV$", "", p.name, flags=re.I)
        ot = p.with_name(base + "OT.WAV")
        return p.with_name(base + "ME.WAV"), ot if ot.exists() else None, base
    m = re.fullmatch(r"R?(\d{1,4})", arg, flags=re.I)
    if not m:
        raise SystemExit(f"cannot understand session {arg!r}; use R0004 or a path to a .WAV")
    name = f"R{int(m.group(1)):04d}"
    for d in search:
        me, ot = d / f"{name}ME.WAV", d / f"{name}OT.WAV"
        if me.exists():
            return me, ot if ot.exists() else None, name
    raise SystemExit(f"{name}ME.WAV not found in: {', '.join(map(str, search))}")


def generic_export(folder: Path, txt: Path | None = None) -> tuple[Path, Path | None, str]:
    """An export whose files were renamed: one `.txt` and one or two `.wav` in a folder. The microphone file
    is the one named like `me`/`mic` (or the only one), the host file the one named like `ot`/`others`/`host`."""
    wavs = sorted(p for p in folder.iterdir() if p.suffix.lower() == ".wav" and p.stat().st_size > 512)
    if txt is not None:
        own = [w for w in wavs if w.stem.lower().startswith(txt.stem.lower())]
        wavs = own or wavs
    if not wavs or len(wavs) > 2:
        raise SystemExit(f"{folder}: expected one or two .wav files of one session, found {len(wavs)}")

    def role(w: Path) -> str:
        s = w.stem.lower()
        if re.search(r"(^|[^a-z])(ot|others?|host|remote)$", s):
            return "others"
        if re.search(r"(^|[^a-z])(me|mic|microphone|local)$", s):
            return "me"
        return "?"
    if len(wavs) == 1:
        me, ot = wavs[0], None
    else:
        roles = [role(w) for w in wavs]
        if sorted(roles) != ["me", "others"]:
            raise SystemExit(f"{folder}: cannot tell the microphone file from the host file among "
                             f"{', '.join(w.name for w in wavs)}; name them ...ME.WAV and ...OT.WAV")
        me, ot = (wavs[0], wavs[1]) if roles[0] == "me" else (wavs[1], wavs[0])
    name = (txt.stem if txt is not None else re.sub(r"[-_ ]?(me|mic|microphone|local)$", "", me.stem, flags=re.I)
            or me.stem)
    return me, ot, name


def txt_path(me: Path) -> Path | None:
    """The session's `.TXT`: `R0004ME.WAV` -> `R0004.TXT`, else the only `.txt` in the folder."""
    p = me.parent / re.sub(r"(ME|OT)\.WAV$", ".TXT", me.name, flags=re.I)
    if p.exists() and p != me:
        return p
    txts = [q for q in me.parent.glob("*") if q.suffix.lower() == ".txt"]
    return txts[0] if len(txts) == 1 else None


def read_txt(me: Path) -> list[tuple[str, str]]:
    """Every `key=value` line of the device's `.TXT` beside the WAVs (`R0004ME.WAV` -> `R0004.TXT`), in order,
    repeated keys included (`drop_me=` appears once per loss event). Missing or unreadable: empty list."""
    p = txt_path(me)
    if p is None:
        return []
    pairs = []
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            pairs.append((key.strip(), value.strip()))
    return pairs


def session_meta(me: Path) -> dict[str, str]:
    """The `.TXT` as key/value pairs (first occurrence wins). Missing or unreadable `.TXT` (older sessions, a
    hand-copied file) yields an empty dict: the date then falls back to today, as it always did."""
    meta: dict[str, str] = {}
    for key, value in read_txt(me):
        meta.setdefault(key, value)
    return meta


def _int(value: str | None, default: int = 0) -> int:
    try:
        return int(value) if value is not None else default
    except ValueError:
        return default


def session_health(pairs: list[tuple[str, str]]) -> dict:
    """What the recorder says went wrong during the session (R2.6): audible audio lost, where, and why it stopped.

    `drop_<stream>=start,length,peak` are in samples of that stream; peak 0 means only silence was lost. The
    recorder logs at most 32 events per stream, so `events_logged` below `events` means the list is partial
    and `lost_s` (from `dropped_audible`, which counts everything) is the figure to trust.
    Returns {} when there is no `.TXT` or nothing to report."""
    if not pairs:
        return {}
    meta: dict[str, str] = {}
    for k, v in pairs:
        meta.setdefault(k, v)
    rate = _int(meta.get("rate"), 0) or 48000
    events = []
    for key, value in pairs:
        m = re.fullmatch(r"drop_(me|others)", key)
        parts = value.split(",")
        if m and len(parts) == 3 and all(x.strip().isdigit() for x in parts):
            start, length, peak = (int(x) for x in parts)
            if peak > 0:  # lost silence is not worth a warning
                events.append({"stream": m.group(1), "at_s": round(start / rate, 1),
                               "lost_s": round(length / rate, 2), "peak": peak})
    lost_s = round(_int(meta.get("dropped_audible")) / rate, 2)
    if not lost_s and events:   # older firmware without dropped_audible
        lost_s = round(sum(e["lost_s"] for e in events), 2)
    stop = meta.get("stop_reason", "")
    health = {"lost_s": lost_s, "events": events}
    if stop and stop != "normal":
        health["stop_reason"] = stop
    return health if (lost_s > 0 or "stop_reason" in health) else {}


def health_warnings(health: dict) -> list[str]:
    """Front-matter lines for `session_health` (empty when the session was clean)."""
    out = []
    if health.get("lost_s", 0) > 0:
        where = ", ".join(f"{e['stream']} {e['lost_s']:g} s at {fmt_time(e['at_s'])}" for e in health["events"][:5])
        more = len(health["events"]) - 5
        detail = f" ({where}{f', +{more} more' if more > 0 else ''})" if where else ""
        out.append(f"warning: {health['lost_s']:g} s of audio lost{detail}")
    if health.get("stop_reason"):
        out.append(f"warning: recording stopped early ({health['stop_reason']})")
    return out


def session_date(meta: dict[str, str]) -> str | None:
    """The recording's own date (`start=YYYY-MM-DDTHH:MM:SS`, local time on the device), if it has one."""
    start = meta.get("start", "")
    if not re.match(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$", start):
        return None
    return start[:10]


def clock_note(meta: dict[str, str]) -> str | None:
    """One line about how good the device clock was, for the log (empty when the session has no stamp)."""
    start_unix = meta.get("start_unix", "")
    if not start_unix.isdigit() or int(start_unix) <= 0:
        return None
    source, err = meta.get("clock_source", "?"), meta.get("clock_err_s", "?")
    return f"start {meta.get('start')} (clock {source}, error {err} s)"


# --------------------------------------------------------------------------- audio analysis

def report_progress(stage: str, message: str, **details) -> None:
    """Emit a flushed, machine-readable progress event for supervising agents."""
    event = {"stage": stage, "message": message, **details}
    print(f"PROGRESS {json.dumps(event, ensure_ascii=False)}", flush=True)


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, check=True, **kw)


def duration_s(path: Path) -> float:
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
               "-of", "default=nw=1:nk=1", str(path)]).stdout.strip()
    return float(out)


def frame_levels(path: Path) -> list[float]:
    """RMS level in dBFS of consecutive 100 ms frames (digital silence -> -120)."""
    n = int(16000 * FRAME_S)
    af = f"aresample=16000,asetnsamples=n={n}:p=0,astats=metadata=1:reset=1," \
         "ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-"
    res = subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-i", str(path), "-af", af,
                          "-f", "null", "-"], capture_output=True, text=True, check=True)
    levels = []
    for line in res.stdout.splitlines():
        if "RMS_level=" in line:
            v = line.split("=", 1)[1].strip()
            levels.append(-120.0 if v in ("-inf", "nan") else max(float(v), -120.0))
    return levels


def noise_adaptive_threshold(levels: list[float], margin_db: float = 8.0) -> float:
    """Speech threshold: 10th percentile of frame levels plus a margin, kept in a sane range."""
    if not levels:
        return -50.0
    s = sorted(levels)
    p10 = s[int(0.10 * (len(s) - 1))]
    return min(max(p10 + margin_db, -65.0), -35.0)


def active_regions(levels: list[float], threshold_db: float, min_speech_s: float = 0.2,
                   merge_gap_s: float = 0.6, pad_s: float = 0.3) -> list[tuple[float, float]]:
    """Time ranges (start, end) in seconds where the level exceeds the threshold."""
    regions: list[list[float]] = []
    start = None
    for i, lv in enumerate(levels + [-120.0]):
        t = i * FRAME_S
        if lv > threshold_db and start is None:
            start = t
        elif lv <= threshold_db and start is not None:
            if t - start >= min_speech_s:
                regions.append([start, t])
            start = None
    merged: list[list[float]] = []
    for r in regions:
        if merged and r[0] - merged[-1][1] <= merge_gap_s:
            merged[-1][1] = r[1]
        else:
            merged.append(r)
    total = len(levels) * FRAME_S
    return [(max(0.0, a - pad_s), min(total, b + pad_s)) for a, b in merged]


def overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def keep_voiced(segments: list[Segment], regions: list[tuple[float, float]],
                min_fraction: float = 0.4) -> list[Segment]:
    """Drop segments that do not overlap detected speech (typical Whisper hallucinations)."""
    kept = []
    for s in segments:
        dur = max(s.end - s.start, 1e-6)
        covered = sum(overlap(s.start, s.end, a, b) for a, b in regions)
        if covered / dur >= min_fraction:
            kept.append(s)
    return kept


def clip_to_regions(segments: list[Segment], regions: list[tuple[float, float]]) -> list[Segment]:
    """Trim each segment to the speech actually present. whisper.cpp tends to start a segment at
    the edge of its 30 s window, long before the first word."""
    out = []
    for s in segments:
        hits = [(a, b) for a, b in regions if overlap(s.start, s.end, a, b) > 0]
        if not hits:
            continue
        out.append(Segment(max(s.start, hits[0][0]), min(s.end, hits[-1][1]), s.text, s.speaker,
                           conf=s.conf, lang=s.lang))
    return out


CHUNK_PACK_SPEECH_S = 25.0   # speech per chunk when pieces are stitched (one 30 s encoder window)
CHUNK_MAX_SPAN_S = 120.0     # ...and the longest stretch of the recording one chunk may span
STITCH_GAP_S = 0.08          # silence between stitched pieces: shorter than the VAD's 100 ms split, so it
                             # strips nothing and the stitched time maps back to the recording exactly

Piece = tuple[float, float]


def build_chunk_groups(regions: list[Piece], levels: list[float], max_s: float = 28.0, join_gap_s: float = 1.5,
                       min_s: float = 0.4, pack_speech_s: float = 0.0,
                       max_span_s: float = CHUNK_MAX_SPAN_S) -> list[list[Piece]]:
    """Group speech regions into chunks for the ASR; a chunk is a list of pieces of the recording.

    Regions closer than `join_gap_s` form one piece; a piece longer than `max_s` is cut at the quietest
    frame near the limit so a word is rarely split. Every chunk costs one whisper encoder pass over a 30 s
    window, however little speech is in it, so many short chunks are slow (a conversation with a pause every
    few seconds made one chunk per utterance). With `pack_speech_s` > 0 neighbouring pieces share a chunk
    while their speech adds up to at most that many seconds and the chunk spans at most `max_span_s`;
    `cut_group` then joins them with the silences removed and `map_back` restores the times."""
    joined: list[list[float]] = []
    for a, b in regions:
        if joined and a - joined[-1][1] <= join_gap_s:
            joined[-1][1] = b
        else:
            joined.append([a, b])
    pieces: list[Piece] = []
    for a, b in joined:
        while b - a > max_s:
            lo, hi = int((a + max_s - 6.0) / FRAME_S), int((a + max_s) / FRAME_S)
            window = levels[lo:hi] or [0.0]
            cut = (lo + window.index(min(window))) * FRAME_S
            pieces.append((a, cut))
            a = cut
        pieces.append((a, b))
    pieces = [(a, b) for a, b in pieces if b - a >= min_s]
    if pack_speech_s <= 0:
        return [[pc] for pc in pieces]
    groups: list[list[Piece]] = []
    speech = 0.0
    for a, b in pieces:
        if groups and speech + (b - a) <= pack_speech_s and b - groups[-1][0][0] <= max_span_s:
            groups[-1].append((a, b))
            speech += b - a
        else:
            groups.append([(a, b)])
            speech = b - a
    return groups


def build_chunks(regions: list[Piece], levels: list[float], **kw) -> list[Piece]:
    """`build_chunk_groups` as plain (start, end) spans: the first piece's start to the last piece's end."""
    return [(g[0][0], g[-1][1]) for g in build_chunk_groups(regions, levels, **kw)]


def group_table(group: list[Piece], gap_s: float = STITCH_GAP_S) -> list[tuple[float, float, float]]:
    """[(start inside the stitched file, start in the recording, end in the recording)] per piece."""
    table, pos = [], 0.0
    for a, b in group:
        table.append((pos, a, b))
        pos += (b - a) + gap_s
    return table


def map_back(t: float, table: list[tuple[float, float, float]], prefer: str = "next") -> float:
    """Time `t` of the stitched file as a time of the recording. Inside a gap `prefer` says which piece the
    time belongs to ("next": a segment start, "prev": a segment end)."""
    for i, (pos, a, b) in enumerate(table):
        length = b - a
        if t <= pos + length:
            if t >= pos:
                return a + (t - pos)
            return a if prefer == "next" or i == 0 else table[i - 1][2]   # in the gap before this piece
    return table[-1][2]


def cut_group(wav: Path, group: list[Piece], dst: Path, gap_s: float = STITCH_GAP_S) -> None:
    """Write the pieces of `group` from `wav` to `dst`, one after another with `gap_s` of silence between."""
    if len(group) == 1:
        a, b = group[0]
        run(["ffmpeg", "-hide_banner", "-v", "error", "-y", "-ss", f"{a:.3f}", "-t", f"{b - a:.3f}",
             "-i", str(wav), "-c:a", "pcm_s16le", str(dst)])
        return
    parts, labels = [], []
    for i, (a, b) in enumerate(group):
        parts.append(f"[0:a]atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS[p{i}]")
        labels.append(f"[p{i}]")
        if i < len(group) - 1:
            parts.append(f"anullsrc=r=16000:cl=mono,atrim=duration={gap_s:.3f},asetpts=PTS-STARTPTS[g{i}]")
            labels.append(f"[g{i}]")
    parts.append("".join(labels) + f"concat=n={len(labels)}:v=0:a=1[out]")
    run(["ffmpeg", "-hide_banner", "-v", "error", "-y", "-i", str(wav), "-filter_complex", ";".join(parts),
         "-map", "[out]", "-c:a", "pcm_s16le", str(dst)])


def split_by_weights(seg: Segment, bounds: list[tuple[float, float]]) -> list[Segment]:
    """Cut one segment that spans several pieces of the recording into one segment per piece. `bounds` are the
    (start, end) times the segment covers in each piece. Words are shared out in proportion to the speech
    time in each piece, with each cut moved to a nearby sentence end when there is one."""
    words = seg.text.split()
    if len(bounds) == 1 or len(words) < len(bounds):
        return [Segment(bounds[0][0], bounds[-1][1], seg.text, seg.speaker, seg.conf, seg.lang)]
    weights = [max(e - st, 0.001) for st, e in bounds]
    total = sum(weights)
    cuts, last, acc = [], 0, 0.0
    for k, w in enumerate(weights[:-1]):
        acc += w
        want = round(len(words) * acc / total)
        reach = max(2, int(len(words) * w / total * 0.35))
        cand = [i for i in range(max(last + 1, want - reach), min(len(words) - (len(weights) - k - 1), want + reach) + 1)
                if words[i - 1][-1:] in ".!?…"]
        cut = min(cand, key=lambda i: abs(i - want)) if cand else min(max(want, last + 1), len(words) - (len(weights) - k - 1))
        cuts.append(cut)
        last = cut
    out, prev = [], 0
    for (st, e), cut in zip(bounds, cuts + [len(words)]):
        out.append(Segment(st, e, " ".join(words[prev:cut]), seg.speaker, seg.conf, seg.lang))
        prev = cut
    return out


def place_segment(seg: Segment, table: list[tuple[float, float, float]]) -> list[Segment]:
    """A segment in stitched-file time as segment(s) in recording time (split where it crosses a piece)."""
    s0 = map_back(seg.start, table, "next")
    e0 = map_back(seg.end, table, "prev")
    bounds = []
    for _pos, a, b in table:
        lo, hi = max(s0, a), min(e0, b)
        if hi - lo > 0.05:
            bounds.append((lo, hi))
    if not bounds:
        bounds = [(s0, max(e0, s0))]
    return split_by_weights(seg, bounds)


# --------------------------------------------------------------------------- ASR backends

# Phrases Whisper tends to invent out of noise (or out of a short piece decoded in the wrong language:
# a Russian "Ага" comes out as "Mm-hmm"). Dropped only when the segment is very short, so a real "bye"
# at the end of a call (a short segment too) is the price; a longer sentence is never touched.
HALLUCINATIONS = {"bye", "thank you", "thanks", "thanks for watching", "you", "okay", "ok", "so",
                  "продолжение следует", "спасибо", "пока", "до свидания",
                  "gracias", "danke", "obrigado", "merci",
                  "i dont know", "well be right back", "i appreciate it", "wow", "конец"}
# Listening sounds are not hallucinations: they are handled by the backchannel policy (`apply_backchannels`).
# What is left of them after the confidence, script and bleed filters is real, or at least harmless.
BACKCHANNELS = {"mm", "mmm", "mhm", "mhmm", "mmhmm", "mmhm", "hmm", "uh", "huh", "uhhuh", "yeah", "yep",
                "aha", "ага", "угу", "ммм", "мм", "хм"}   # not "да"/"yes"/"right": those can be an answer
BACKCHANNEL_MAX_S = 1.5
BACKCHANNEL_MAX_WORDS = 3
BACKCHANNEL_REACH_S = 15.0   # inline: the other speaker's turn that ended at most this long before
# Whisper was trained on subtitled video and, given noise or a forced language, signs its work:
# "Субтитры создавал DimaTorzok", "Редактор субтитров А.Семкин Корректор А.Егорова". It is confident
# about these (token probability 0.8-0.95), so the confidence gate cannot catch them.
SUBTITLE_CREDITS = re.compile(r"субтитры\s+(создавал|сделал|подготовил|предоставил)|редактор субтитров|"
                              r"корректор\s+[А-ЯЁA-Z]\.|dimatorzok|"
                              r"subtitles?\s+(by|made|created)|amara\.org|translated by", re.I)
CREDITS_MAX_S = 8.0        # a real sentence about subtitles is longer than a credit line
CREDITS_MAX_WORDS = 10
SHORT_SEGMENT_S = 2.0
LOW_CONF_MAX_S = 3.0       # only short segments are judged by confidence: long ones have context
FOREIGN_CONF = 0.7         # a short segment in the wrong script is kept when whisper is this sure of it
CYRILLIC_LANGS = {"ru", "uk", "be", "bg", "sr", "mk"}


def is_hallucination(text: str, duration_s: float) -> bool:
    plain = re.sub(r"[^\w\s]", "", text.lower()).strip()
    return duration_s <= SHORT_SEGMENT_S and plain in HALLUCINATIONS


def script_mismatch(text: str, dominant_lang: str) -> bool:
    """True when the text is in another writing system than the session's main language
    (no Cyrillic letters in a Russian session; Cyrillic or CJK letters in a Latin-script one)."""
    letters = [c for c in text if c.isalpha()]
    if not letters or not dominant_lang or dominant_lang in ("und", "auto"):
        return False
    cyr = sum("Ѐ" <= c <= "ӿ" for c in letters)
    lat = sum(c.isascii() or "À" <= c <= "ɏ" for c in letters)
    if dominant_lang in CYRILLIC_LANGS:
        return cyr == 0
    return lat == 0


def drop_reason(s: Segment, dominant_lang: str, min_conf: float) -> str | None:
    """Why a segment should be dropped, or None to keep it."""
    dur = s.end - s.start
    if is_hallucination(s.text, dur):
        return "hallucination"
    if dur <= CREDITS_MAX_S and len(s.text.split()) <= CREDITS_MAX_WORDS and SUBTITLE_CREDITS.search(s.text):
        return "subtitle-credit"
    if dur <= LOW_CONF_MAX_S and s.conf < min_conf:
        return "low-confidence"
    if dur <= LOW_CONF_MAX_S and s.conf < FOREIGN_CONF and len(s.text.split()) <= 4 \
            and script_mismatch(s.text, dominant_lang):
        return "foreign-script"
    return None


def filter_segments(segments: list[Segment], dominant_lang: str,
                    min_conf: float) -> tuple[list[Segment], list[tuple[Segment, str]]]:
    kept: list[Segment] = []
    dropped: list[tuple[Segment, str]] = []
    prev: Segment | None = None
    for s in segments:
        reason = drop_reason(s, dominant_lang, min_conf)
        if reason is None and prev is not None and s.text.strip().lower() == prev.text.strip().lower() \
                and s.start - prev.end < 1.0 and s.end - s.start <= LOW_CONF_MAX_S:
            reason = "repeat"  # whisper loops on a short sound: "Ага. Ага. Ага."
        if reason:
            dropped.append((s, reason))
        else:
            kept.append(s)
            prev = s
    return kept, dropped


NON_SPEECH = re.compile(r"^\s*[\[\(\*].*[\]\)\*]\s*$")


def prepare_for_asr(src: Path, dst: Path, normalize: bool) -> None:
    af = "highpass=f=80"
    if normalize:
        af += ",loudnorm=I=-20:LRA=11:TP=-3"
    run(["ffmpeg", "-hide_banner", "-v", "error", "-y", "-i", str(src), "-af", af,
         "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(dst)])


def find_whisper_cli() -> str:
    for cand in (os.environ.get("WHISPER_CLI"), "whisper-cli", "whisper-cpp"):
        if cand and shutil.which(cand):
            return cand
    raise SystemExit("whisper-cli not found. Install it with: brew install whisper-cpp")


def model_path(name_or_path: str) -> Path:
    p = Path(name_or_path).expanduser()
    if p.exists():
        return p
    p = MODEL_DIR / f"ggml-{name_or_path}.bin"
    if not p.exists():
        raise SystemExit(f"model {name_or_path!r} not found at {p}; download it with:\n"
                         f"  python3 {Path(sys.argv[0]).name} --download-model {name_or_path}")
    return p


def download_model(name: str) -> Path:
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    dst = MODEL_DIR / f"ggml-{name}.bin"
    if dst.exists():
        print(f"already there: {dst}")
        return dst
    url = (VAD_URL if name.startswith("silero") else MODEL_URL).format(name=name)
    print(f"downloading {url}")
    tmp = dst.with_suffix(".part")
    with urllib.request.urlopen(url) as r, open(tmp, "wb") as f:
        total = int(r.headers.get("Content-Length", 0))
        got = 0
        while chunk := r.read(1 << 20):
            f.write(chunk)
            got += len(chunk)
            if total:
                print(f"\r  {got / 1e6:7.1f} / {total / 1e6:.1f} MB", end="", flush=True)
    tmp.rename(dst)
    print(f"\nsaved {dst}")
    return dst


def segment_confidence(item: dict) -> float:
    """Mean token probability of one whisper.cpp segment (`-ojf`); special tokens `[_TT_..]` are skipped."""
    ps = [tk["p"] for tk in item.get("tokens", []) if "p" in tk and not tk.get("text", "").startswith("[_")]
    return sum(ps) / len(ps) if ps else 1.0


def parse_whisper_cpp_json(data: dict, speaker: str) -> tuple[list[Segment], str]:
    """Segments of one whisper.cpp JSON (hallucination filtering happens later, see `filter_segments`)."""
    lang = data.get("result", {}).get("language", "")
    segs = []
    for item in data.get("transcription", []):
        text = item.get("text", "").strip()
        if not text or NON_SPEECH.match(text) or not any(ch.isalnum() for ch in text):
            continue
        off = item["offsets"]
        segs.append(Segment(off["from"] / 1000.0, off["to"] / 1000.0, text, speaker,
                            conf=segment_confidence(item), lang=lang))
    return segs, lang


LANG_FIX_MAX_S = 6.0       # a piece this short has too little audio for a reliable language guess
LANG_FIX_MIN_SHARE = 0.6   # ...and only when one language clearly dominates the stream


def pick_lang_fixes(piece_langs: list[str], piece_chars: list[int], piece_len_s: list[float],
                    max_s: float = LANG_FIX_MAX_S, min_share: float = LANG_FIX_MIN_SHARE) -> tuple[str, list[int]]:
    """Dominant language of a stream (by amount of text) and the indexes of short pieces that were
    detected as something else. A genuinely multilingual stream (no clear winner) is left alone."""
    weight: dict[str, int] = {}
    for lg, n in zip(piece_langs, piece_chars):
        if lg:
            weight[lg] = weight.get(lg, 0) + n
    total = sum(weight.values())
    if not total:
        return "", []
    dominant = max(weight, key=weight.get)
    if weight[dominant] / total < min_share:
        return dominant, []
    return dominant, [i for i, (lg, ln) in enumerate(zip(piece_langs, piece_len_s))
                      if lg and lg != dominant and ln <= max_s]


def _whisper_run(files: list[Path], model: str, lang: str, threads: int, vad_threshold: float,
                 extra: tuple[str, ...] = ()) -> None:
    cmd = [find_whisper_cli(), "-m", str(model_path(model)), "-l", lang, "-ojf", "-np", "-t", str(threads),
           "-sns", "-mc", "0", *extra]
    vad = MODEL_DIR / f"ggml-{VAD_NAME}.bin"
    if vad.exists():  # Silero VAD: tones, clicks and room noise are not sent to the decoder
        cmd += ["--vad", "--vad-model", str(vad), "-vt", str(vad_threshold)]
    else:
        print(f"  note: no VAD model; run --download-model {VAD_NAME} to suppress hallucinations on non-speech")
    for f in files:
        cmd += ["-f", str(f)]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise SystemExit(f"whisper-cli failed:\n{res.stderr[-2000:]}")


SPILL_MAX_WORDS = 2         # a word or two...
SPILL_CHARS_PER_S = 20.0    # ...squeezed into an impossibly short time (speech is about 12-15 letters/s)
SPILL_REACH_S = 0.35        # ...at the very start of a piece


def repair_spill(segs: list[Segment], table: list[tuple[float, float, float]]) -> list[Segment]:
    """Put back words that whisper timed into the next stitched piece although they end the previous one.

    Pieces are joined with only 0.08 s of silence, and whisper's segment boundaries are often a few tenths
    of a second late, so the last word of an utterance ("...встречу по | проекту.") lands at the start of
    the next piece, which can be minutes later and another speaker. Such a fragment is recognisable: one or
    two words ending a sentence, crammed into a fraction of a second at a piece start, right after a
    segment that stops mid-sentence. It is appended to that segment."""
    starts = [a for _pos, a, _b in table[1:]]
    out: list[Segment] = []
    for s in sorted(segs, key=lambda x: x.start):
        words = s.text.split()
        dur = max(s.end - s.start, 0.01)
        prev = out[-1] if out else None
        if (prev is not None and 0 < len(words) <= SPILL_MAX_WORDS and s.text.rstrip()[-1:] in ".!?…"
                and len(s.text.strip()) / dur > SPILL_CHARS_PER_S
                and any(0 <= s.start - a <= SPILL_REACH_S and prev.end <= a for a in starts)
                and prev.text.rstrip()[-1:] not in ".!?…"):
            out[-1] = Segment(prev.start, prev.end, prev.text.rstrip() + " " + s.text.strip(), prev.speaker,
                              min(prev.conf, s.conf), prev.lang)
            continue
        out.append(s)
    return out


def _collect(group: list[Piece], f: Path, speaker: str) -> tuple[str, list[Segment]]:
    out = next((c for c in (Path(str(f) + ".json"), f.with_suffix(".json")) if c.exists()), None)
    if out is None:  # the VAD found no speech in this chunk
        return "", []
    part, chunk_lang = parse_whisper_cpp_json(json.loads(out.read_text(encoding="utf-8")), speaker)
    table = group_table(group)
    placed: list[Segment] = []
    for x in part:
        placed += place_segment(x, table)
    return chunk_lang, repair_spill(placed, table)


def transcribe_whisper_batch(items: list[tuple[Path, list[list[Piece]], str]], model: str, lang: str,
                             threads: int, work: Path, vad_threshold: float = 0.15, lang_fix: bool = True,
                             extra: tuple[str, ...] = ()) -> dict[str, tuple[list[Segment], str]]:
    """Cut each prepared 16 kHz mono wav into its chunks and transcribe the chunks of ALL streams in ONE
    whisper-cli run: the model (about 9 s to load) is read once instead of once per stream.
    `items` is [(wav, chunks, speaker)]; returns {speaker: (segments, language)}. The language is
    detected per chunk.

    With `lang == "auto"` and `lang_fix`, short chunks whose detected language differs from their
    stream's dominant one are decoded again in that language (a short Russian "Ага" is otherwise often
    heard as English "Mm-hmm"); streams that need the same language share one extra run."""
    files: dict[str, list[Path]] = {}
    all_files: list[Path] = []
    for wav, chunks, speaker in items:
        files[speaker] = []
        for k, group in enumerate(chunks):
            f = work / f"{speaker}_{k:04d}.wav"
            cut_group(wav, group, f)
            files[speaker].append(f)
        all_files += files[speaker]
    if all_files:
        _whisper_run(all_files, model, lang, threads, vad_threshold, extra)
    results = {sp: [_collect(c, f, sp) for c, f in zip(chunks, files[sp])] for _w, chunks, sp in items}

    if lang == "auto" and lang_fix:
        redo_by_lang: dict[str, list[tuple[str, int]]] = {}
        for _w, chunks, sp in items:
            res = results[sp]
            dominant, redo = pick_lang_fixes([r[0] for r in res], [sum(len(x.text) for x in r[1]) for r in res],
                                             [sum(b - a for a, b in g) for g in chunks])
            for i in redo:
                redo_by_lang.setdefault(dominant, []).append((sp, i))
        chunk_of = {sp: chunks for _w, chunks, sp in items}
        for dominant, todo in redo_by_lang.items():
            _whisper_run([files[sp][i] for sp, i in todo], model, dominant, threads, vad_threshold, extra)
            for sp, i in todo:
                results[sp][i] = _collect(chunk_of[sp][i], files[sp][i], sp)
            print(f"  re-decoded {len(todo)} short piece(s) as '{dominant}'")

    out: dict[str, tuple[list[Segment], str]] = {}
    for _w, _c, sp in items:
        segs: list[Segment] = []
        weight: dict[str, int] = {}
        for chunk_lang, part in results[sp]:
            segs += part
            if chunk_lang:
                weight[chunk_lang] = weight.get(chunk_lang, 0) + sum(len(x.text) for x in part)
        out[sp] = (segs, max(weight, key=weight.get) if weight else "")
    return out


def transcribe_whisper_cpp(wav: Path, chunks: list[list[Piece]], speaker: str, model: str, lang: str,
                           threads: int, work: Path, vad_threshold: float = 0.15,
                           lang_fix: bool = True, extra: tuple[str, ...] = ()) -> tuple[list[Segment], str]:
    """One stream, one whisper-cli run (see `transcribe_whisper_batch`)."""
    return transcribe_whisper_batch([(wav, chunks, speaker)], model, lang, threads, work, vad_threshold,
                                    lang_fix, extra)[speaker]


def transcribe_stub(regions: list[tuple[float, float]], speaker: str) -> tuple[list[Segment], str]:
    """No ASR: one placeholder per detected speech region. For testing the pipeline."""
    return [Segment(a, b, "[speech]", speaker) for a, b in regions], "und"


# --------------------------------------------------------------------------- bleed gate (R2.1)

# The microphone picks up the host's audio (speakers instead of headphones, or a loud room), and then the
# "me" stream holds the other participants' words. Two independent signals decide that a microphone
# segment is really the host: it is much quieter than this speaker usually is while the host talks, or its
# text is what the host stream says at the same time (echo transcribes to the same words; room noise with
# echo transcribes to invented but plausible ones, which the level rule catches).
BLEED_MARGIN_DB = 10.0     # a "me" segment this far below the speaker's own level is bleed
BLEED_FLOOR_DB = 6.0       # ...or this close to the microphone's own noise floor while the host talks
BLEED_SIMILARITY = 0.7     # ...or whose words are this much of what the host says at the same time
BLEED_MIN_TOKENS = 3       # short overlaps ("да" / "yes") are not evidence of anything


def percentile(values: list[float], q: float) -> float | None:
    """Nearest-rank percentile, biased upwards; rounding up matters for the two-value case, where
    `int(q * (n - 1))` would return the quiet value and call it the speaker's loud level."""
    if not values:
        return None
    s = sorted(values)
    return s[min(math.ceil(q * (len(s) - 1)), len(s) - 1)]


def region_db(levels: list[float], regions: list[tuple[float, float]]) -> list[float]:
    """Mean level of each speech region in dBFS: the level of the speaker, not of the file."""
    out = []
    for a, b in regions:
        i = int(a / FRAME_S)
        j = max(int(b / FRAME_S), i + 1)
        frames = levels[i:j] or [-120.0]
        out.append(sum(frames) / len(frames))
    return out


def text_containment(a: str, b: str) -> float:
    """How much of the shorter text is present in the longer one (0..1), ignoring case, punctuation and
    ё/е (whisper writes either). Containment rather than similarity: an echo line is usually contained in
    a segment that also holds the speaker's own words, so a Jaccard score would miss it."""
    def tokens(s: str) -> set[str]:
        return set(re.findall(r"\w+", s.casefold().replace("ё", "е")))
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / min(len(ta), len(tb))


def span_db(levels: list[float], a: float, b: float) -> float | None:
    """Mean level of one time span, or None when it holds no frame."""
    i = int(a / FRAME_S)
    j = max(int(b / FRAME_S), i + 1)
    frames = levels[i:j]
    return sum(frames) / len(frames) if frames else None


def bleed_filter(me_segments: list[Segment], ot_segments: list[Segment],
                 me_regions: list[tuple[float, float]], me_region_db: list[float],
                 ot_regions: list[tuple[float, float]], margin_db: float = BLEED_MARGIN_DB,
                 similarity: float = BLEED_SIMILARITY,
                 min_tokens: int = BLEED_MIN_TOKENS,
                 me_levels: list[float] | None = None) -> tuple[list[Segment], list[tuple[Segment, str]]]:
    """Drop microphone segments that are the host's audio. Returns (kept, [(segment, reason)])."""
    def overlap(a0: float, a1: float, b0: float, b1: float) -> float:
        return max(0.0, min(a1, b1) - max(a0, b0))

    # The speaker's own level. Regions where the host is silent are the clean reference, but a session
    # where the host talks nearly all the time (a played video, R0016) has none, and a median over those
    # same regions would then be a median of bleed. Three clean regions are enough to trust them; below
    # that the whole stream is used. A high percentile either way: own speech is the loudest thing in the
    # microphone stream, so a stream that is half bleed must not drag the reference down.
    own = [db for (a, b), db in zip(me_regions, me_region_db)
           if sum(overlap(a, b, c, d) for c, d in ot_regions) / max(b - a, 1e-6) < 0.2]
    pool = own if len(own) >= 3 else me_region_db
    reference = percentile(pool, 0.8)
    floor = percentile(me_levels, 0.10) if me_levels else None

    kept: list[Segment] = []
    dropped: list[tuple[Segment, str]] = []
    for s in me_segments:
        dur = max(s.end - s.start, 1e-6)
        if not any(overlap(s.start, s.end, c, d) >= 0.5 * dur for c, d in ot_regions):
            kept.append(s)
            continue
        # The level of the segment's own span, not of the region around it: a region merges the host's
        # echo with the speaker's own words, which hides exactly the quiet part the rule is looking for.
        db = (span_db(me_levels, s.start, s.end) if me_levels else None)
        if db is None:
            mid = 0.5 * (s.start + s.end)
            db = next((db for (a, b), db in zip(me_regions, me_region_db) if a <= mid <= b), None)
        if db is not None and floor is not None and db <= floor + BLEED_FLOOR_DB:
            # Nothing but room noise passes through the microphone: whatever was decoded there was
            # invented (this is the R0016 video case, where the whole stream is bleed and the reference
            # level is therefore useless).
            dropped.append((s, "bleed-floor"))
            continue
        if reference is not None and db is not None and db < reference - margin_db:
            dropped.append((s, "bleed-level"))
            continue
        duplicate = False
        for o in ot_segments:
            if overlap(s.start, s.end, o.start, o.end) < 0.5 * dur:
                continue
            short = min(len(re.findall(r"\w+", s.text)), len(re.findall(r"\w+", o.text)))
            if short >= min_tokens and text_containment(s.text, o.text) >= similarity:
                duplicate = True
                break
        if duplicate:
            dropped.append((s, "bleed-duplicate"))
        else:
            kept.append(s)
    return kept, dropped


# --------------------------------------------------------------------------- merge / output

TURN_MAX_S = 60.0       # R2.7: a continuous run of one speaker is cut into turns of at most this long...
TURN_MAX_WORDS = 150    # ...or this many words


def _words(text: str) -> int:
    return len(text.split())


def _split_run(run: list[Segment], max_s: float, max_words: int) -> list[list[Segment]]:
    """Cut one speaker's run of segments into pieces within the limits, at the longest pause that leaves
    a piece within them (ties go to the later cut, which keeps pieces long)."""
    def fits(part: list[Segment]) -> bool:
        return part[-1].end - part[0].start <= max_s and sum(_words(x.text) for x in part) <= max_words
    if len(run) < 2 or fits(run):
        return [run]
    best, best_gap = None, -1.0
    for i in range(1, len(run)):
        if fits(run[:i]) and run[i].start - run[i - 1].end >= best_gap:
            best, best_gap = i, run[i].start - run[i - 1].end
    if best is None:  # even the first segment alone is over the limit: cut right after it
        best = 1
    return [run[:best]] + _split_run(run[best:], max_s, max_words)


def _split_long_segment(seg: Segment, max_s: float, max_words: int) -> list[Segment]:
    """A single segment above the limits (whisper gave no pause to cut at): cut at sentence ends, else at
    word boundaries, with the time shared out in proportion to the words."""
    words = seg.text.split()
    dur = seg.end - seg.start
    if len(words) <= 1 or (dur <= max_s and len(words) <= max_words):
        return [seg]
    parts = max(math.ceil(dur / max_s), math.ceil(len(words) / max_words))
    target = len(words) / parts
    cuts, last = [], 0
    for k in range(1, parts):
        want = round(target * k)
        # nearest sentence end within a third of a part of the ideal cut, else the ideal cut itself
        window = range(max(last + 1, want - int(target / 3)), min(len(words), want + int(target / 3)) + 1)
        ends = [i for i in window if words[i - 1][-1:] in ".!?…"]
        cut = min(ends, key=lambda i: abs(i - want)) if ends else want
        if last < cut < len(words):
            cuts.append(cut)
            last = cut
    out, prev = [], 0
    for cut in cuts + [len(words)]:
        a = seg.start + dur * prev / len(words)
        b = seg.start + dur * cut / len(words)
        out.append(Segment(a, b, " ".join(words[prev:cut]), seg.speaker, seg.conf, seg.lang))
        prev = cut
    return out


def _lang_of(parts: list[Segment]) -> str:
    """The language with most speech time among the parts (ties: first seen)."""
    weight: dict[str, float] = {}
    for x in parts:
        if x.lang:
            weight[x.lang] = weight.get(x.lang, 0.0) + max(x.end - x.start, 0.001)
    return max(weight, key=weight.get) if weight else ""


def is_backchannel(s: Segment) -> bool:
    """A short listening sound ("Mm-hmm", "Ага", "Yeah"): at most 3 words, all of them fillers, up to 1.5 s."""
    if s.end - s.start > BACKCHANNEL_MAX_S:
        return False
    words = re.sub(r"[^\w\s]", " ", s.text.lower()).split()   # "Mm-hmm." -> ["mm", "hmm"]
    return 0 < len(words) <= BACKCHANNEL_MAX_WORDS and all(w in BACKCHANNELS for w in words)


def apply_backchannels(segments: list[Segment], policy: str, own_gap_s: float = 2.0
                       ) -> tuple[list[Segment], list[tuple[Segment, str]]]:
    """Apply the backchannel policy before turns are built (R2.2, P8).

    `keep`: nothing changes. `drop`: listening sounds are removed (reported as dropped, reason
    "backchannel"). `inline`: they are folded into the other speaker's turn as `_(mm-hmm)_`, so they no
    longer cut that speaker's run in two. A filler the speaker says inside their own speech (another
    segment of theirs within `own_gap_s`) is just a word and is never touched. Returns
    (segments, dropped)."""
    if policy == "keep":
        return list(segments), []
    ordered = sorted(segments, key=lambda x: (x.start, x.end))
    listening: list[Segment] = []
    rest: list[Segment] = []
    for i, s in enumerate(ordered):
        own = any(o is not s and o.speaker == s.speaker and not is_backchannel(o)
                  and o.start - s.end <= own_gap_s and s.start - o.end <= own_gap_s for o in ordered)
        (listening if is_backchannel(s) and not own else rest).append(s)
    if policy == "drop":
        return rest, [(s, "backchannel") for s in listening]
    # inline: attach to the latest segment of another speaker that started before the filler
    attached: dict[int, list[str]] = {}
    for s in listening:
        host = None
        for r in rest:
            if r.speaker != s.speaker and r.start <= s.start and s.start - r.end <= BACKCHANNEL_REACH_S:
                if host is None or r.start >= host.start:
                    host = r
        if host is None:
            rest.append(s)      # nobody to fold it into: it stays a turn of its own
        else:
            attached.setdefault(id(host), []).append(s.text.strip().rstrip(".!?…,").lower() or s.text.strip())
    out = []
    for r in rest:
        extra = attached.get(id(r))
        if extra:
            r = Segment(r.start, r.end, r.text + " " + " ".join(f"_({x})_" for x in extra), r.speaker, r.conf, r.lang)
        out.append(r)
    return out, []


def merge_turns(segments: list[Segment], max_gap_s: float = 2.0, max_s: float = TURN_MAX_S,
                max_words: int = TURN_MAX_WORDS) -> list[Segment]:
    """Sort by start; join consecutive segments of the same speaker when the gap is small, then cut every
    run that exceeds `max_s` seconds or `max_words` words (R2.7). Each turn keeps its own start time and
    the language most of its speech was in."""
    runs: list[list[Segment]] = []
    for s in sorted(segments, key=lambda x: (x.start, x.end)):
        if runs and runs[-1][-1].speaker == s.speaker and s.start - runs[-1][-1].end <= max_gap_s:
            runs[-1].append(s)
        else:
            runs.append([s])
    out: list[Segment] = []
    for run in runs:
        flat = [piece for seg in run for piece in _split_long_segment(seg, max_s, max_words)]
        for part in _split_run(flat, max_s, max_words):
            out.append(Segment(part[0].start, max(x.end for x in part), " ".join(x.text for x in part),
                               part[0].speaker, conf=min(x.conf for x in part), lang=_lang_of(part)))
    return out


LANG_MIN_SHARE = 0.05   # a language below this share of speech time is not listed in the header


def language_shares(segments: list[Segment]) -> dict[str, float]:
    """Share of speech time per language (R2.8), largest first, languages below `LANG_MIN_SHARE` left out."""
    weight: dict[str, float] = {}
    for x in segments:
        if x.lang and x.lang != "und":
            weight[x.lang] = weight.get(x.lang, 0.0) + max(x.end - x.start, 0.0)
    total = sum(weight.values())
    if total <= 0:
        return {}
    shares = {k: v / total for k, v in sorted(weight.items(), key=lambda kv: -kv[1])}
    kept = {k: v for k, v in shares.items() if v >= LANG_MIN_SHARE}
    return kept or dict(list(shares.items())[:1])


def format_languages(shares: dict[str, float]) -> str:
    """`ru` for one language, `ru 91%, en 9%` for several."""
    if len(shares) <= 1:
        return next(iter(shares), "")
    return ", ".join(f"{k} {round(v * 100)}%" for k, v in shares.items())


TAIL_MAX_WPM = 15.0      # words per minute below which the end of a recording is "not a conversation"
TAIL_MIN_S = 120.0       # the quiet end has to last at least this long
TAIL_EARLIEST = 0.6      # ...and may not start in the first 60 % of the recording
TAIL_SNAP_GAP_S = 10.0   # start the tail after a pause, not in the middle of the closing words


def split_tail(turns: list[Segment], duration: float, max_wpm: float = TAIL_MAX_WPM, min_s: float = TAIL_MIN_S,
               earliest: float = TAIL_EARLIEST, snap_gap_s: float = TAIL_SNAP_GAP_S
               ) -> tuple[list[Segment], list[Segment]]:
    """Split off the sparse end of a recording (the session is over, the recorder keeps running) so that
    its noise and stray words do not pass for part of the conversation. Nothing is deleted: the tail is
    only moved under its own heading. Returns (body, tail); the tail is empty when there is none."""
    words = [len(t.text.split()) for t in turns]
    suffix, best = 0, None
    for i in range(len(turns) - 1, -1, -1):
        suffix += words[i]
        span = duration - turns[i].start
        if span < min_s:
            continue
        if turns[i].start < earliest * duration:
            break
        if suffix / (span / 60.0) < max_wpm:
            best = i  # keep walking back: the earliest start that still has a sparse suffix wins
    if best is None:
        return turns, []
    for j in range(max(best, 1), len(turns)):
        if turns[j].start - turns[j - 1].end >= snap_gap_s:
            return turns[:j], turns[j:]
    return turns[:best], turns[best:]


def fmt_time(t: float) -> str:
    t = int(t)
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60:02d}:{t % 60:02d}"


def speaker_order(turns: list[Segment], names: dict[str, str]) -> list[str]:
    """Display names of the speakers in order of first appearance."""
    out: list[str] = []
    for t in sorted(turns, key=lambda x: x.start):
        n = names.get(t.speaker, t.speaker)
        if n not in out:
            out.append(n)
    return out


def render_markdown(turns: list[Segment], name: str, date: str, duration: float, language: str,
                    names: dict[str, str], tail: list[Segment] | None = None,
                    warnings: list[str] | None = None, speakers: list[str] | None = None) -> str:
    head = ["---", f"title: Запись {name}", f"date: {date}", f"duration: {fmt_time(duration)}",
            f"language: {language or 'unknown'}", f"source: {name}"]
    if speakers:
        head.append("speakers: [" + ", ".join(speakers) + "]")
    head += list(warnings or [])
    if tail:
        head.append(f"tail_from: {fmt_time(tail[0].start)}")
    lines = head + ["tags: [myplaud, transcript]", "---", "", f"# Запись {name}", ""]
    if not turns:
        lines.append("_Речь не обнаружена._")
    for t in turns:
        lines.append(f"**[{fmt_time(t.start)}] {names.get(t.speaker, t.speaker)}:** {t.text}")
        lines.append("")
    if tail:
        lines += ["## Хвост (после основной части)", "",
                  "_Редкая речь в конце записи: разговор, судя по плотности, окончен. Ничего не удалено._", ""]
        for t in tail:
            lines.append(f"**[{fmt_time(t.start)}] {names.get(t.speaker, t.speaker)}:** {t.text}")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


# --------------------------------------------------------------------------- diarization

def diarize_targets(mode: str, has_others: bool) -> list[str]:
    """Which streams to split into speakers. `auto`: the host stream when there is one (several remote
    participants), else the microphone (a room in a dictation / doctor-visit session)."""
    if mode == "off":
        return []
    if mode == "auto":
        return ["others"] if has_others else ["me"]
    if mode == "both":
        return ["me", "others"] if has_others else ["me"]
    if mode == "others" and not has_others:
        return []
    return [mode]


def label_speakers(stream: str, clusters: list[int], matched: dict[int, tuple[str, float]], owner: int | None,
                   me_name: str, base: str, next_number: int) -> tuple[dict[int, str], int]:
    """Display names for one stream's clusters: an enrolled voice gets its name ("me" -> `me_name`), the
    owner cluster of the microphone stream gets `me_name`, everyone else `base N` (numbered across the
    whole note) or just `base` when they are the only unnamed person in a host-only diarization."""
    names: dict[int, str] = {}
    for k in clusters:
        if k in matched:
            names[k] = me_name if matched[k][0] == "me" else matched[k][0]
        elif stream == "me" and k == owner and me_name not in names.values():
            names[k] = me_name
    unnamed = [k for k in clusters if k not in names]
    for k in unnamed:
        names[k] = f"{base} {next_number}"
        next_number += 1
    return names, next_number


def diarize_streams(streams: dict[str, Path], segs_by_stream: dict[str, list[Segment]],
                    levels_by_stream: dict[str, list[float]], targets: list[str], args, work: Path,
                    stage_s: dict[str, dict[str, float]]) -> tuple[dict[str, list[Segment]], dict[str, str], dict]:
    """Split the target streams into speakers. Returns (segments by stream with per-speaker ids like
    `others#2`, display names of those ids, a report for the JSON)."""
    import diarize as dz
    profiles = dz.load_profiles()
    names: dict[str, str] = {}
    report: dict = {"engine": f"sherpa-onnx, {dz.EMBEDDING_NAME}", "threshold": args.diar_threshold,
                    "profiles": sorted(profiles), "streams": {}}
    number = 1
    out = dict(segs_by_stream)
    extractor = None
    for stream in targets:
        if stream not in streams or not segs_by_stream.get(stream):
            continue
        t0 = time.perf_counter()
        report_progress("diarization", f"Finding speakers in {stream}", speaker=stream)
        wav16 = work / f"diar-{stream}.wav"
        prepare_for_asr(streams[stream], wav16, normalize=False)
        samples = dz.read_wav16k(wav16)
        n = args.speakers_me if (stream == "me" and "others" in targets) else args.speakers
        turns = dz.diarize(samples, num_speakers=n, threshold=args.diar_threshold, threads=args.threads)
        if not turns:
            continue
        spans = dz.turn_spans(turns)
        clusters = sorted(spans)
        if extractor is None and profiles:
            extractor = dz._extractor(args.threads)
        centroids = {k: c for k in clusters
                     if profiles and (c := dz.embedding(samples, spans[k], args.threads, extractor)) is not None}
        matched = dz.match_profiles(centroids, profiles) if profiles else {}
        owner, owner_by = None, None
        if stream == "me":
            owner = next((k for k, (nm, _s) in matched.items() if nm == "me"), None)
            owner_by = "voice profile" if owner is not None else None
            if owner is None:
                owner = dz.pick_owner(dz.cluster_levels(turns, levels_by_stream[stream], FRAME_S))
                owner_by = "loudest speaker" if owner is not None else None
        display, number = label_speakers(stream, clusters, matched, owner, args.me_name, args.speaker_label, number)
        if stream == "others" and len(clusters) == 1 and not matched:
            display = {clusters[0]: args.speaker_label}   # one remote person: no number
            number -= 1
        ids = {k: f"{stream}#{k + 1}" for k in clusters}
        for k in clusters:
            names[ids[k]] = display[k]
        assigned, n_split = dz.assign(segs_by_stream[stream], turns, lambda k: ids[k], split_by_weights)
        out[stream] = assigned
        talk = dz.speaker_time(turns)
        stage_s[stream]["diarize"] = time.perf_counter() - t0
        report["streams"][stream] = {
            "speakers": len(clusters), "turns": len(turns), "split_segments": n_split,
            "owner": ids[owner] if owner is not None else None, "owner_by": owner_by,
            "clusters": {ids[k]: {"name": display[k], "speech_s": round(talk.get(k, 0.0), 1),
                                  **({"profile": matched[k][0], "similarity": matched[k][1]} if k in matched else {})}
                         for k in clusters}}
        who = ", ".join(f"{display[k]} {talk.get(k, 0):.0f} s" for k in clusters)
        print(f"  {stream}: {len(clusters)} speaker(s): {who}" + (f"; owner by {owner_by}" if owner_by else "")
              + (f"; {n_split} segment(s) split at a speaker change" if n_split else ""))
    # Rename "Собеседник 1, 2, ..." in order of first appearance with --speaker-names.
    if args.speaker_names:
        wanted = [x.strip() for x in args.speaker_names.split(",") if x.strip()]
        auto = [n for n in speaker_order([s for v in out.values() for s in v], names)
                if re.fullmatch(re.escape(args.speaker_label) + r"( \d+)?", n)]
        rename = dict(zip(auto, wanted))
        names = {k: rename.get(v, v) for k, v in names.items()}
        for c in (c for st in report["streams"].values() for c in st["clusters"].values()):
            c["name"] = rename.get(c["name"], c["name"])
    return out, names, report


def learn_owner_voice(me_wav: Path, me_segs: list[Segment], work: Path, threads: int) -> str | None:
    """Update the owner's voice profile from the microphone stream of a two-stream session (only the owner
    talks into it; the bleed gate has already removed the host's words). Returns a log line or None."""
    import diarize as dz
    spans = [(s.start, s.end) for s in me_segs if s.end - s.start >= 1.0]
    if sum(b - a for a, b in spans) < 10.0:
        return None
    wav16 = work / "voice-me.wav"
    prepare_for_asr(me_wav, wav16, normalize=False)
    emb = dz.embedding(dz.read_wav16k(wav16), spans, threads)
    if emb is None:
        return None
    p = dz.save_profile("me", emb, sum(b - a for a, b in spans))
    return f"  voice profile 'me' updated ({p})"


def enroll_voice(name: str, wav: Path, threads: int) -> int:
    import diarize as dz
    if why := dz.unavailable():
        raise SystemExit(why)
    with tempfile.TemporaryDirectory() as td:
        wav16 = Path(td) / "enroll.wav"
        prepare_for_asr(wav, wav16, normalize=False)
        samples = dz.read_wav16k(wav16)
    emb = dz.embedding(samples, [(0.0, len(samples) / 16000)], threads)
    if emb is None:
        raise SystemExit(f"{wav}: not enough speech for a voice profile (need at least 2 s)")
    p = dz.save_profile(name, emb, len(samples) / 16000, update=False)
    print(f"enrolled '{name}' from {wav} -> {p}")
    return 0


def list_voices() -> int:
    import diarize as dz
    d = dz.voices_dir()
    files = sorted(d.glob("*.json")) if d.exists() else []
    if not files:
        print(f"no voice profiles in {d}")
    for p in files:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        stale = "" if data.get("model") == dz.EMBEDDING_NAME else "  (other embedding model: ignored)"
        print(f"{data.get('name', p.stem)}: {data.get('sessions', 1)} session(s), "
              f"{data.get('speech_s', 0)} s, updated {data.get('updated', '?')}{stale}")
    return 0


def rerender(json_path: Path, renames: list[str], out: Path | None) -> int:
    """Write the note again from a run's JSON with changed speaker names: no audio, no ASR."""
    data = json.loads(json_path.read_text(encoding="utf-8"))
    names: dict[str, str] = dict(data.get("speakers") or {})
    for r in renames:
        old, sep, new = r.partition("=")
        if not sep or not new.strip():
            raise SystemExit(f"--rename wants OLD=NEW, got {r!r}")
        hits = [k for k, v in names.items() if v == old.strip() or k == old.strip()]
        if not hits:
            raise SystemExit(f"no speaker {old!r}; speakers: {', '.join(names.values())}")
        for k in hits:
            names[k] = new.strip()
    fields = {f for f in Segment.__dataclass_fields__}
    turns = [Segment(**{k: v for k, v in t.items() if k in fields}) for t in data.get("turns", [])]
    for t in turns:
        names.setdefault(t.speaker, t.speaker)
    tail_from = data.get("tail_from")
    body = [t for t in turns if tail_from is None or t.start < tail_from]
    tail = [t for t in turns if tail_from is not None and t.start >= tail_from]
    name = data["session"]
    date = data.get("date") or dt.date.today().isoformat()
    shares = data.get("languages") or {}
    speakers = speaker_order(turns, names)
    md = (out or json_path.parent) / f"{date} {name}.md"
    md.write_text(render_markdown(body, name, date, data.get("duration", 0.0), format_languages(shares), names,
                                  tail, health_warnings(data.get("health") or {}),
                                  speakers if len(speakers) > 1 or data.get("diarization") else None),
                  encoding="utf-8")
    data["speakers"] = {k: names[k] for k in data.get("speakers") or {}}
    json_path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"wrote {md}")
    report_progress("complete", "Note written again", session=name, markdown=str(md), json=str(json_path),
                    speakers=speakers)
    return 0


# --------------------------------------------------------------------------- main

def pack_speech_s(args) -> float:
    """Packing needs the Silero VAD to remove the silences inside a chunk; without it, no packing."""
    if args.pack_speech_s <= 0 or not (MODEL_DIR / f"ggml-{VAD_NAME}.bin").exists():
        return 0.0
    return args.pack_speech_s


def whisper_extra(args) -> tuple[str, ...]:
    """Decoder flags passed straight to whisper-cli (`-bs`, `-nf`); empty means whisper.cpp's own defaults."""
    extra: list[str] = []
    if args.beam_size:
        extra += ["-bs", str(args.beam_size)]
    if args.no_fallback:
        extra.append("-nf")
    return tuple(extra)


def timing_line(timings: dict) -> str:
    """One log line: wall time, real-time factor and where the time went, per stream."""
    stages = "; ".join(f"{sp}: " + ", ".join(f"{k} {v:.1f}" for k, v in st.items())
                       for sp, st in timings["stages_s"].items())
    rtf = f", {timings['rtf']:.2f}x real time" if timings.get("rtf") else ""
    mode = "parallel" if timings.get("parallel") else "one run" if timings.get("batched") else "sequential"
    return f"  time: {timings['total_s']:.1f} s{rtf} ({mode} streams, {timings['streams_wall_s']:.1f} s); {stages}"


@dataclass
class StreamPlan:
    """Everything known about one stream before it is decoded."""
    speaker: str
    levels: list[float]
    regions: list[tuple[float, float]]
    wav: Path | None = None                       # prepared 16 kHz mono file (whisper backend only)
    chunks: list[list[Piece]] | None = None


def plan_stream(path: Path, speaker: str, args, work: Path, timing: dict[str, float]) -> StreamPlan:
    """Level analysis, speech regions, and (for whisper) the prepared audio and its chunks."""
    t0 = time.perf_counter()
    report_progress("analysis", f"Analyzing {speaker} audio", speaker=speaker)
    levels = frame_levels(path)
    # With the VAD the level gate only has to skip silence, so it can sit closer to the noise floor.
    have_vad = args.backend != "stub" and (MODEL_DIR / f"ggml-{VAD_NAME}.bin").exists()
    thr = args.threshold_db if args.threshold_db is not None else \
        noise_adaptive_threshold(levels, margin_db=4.0 if have_vad else 8.0)
    regions = active_regions(levels, thr)
    speech_s = sum(b - a for a, b in regions)
    print(f"  {speaker}: threshold {thr:.1f} dBFS, {len(regions)} speech regions, {speech_s:.1f} s of speech")
    timing["analysis"] = time.perf_counter() - t0
    plan = StreamPlan(speaker, levels, regions)
    if regions and args.backend != "stub":
        report_progress("preparation", f"Preparing {speaker} audio", speaker=speaker)
        t1 = time.perf_counter()
        plan.wav = work / f"{speaker}.wav"
        prepare_for_asr(path, plan.wav, normalize=not args.no_normalize)
        plan.chunks = build_chunk_groups(regions, levels, pack_speech_s=pack_speech_s(args))
        timing["prepare"] = time.perf_counter() - t1
    return plan


def finish_stream(plan: StreamPlan, segs: list[Segment], lang: str, args, timing: dict[str, float]
                  ) -> tuple[list[Segment], str, list, list, list]:
    """Drop what is outside detected speech, then the artifact filter. Same return as `process_stream`."""
    speaker, regions = plan.speaker, plan.regions
    t1 = time.perf_counter()
    dropped: list[tuple[Segment, str]] = []
    if args.backend != "stub":
        before = len(segs)
        segs = clip_to_regions(keep_voiced(segs, regions), regions)
        if before != len(segs):
            print(f"  {speaker}: dropped {before - len(segs)} segment(s) outside detected speech")
        if not args.keep_artifacts:
            segs, dropped = filter_segments(segs, lang, args.min_conf)
            if dropped:
                by_reason: dict[str, int] = {}
                for _s, why in dropped:
                    by_reason[why] = by_reason.get(why, 0) + 1
                print(f"  {speaker}: filtered {len(dropped)} segment(s): "
                      + ", ".join(f"{k} {v}" for k, v in sorted(by_reason.items())))
        if not segs:
            lang = ""  # whatever Whisper detected on non-speech is not a language
    timing["filter"] = time.perf_counter() - t1
    return segs, lang, regions, dropped, plan.levels


def process_stream(path: Path, speaker: str, args, work: Path, timing: dict[str, float] | None = None
                   ) -> tuple[list[Segment], str, list, list, list]:
    """One stream end to end. Returns (segments, language, speech regions, dropped, frame levels) where
    dropped is [(segment, reason)] and the levels are the 100 ms frame levels the regions came from.
    `timing`, when given, receives the seconds spent per stage: analysis, prepare, decode, filter."""
    timing = timing if timing is not None else {}
    plan = plan_stream(path, speaker, args, work, timing)
    if not plan.regions:
        return [], "", plan.regions, [], plan.levels
    if args.backend == "stub":
        segs, lang = transcribe_stub(plan.regions, speaker)
    else:
        t1 = time.perf_counter()
        report_progress("transcription", f"Transcribing {speaker} ({len(plan.chunks)} chunks)",
                        speaker=speaker, chunks=len(plan.chunks))
        segs, lang = transcribe_whisper_cpp(plan.wav, plan.chunks, speaker, args.model, args.lang, args.threads,
                                            work, args.vad_threshold, lang_fix=not args.no_lang_fix,
                                            extra=whisper_extra(args))
        timing["decode"] = time.perf_counter() - t1
        report_progress("transcription", f"Finished {speaker} transcription", speaker=speaker,
                        chunks=len(plan.chunks), segments=len(segs))
    return finish_stream(plan, segs, lang, args, timing)


def process_streams_batched(streams: list[tuple[Path, str]], args, work: Path, stage_s: dict[str, dict[str, float]]
                            ) -> list[tuple[str, tuple]]:
    """All streams through ONE whisper-cli run: plan each, decode every chunk together, finish each.
    The decode time is shared by the streams, so it is booked under "decode" of the first stream and the
    others show 0 (the total is what it cost)."""
    plans = []
    for p_, sp in streams:
        w = work / sp
        w.mkdir()
        plans.append(plan_stream(p_, sp, args, w, stage_s[sp]))
    todo = [(pl.wav, pl.chunks, pl.speaker) for pl in plans if pl.regions]
    decoded: dict[str, tuple[list[Segment], str]] = {}
    t1 = time.perf_counter()
    if todo:
        report_progress("transcription", "Transcribing " + " + ".join(sp for _w, _c, sp in todo)
                        + f" ({sum(len(c) for _w, c, _s in todo)} chunks, one run)")
        decoded = transcribe_whisper_batch(todo, args.model, args.lang, args.threads, work, args.vad_threshold,
                                           lang_fix=not args.no_lang_fix, extra=whisper_extra(args))
    spent = time.perf_counter() - t1
    for i, pl in enumerate(plans):
        stage_s[pl.speaker]["decode"] = spent if i == 0 else 0.0
    out = []
    for pl in plans:
        if not pl.regions:
            out.append((pl.speaker, ([], "", pl.regions, [], pl.levels)))
            continue
        segs, lang = decoded[pl.speaker]
        out.append((pl.speaker, finish_stream(pl, segs, lang, args, stage_s[pl.speaker])))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("session", nargs="?", help="R0004, R0004ME.WAV or a path; default: newest on the card")
    ap.add_argument("--dir", type=Path, help="folder with the WAV files (default: the SD card, then cwd)")
    ap.add_argument("--out", type=Path, default=None, help=f"output folder (default: {DEFAULT_OUT})")
    ap.add_argument("--backend", choices=["whisper-cpp", "stub"], default="whisper-cpp")
    ap.add_argument("--model", default=DEFAULT_MODEL, help="ggml model name or path (default: %(default)s)")
    ap.add_argument("--lang", default="auto", help="auto, ru, pl, en ... (default: auto)")
    ap.add_argument("--threads", type=int, default=max(os.cpu_count() or 4, 4))
    ap.add_argument("--threshold-db", type=float, help="fixed speech threshold in dBFS (default: adaptive)")
    ap.add_argument("--vad-threshold", type=float, default=0.15,
                    help="Silero VAD sensitivity, lower = more sensitive (default: %(default)s)")
    ap.add_argument("--no-normalize", action="store_true", help="skip loudness normalisation before ASR")
    ap.add_argument("--no-lang-fix", action="store_true",
                    help="do not re-decode short pieces detected in a minority language")
    ap.add_argument("--min-conf", type=float, default=0.3,
                    help="drop segments up to %.0f s whose mean token probability is below this (default: %%(default)s)"
                         % LOW_CONF_MAX_S)
    ap.add_argument("--keep-artifacts", action="store_true",
                    help="keep likely hallucinations / low-confidence segments (they are listed in the JSON otherwise)")
    ap.add_argument("--no-tail", action="store_true", help="do not set the sparse end of the recording apart")
    ap.add_argument("--no-bleed-gate", action="store_true",
                    help="keep microphone speech that is really the host's audio (echo, speakers)")
    ap.add_argument("--bleed-margin", type=float, default=BLEED_MARGIN_DB,
                    help="a microphone segment this many dB below the speaker's own level is bleed "
                         "(default: %(default)s)")
    ap.add_argument("--bleed-similarity", type=float, default=BLEED_SIMILARITY,
                    help="...or whose words overlap the host's this much (default: %(default)s)")
    ap.add_argument("--backchannels", choices=["inline", "drop", "keep"], default="inline",
                    help="short listening sounds (mm-hmm, ага): fold into the other speaker's turn as _(mm-hmm)_, "
                         "drop, or keep as turns of their own (default: %(default)s)")
    ap.add_argument("--beam-size", type=int, default=0,
                    help="whisper beam size; 1 = greedy decoding, faster (default: whisper.cpp's 5)")
    ap.add_argument("--no-fallback", action="store_true",
                    help="no temperature fallback in the decoder: faster, removes repetition loops")
    ap.add_argument("--separate-runs", action="store_true",
                    help="one whisper-cli run per stream instead of one for both (loads the model twice)")
    ap.add_argument("--pack-speech-s", type=float, default=CHUNK_PACK_SPEECH_S,
                    help="pack up to this many seconds of speech into one ASR chunk across pauses; every chunk "
                         "costs a full encoder pass, so fewer is faster. 0 = one chunk per stretch of speech "
                         "(default: %(default)s, needs the VAD model)")
    ap.add_argument("--parallel", action="store_true",
                    help="process the microphone and host streams side by side with split threads "
                         "(opt-in: on an M3 it measured no faster than one after the other)")
    ap.add_argument("--max-turn-s", type=float, default=TURN_MAX_S,
                    help="cut a speaker's run into turns of at most this many seconds (default: %(default)s)")
    ap.add_argument("--max-turn-words", type=int, default=TURN_MAX_WORDS,
                    help="...or this many words (default: %(default)s)")
    ap.add_argument("--me-name", default="Я")
    ap.add_argument("--others-name", default="Остальные",
                    help="label of the host stream when it is not split into speakers (default: %(default)s)")
    ap.add_argument("--diarize", choices=["auto", "others", "me", "both", "off"], default="auto",
                    help="split streams into speakers: auto = the host stream, or the microphone in a dictation "
                         "session (default: %(default)s; needs sherpa-onnx, else auto falls back to off)")
    ap.add_argument("--speakers", type=int, default=None,
                    help="number of speakers in the diarized stream when known (default: estimated)")
    ap.add_argument("--speakers-me", type=int, default=None,
                    help="number of speakers in the microphone stream with --diarize both (default: estimated)")
    ap.add_argument("--diar-threshold", type=float, default=0.7,
                    help="clustering threshold: higher = fewer speakers (default: %(default)s)")
    ap.add_argument("--speaker-label", default="Собеседник",
                    help="label for people found by diarization, numbered (default: %(default)s)")
    ap.add_argument("--speaker-names", default=None,
                    help="comma-separated names for Собеседник 1, 2, ... in order of first appearance")
    ap.add_argument("--no-learn-voice", action="store_true",
                    help="do not update the owner's voice profile from this session's microphone stream")
    ap.add_argument("--enroll", nargs=2, metavar=("NAME", "WAV"),
                    help="store a voice profile for NAME from a clip of them speaking, and exit")
    ap.add_argument("--list-voices", action="store_true", help="list stored voice profiles and exit")
    ap.add_argument("--rerender", type=Path, metavar="JSON",
                    help="write the note again from a previous run's .json (no ASR), e.g. with --rename, and exit")
    ap.add_argument("--rename", action="append", default=[], metavar="OLD=NEW",
                    help="with --rerender: change a speaker's display name (repeatable)")
    ap.add_argument("--date", default=None,
                    help="date for the note (default: the session's own start from its .TXT, else today)")
    ap.add_argument("--download-model", metavar="NAME",
                    help="download a ggml model (or 'diarization' for the speaker models) and exit")
    args = ap.parse_args(argv)

    if args.download_model:
        if args.download_model == "diarization":
            import diarize as dz
            dz.download_models()
        else:
            download_model(args.download_model)
        return 0
    if args.list_voices:
        return list_voices()
    if args.rerender:
        return rerender(args.rerender, args.rename, args.out)
    args.out = args.out or DEFAULT_OUT
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            raise SystemExit(f"{tool} not found (brew install ffmpeg)")
    if args.enroll:
        return enroll_voice(args.enroll[0], Path(args.enroll[1]), args.threads)

    t_start = time.perf_counter()
    me, others, name = find_pair(args.session, args.dir)
    report_progress("starting", f"Found recording {name}", session=name)
    print(f"{name}: {me}" + (f" + {others.name}" if others else " (dictation, microphone only)"))
    txt = read_txt(me)
    meta = session_meta(me)
    health = session_health(txt)
    warnings = health_warnings(health)
    for w in warnings:
        print(f"  {w}")
    if note := clock_note(meta):
        print(f"  {note}")
    date = args.date or session_date(meta) or dt.date.today().isoformat()
    duration = max(duration_s(me), duration_s(others) if others else 0)
    names = {"me": args.me_name, "others": args.others_name}

    all_dropped: list[tuple[Segment, str]] = []
    me_segs: list[Segment] = []
    ot_segs: list[Segment] = []
    me_regions: list[tuple[float, float]] = []
    me_levels: list[float] = []
    ot_levels: list[float] = []
    ot_regions: list[tuple[float, float]] = []
    streams = [(p_, sp) for p_, sp in ((me, "me"), (others, "others")) if p_ is not None]
    stage_s: dict[str, dict[str, float]] = {sp: {} for _p, sp in streams}
    # The two streams are independent, so they can run side by side (threads shared out between them). Measured
    # on an M3 (specs/M2-proposals.md, P9) that is not faster: each decode stretches to fill the time. Opt-in.
    parallel = len(streams) > 1 and args.parallel
    # One whisper-cli run for both streams reads the model once; the per-stream path (or --parallel) pays the
    # model load per stream. The stub backend has nothing to batch.
    batched = len(streams) > 1 and not args.parallel and not args.separate_runs and args.backend != "stub"
    t_decode = time.perf_counter()
    with tempfile.TemporaryDirectory() as td:
        def job(item):
            p_, sp = item
            a = copy.copy(args)
            if parallel:
                a.threads = max(args.threads // len(streams), 2)
            work = Path(td) / sp
            work.mkdir()
            return sp, process_stream(p_, sp, a, work, stage_s[sp])
        if batched:
            outcomes = process_streams_batched(streams, args, Path(td), stage_s)
        elif parallel:
            with ThreadPoolExecutor(max_workers=len(streams)) as pool:
                outcomes = list(pool.map(job, streams))
        else:
            outcomes = [job(item) for item in streams]
    for speaker, (segs, _lang, regions, dropped, levels) in outcomes:
        all_dropped += dropped
        if speaker == "me":
            me_segs, me_regions, me_levels = segs, regions, levels
        else:
            ot_segs, ot_regions, ot_levels = segs, regions, levels
    streams_wall_s = time.perf_counter() - t_decode
    report_progress("postprocessing", "Merging streams and filtering segments")
    if me_segs and ot_regions and not args.no_bleed_gate:
        me_segs, bleed = bleed_filter(me_segs, ot_segs, me_regions, region_db(me_levels, me_regions),
                                      ot_regions, args.bleed_margin, args.bleed_similarity,
                                      me_levels=me_levels)
        if bleed:
            bleed_reasons: dict[str, int] = {}
            for _s, why in bleed:
                bleed_reasons[why] = bleed_reasons.get(why, 0) + 1
            print(f"  bleed: dropped {len(bleed)} microphone segment(s): "
                  + ", ".join(f"{k} {v}" for k, v in sorted(bleed_reasons.items())))
            all_dropped += bleed

    # Speaker diarization: split a stream that holds several people into one label per person.
    targets = diarize_targets(args.diarize, others is not None)
    learn = others is not None and bool(me_segs) and not args.no_learn_voice and "me" not in targets
    diar_report = None
    why = None
    if targets or learn:
        import diarize as dz
        why = dz.unavailable()
        if why and targets:
            if args.diarize != "auto":
                raise SystemExit(f"diarization: {why}")
            print(f"  note: speaker diarization off: {why}")
        if why:
            targets, learn = [], False
    if targets or learn:
        t_diar = time.perf_counter()
        with tempfile.TemporaryDirectory() as td:
            if targets:
                segs_map, diar_names, diar_report = diarize_streams(
                    {"me": me, **({"others": others} if others else {})}, {"me": me_segs, "others": ot_segs},
                    {"me": me_levels, "others": ot_levels}, targets, args, Path(td), stage_s)
                me_segs, ot_segs = segs_map["me"], segs_map.get("others", [])
                names.update(diar_names)
                diar_report["seconds"] = round(time.perf_counter() - t_diar, 2)
            if learn:
                try:
                    if line := learn_owner_voice(me, me_segs, Path(td), args.threads):
                        print(line)
                except Exception as e:      # a profile update must never cost the transcript
                    print(f"  note: voice profile not updated: {e}")
    all_segments = me_segs + ot_segs
    turn_input, bc_dropped = apply_backchannels(all_segments, args.backchannels)
    all_dropped += bc_dropped
    if bc_dropped:
        print(f"  backchannels: dropped {len(bc_dropped)}")
    turns = merge_turns(turn_input, max_s=args.max_turn_s, max_words=args.max_turn_words)
    shares = language_shares(all_segments)
    language = format_languages(shares)
    dominant = next(iter(shares), "")
    body, tail = (turns, []) if args.no_tail else split_tail(turns, duration)
    if tail:
        print(f"  tail: {len(tail)} turn(s) from {fmt_time(tail[0].start)} set apart")

    total_s = time.perf_counter() - t_start
    timings = {"total_s": round(total_s, 2), "streams_wall_s": round(streams_wall_s, 2),
               "parallel": parallel, "batched": batched, "audio_s": round(duration, 1),
               "rtf": round(total_s / duration, 3) if duration else None,
               "stages_s": {sp: {k: round(v, 2) for k, v in st.items()} for sp, st in stage_s.items()}}
    print(timing_line(timings))
    args.out.mkdir(parents=True, exist_ok=True)
    report_progress("writing", "Writing transcript and JSON", session=name)
    md = args.out / f"{date} {name}.md"
    speakers = speaker_order(turns, names)
    md.write_text(render_markdown(body, name, date, duration, language, names, tail, warnings,
                                  speakers if len(speakers) > 1 or diar_report else None), encoding="utf-8")
    (args.out / f"{name}.json").write_text(
        json.dumps({"session": name, "date": date, "duration": duration, "language": dominant,
                    "languages": {k: round(v, 3) for k, v in shares.items()},
                    "health": health,
                    "speakers": {sid: names.get(sid, sid) for sid in
                                 dict.fromkeys(t.speaker for t in sorted(turns, key=lambda x: x.start))},
                    "diarization": diar_report,
                    "timings": timings,
                    "tail_from": tail[0].start if tail else None,
                    "turns": [asdict(t) for t in turns],
                    "segments": [asdict(s) for s in sorted(all_segments, key=lambda x: x.start)],
                    "dropped": [dict(asdict(s), reason=why) for s, why in
                                sorted(all_dropped, key=lambda x: x[0].start)]},
                   ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"wrote {md}  ({len(turns)} turns)")
    report_progress("complete", "Transcription complete", session=name, turns=len(turns), markdown=str(md),
                    json=str(args.out / f"{name}.json"), speakers=speakers)
    return 0


if __name__ == "__main__":
    sys.exit(main())
