"""Speaker diarization for myPlaud streams: who spoke when, inside one WAV.

The device already separates "me" (microphone) from "others" (host audio). This module splits a stream
further when several people are in it: the remote participants of a call in the host stream, or everyone
in the room in a microphone-only (dictation / doctor visit) session.

Engine: sherpa-onnx offline diarization, all local and CPU-only: pyannote segmentation-3.0 finds speech and
speaker changes, a WeSpeaker ResNet34 (VoxCeleb) embedding describes each piece, and the pieces are
clustered. Models are about 35 MB, downloaded once (`--download-model diarization`) from the sherpa-onnx
GitHub releases; no account or token is needed.

Voice profiles (`MYPLAUD_VOICES`, default `~/.cache/myplaud/voices`): an embedding per known person. The
owner's profile ("me") is learnt from the microphone stream of two-stream sessions, where only the owner
speaks; it lets a microphone-only session tell the owner from the others. More people can be enrolled
from a clip (`--enroll NAME WAV`), and are then named in every session where they are recognised. The
profiles are biometric data: they stay on this machine and are never part of the transcript.

Everything that needs numpy/sherpa-onnx is imported lazily, so `transcribe.py` keeps working with the
standard library alone when diarization is off.
"""

from __future__ import annotations

import json
import math
import os
import tarfile
import time
import urllib.request
import wave
from dataclasses import dataclass
from pathlib import Path

RELEASES = "https://github.com/k2-fsa/sherpa-onnx/releases/download"
SEGMENTATION_NAME = "sherpa-onnx-pyannote-segmentation-3-0"
SEGMENTATION_URL = f"{RELEASES}/speaker-segmentation-models/{SEGMENTATION_NAME}.tar.bz2"
EMBEDDING_NAME = "wespeaker_en_voxceleb_resnet34_LM.onnx"
EMBEDDING_URL = f"{RELEASES}/speaker-recongition-models/{EMBEDDING_NAME}"   # sic: the release tag is misspelt

# Chosen on a synthetic 4-speaker clip: every turn attributed correctly with this model at thresholds
# 0.6-0.8 (CAM++ and TitaNet only at one value), so the default has room on either side.
CLUSTER_THRESHOLD = 0.7
PROFILE_MATCH = 0.5        # cosine similarity above which a cluster is the enrolled person
PROFILE_MAX_SPEECH_S = 60  # audio used for one embedding (longest turns first)
LOUDEST_MARGIN_DB = 3.0    # mic-only without a profile: the owner is the cluster this much louder than the rest
SPLIT_MIN_SHARE = 0.75     # a segment whose main speaker has less of it than this is split at the turn change


def model_dir() -> Path:
    base = Path(os.environ.get("MYPLAUD_MODELS", Path.home() / ".cache" / "myplaud" / "models"))
    return base / "diarization"


def voices_dir() -> Path:
    return Path(os.environ.get("MYPLAUD_VOICES", Path.home() / ".cache" / "myplaud" / "voices"))


def segmentation_model() -> Path:
    return model_dir() / SEGMENTATION_NAME / "model.onnx"


def embedding_model() -> Path:
    return model_dir() / EMBEDDING_NAME


def unavailable() -> str | None:
    """Why diarization cannot run here (missing package or model), or None when it can."""
    try:
        import numpy  # noqa: F401
        import sherpa_onnx  # noqa: F401
    except ImportError:
        return ("the diarization packages are not installed; run: pip install sherpa-onnx numpy "
                "(or install the tool with the [diarize] extra)")
    missing = [p.name for p in (segmentation_model(), embedding_model()) if not p.exists()]
    if missing:
        return f"diarization model(s) missing ({', '.join(missing)}); run: --download-model diarization"
    return None


def _fetch(url: str, dst: Path) -> None:
    tmp = dst.with_name(dst.name + ".part")
    print(f"downloading {url}")
    with urllib.request.urlopen(url) as r, open(tmp, "wb") as f:
        while chunk := r.read(1 << 20):
            f.write(chunk)
    tmp.replace(dst)


def download_models() -> Path:
    """Fetch the segmentation and embedding models (about 35 MB) into the model folder."""
    d = model_dir()
    d.mkdir(parents=True, exist_ok=True)
    if not segmentation_model().exists():
        archive = d / f"{SEGMENTATION_NAME}.tar.bz2"
        _fetch(SEGMENTATION_URL, archive)
        with tarfile.open(archive) as tf:
            members = [m for m in tf.getmembers() if m.name.startswith(SEGMENTATION_NAME + "/")
                       and ".." not in Path(m.name).parts and (m.isfile() or m.isdir())]
            tf.extractall(d, members=members)
        archive.unlink()
    if not embedding_model().exists():
        _fetch(EMBEDDING_URL, embedding_model())
    print(f"diarization models in {d}")
    return d


# --------------------------------------------------------------------------- engine

@dataclass
class Turn:
    """One stretch of one speaker, as found by the diarizer (cluster index, not a name)."""
    start: float
    end: float
    speaker: int


def read_wav16k(path: Path):
    """A 16 kHz mono 16-bit WAV (the file `transcribe.py` prepares for whisper) as float32 samples."""
    import numpy as np
    with wave.open(str(path)) as w:
        if w.getframerate() != 16000 or w.getnchannels() != 1 or w.getsampwidth() != 2:
            raise ValueError(f"{path}: need 16 kHz mono 16-bit, got {w.getframerate()} Hz, "
                             f"{w.getnchannels()} ch, {8 * w.getsampwidth()} bit")
        data = w.readframes(w.getnframes())
    return np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0


def _diarizer(num_speakers: int | None, threshold: float, threads: int):
    import sherpa_onnx as so
    cfg = so.OfflineSpeakerDiarizationConfig(
        segmentation=so.OfflineSpeakerSegmentationModelConfig(
            pyannote=so.OfflineSpeakerSegmentationPyannoteModelConfig(model=str(segmentation_model())),
            num_threads=threads),
        embedding=so.SpeakerEmbeddingExtractorConfig(model=str(embedding_model()), num_threads=threads),
        clustering=so.FastClusteringConfig(num_clusters=num_speakers or -1, threshold=threshold),
        min_duration_on=0.3, min_duration_off=0.5)
    if not cfg.validate():
        raise RuntimeError("invalid diarization configuration (models damaged?)")
    return so.OfflineSpeakerDiarization(cfg)


def diarize(samples, num_speakers: int | None = None, threshold: float = CLUSTER_THRESHOLD,
            threads: int = 4) -> list[Turn]:
    """Speaker turns of a 16 kHz mono signal, clusters renumbered 0, 1, ... by first appearance."""
    if len(samples) < 16000:   # under a second: nothing to tell apart
        return []
    result = _diarizer(num_speakers, threshold, threads).process(samples).sort_by_start_time()
    order: dict[int, int] = {}
    turns = []
    for r in result:
        k = order.setdefault(r.speaker, len(order))
        turns.append(Turn(round(r.start, 3), round(r.end, 3), k))
    return turns


def _extractor(threads: int):
    import sherpa_onnx as so
    cfg = so.SpeakerEmbeddingExtractorConfig(model=str(embedding_model()), num_threads=threads)
    return so.SpeakerEmbeddingExtractor(cfg)


def embedding(samples, spans: list[tuple[float, float]], threads: int = 4, extractor=None) -> list[float] | None:
    """One L2-normalised embedding for the speech in `spans` (longest first, up to PROFILE_MAX_SPEECH_S)."""
    import numpy as np
    picked, total = [], 0.0
    for a, b in sorted(spans, key=lambda s: s[0] - s[1]):
        if total >= PROFILE_MAX_SPEECH_S:
            break
        piece = samples[int(a * 16000):int(b * 16000)]
        if len(piece) >= 8000:
            picked.append(piece)
            total += len(piece) / 16000
    if total < 2.0:
        return None
    ex = extractor or _extractor(threads)
    stream = ex.create_stream()
    stream.accept_waveform(16000, np.concatenate(picked))
    stream.input_finished()
    if not ex.is_ready(stream):
        return None
    v = np.array(ex.compute(stream), dtype=np.float64)
    n = float(np.linalg.norm(v))
    return (v / n).tolist() if n else None


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


# --------------------------------------------------------------------------- voice profiles

def load_profiles() -> dict[str, list[float]]:
    """Enrolled voices made with the current embedding model ({name: embedding})."""
    out = {}
    d = voices_dir()
    for p in sorted(d.glob("*.json")) if d.exists() else []:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("model") == EMBEDDING_NAME and data.get("embedding"):
            out[data.get("name") or p.stem] = data["embedding"]
    return out


def _profile_path(name: str) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in name) or "voice"
    return voices_dir() / f"{safe}.json"


def save_profile(name: str, emb: list[float], speech_s: float, update: bool = True) -> Path:
    """Store (or blend into) a voice profile. Repeated updates keep a running mean over sessions, so one
    noisy session cannot replace the voice."""
    p = _profile_path(name)
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p.parent, 0o700)
    except OSError:
        pass
    count, vec = 0, emb
    if update and p.exists():
        try:
            old = json.loads(p.read_text(encoding="utf-8"))
            if old.get("model") == EMBEDDING_NAME and old.get("embedding"):
                count = int(old.get("sessions", 1))
                vec = [(o * count + e) / (count + 1) for o, e in zip(old["embedding"], emb)]
                n = math.sqrt(sum(x * x for x in vec)) or 1.0
                vec = [x / n for x in vec]
        except (OSError, ValueError):
            count = 0
    data = {"name": name, "model": EMBEDDING_NAME, "sessions": count + 1, "speech_s": round(speech_s, 1),
            "updated": time.strftime("%Y-%m-%dT%H:%M:%S"), "embedding": vec}
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(p)
    return p


def match_profiles(centroids: dict[int, list[float]], profiles: dict[str, list[float]],
                   min_sim: float = PROFILE_MATCH) -> dict[int, tuple[str, float]]:
    """Greedy one-to-one matching of clusters to enrolled voices, best similarity first."""
    pairs = sorted(((cosine(c, v), k, name) for k, c in centroids.items() for name, v in profiles.items()),
                   reverse=True)
    out: dict[int, tuple[str, float]] = {}
    used: set[str] = set()
    for sim, k, name in pairs:
        if sim < min_sim:
            break
        if k in out or name in used:
            continue
        out[k] = (name, round(sim, 3))
        used.add(name)
    return out


# --------------------------------------------------------------------------- segments -> speakers

def turn_spans(turns: list[Turn]) -> dict[int, list[tuple[float, float]]]:
    spans: dict[int, list[tuple[float, float]]] = {}
    for t in turns:
        spans.setdefault(t.speaker, []).append((t.start, t.end))
    return spans


def speaker_time(turns: list[Turn]) -> dict[int, float]:
    out: dict[int, float] = {}
    for t in turns:
        out[t.speaker] = out.get(t.speaker, 0.0) + (t.end - t.start)
    return out


def _overlaps(start: float, end: float, turns: list[Turn]) -> dict[int, float]:
    got: dict[int, float] = {}
    for t in turns:
        ov = min(end, t.end) - max(start, t.start)
        if ov > 0:
            got[t.speaker] = got.get(t.speaker, 0.0) + ov
    return got


def _nearest(start: float, end: float, turns: list[Turn], reach_s: float = 1.5) -> int | None:
    best, gap = None, reach_s
    for t in turns:
        d = max(t.start - end, start - t.end, 0.0)
        if d <= gap:
            best, gap = t.speaker, d
    return best


def _bounds_in(start: float, end: float, turns: list[Turn]) -> list[tuple[float, float, int]]:
    """The segment's time cut where the speaker changes: [(start, end, speaker)], gaps given to a neighbour."""
    inside = sorted((max(start, t.start), min(end, t.end), t.speaker) for t in turns
                    if min(end, t.end) - max(start, t.start) > 0.2)
    merged: list[list] = []
    for a, b, k in inside:
        if merged and merged[-1][2] == k:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b, k])
    if not merged:
        return []
    merged[0][0], merged[-1][1] = start, end
    for left, right in zip(merged, merged[1:]):
        cut = (left[1] + right[0]) / 2
        left[1], right[0] = cut, cut
    return [(a, b, k) for a, b, k in merged if b > a]


def assign(segments: list, turns: list[Turn], label, split_fn) -> tuple[list, int]:
    """Give each ASR segment the speaker of the diarizer turns it overlaps.

    `label(k)` returns the speaker id for cluster k; `split_fn(seg, bounds)` is `transcribe.split_by_weights`
    (words shared out in proportion to time, cut at a sentence end nearby). A segment that clearly belongs
    to one cluster keeps its text whole; one that spans a speaker change is split there. A segment no
    turn overlaps goes to the nearest turn within 1.5 s, else it keeps its stream's speaker. Returns
    (segments, number split)."""
    from dataclasses import replace
    out, n_split = [], 0
    for seg in segments:
        got = _overlaps(seg.start, seg.end, turns)
        if not got:
            k = _nearest(seg.start, seg.end, turns)
            out.append(seg if k is None else replace(seg, speaker=label(k)))
            continue
        main = max(got, key=got.get)
        if got[main] / max(sum(got.values()), 1e-6) >= SPLIT_MIN_SHARE or len(got) == 1:
            out.append(replace(seg, speaker=label(main)))
            continue
        bounds = _bounds_in(seg.start, seg.end, turns)
        pieces = split_fn(seg, [(a, b) for a, b, _k in bounds]) if len(bounds) > 1 else [seg]
        if len(pieces) != len(bounds):      # too few words to split: the main speaker takes it
            out.append(replace(seg, speaker=label(main)))
            continue
        n_split += 1
        for piece, (_a, _b, k) in zip(pieces, bounds):
            if piece.text.strip():
                out.append(replace(piece, speaker=label(k)))
    return out, n_split


def cluster_levels(turns: list[Turn], levels: list[float], frame_s: float) -> dict[int, float]:
    """Median frame level (dBFS) of each cluster's speech: the person at the microphone is the loudest."""
    vals: dict[int, list[float]] = {}
    for t in turns:
        for i in range(int(t.start / frame_s), min(int(t.end / frame_s) + 1, len(levels))):
            vals.setdefault(t.speaker, []).append(levels[i])
    out = {}
    for k, v in vals.items():
        v = sorted(v)
        out[k] = v[len(v) // 2]
    return out


def pick_owner(levels_by_cluster: dict[int, float], margin_db: float = LOUDEST_MARGIN_DB) -> int | None:
    """The clearly loudest cluster, or None when no cluster stands out by `margin_db`."""
    if len(levels_by_cluster) < 2:
        return next(iter(levels_by_cluster), None)
    ranked = sorted(levels_by_cluster.items(), key=lambda kv: kv[1], reverse=True)
    return ranked[0][0] if ranked[0][1] - ranked[1][1] >= margin_db else None
