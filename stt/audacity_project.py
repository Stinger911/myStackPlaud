#!/usr/bin/env python3
"""Create an Audacity project from a myPlaud Rnnnn.TXT and its WAV sidecars.

Audacity must be running with its mod-script-pipe module enabled. Select the
native project format with --format: aup3 (Audacity 3+) or aup (Audacity 2.x).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import select
import sys
import tempfile
import time
import wave
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Recording:
    txt_path: Path
    rate: int
    me_path: Path
    others_path: Path | None
    metadata: dict[str, str]


def read_recording(txt_path: Path) -> Recording:
    txt_path = txt_path.expanduser().resolve()
    if not txt_path.is_file() or txt_path.suffix.lower() != ".txt":
        raise ValueError(f"not an Rnnnn.TXT file: {txt_path}")
    values: dict[str, list[str]] = {}
    for line in txt_path.read_text(encoding="utf-8", errors="replace").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values.setdefault(key.strip(), []).append(value.strip())
    metadata = {key: "\n".join(entries) for key, entries in values.items()}
    try:
        rate = int(metadata["rate"])
        me_match = re.match(r"([^\s(]+)", metadata["me"])
    except (KeyError, ValueError) as exc:
        raise ValueError("TXT must contain valid rate= and me= fields") from exc
    if not me_match:
        raise ValueError("TXT must contain valid rate= and me= fields")
    me_name = me_match.group(1)
    if rate <= 0 or Path(me_name).name != me_name or not me_name.lower().endswith("me.wav"):
        raise ValueError("TXT rate must be positive and me= must name a local *ME.WAV file")
    others_name = None
    if metadata.get("others"):
        match = re.match(r"([^\s(]+)", metadata["others"])
        if match:
            others_name = match.group(1)
            if Path(others_name).name != others_name or not others_name.lower().endswith("ot.wav"):
                raise ValueError("others= must name a local *OT.WAV file")
    return Recording(txt_path, rate, txt_path.parent / me_name,
                     txt_path.parent / others_name if others_name else None, metadata)


def validate_audio(recording: Recording) -> list[Path]:
    paths = [recording.me_path]
    if recording.others_path is not None:
        paths.append(recording.others_path)
    expected_samples = {}
    for key in ("me_samples", "others_samples"):
        if key in recording.metadata:
            try:
                expected_samples[key.removesuffix("_samples")] = int(recording.metadata[key])
            except ValueError as exc:
                raise ValueError(f"invalid {key} value in {recording.txt_path}") from exc
    for path in paths:
        if not path.is_file():
            raise FileNotFoundError(f"audio sidecar not found: {path}")
        try:
            with wave.open(str(path), "rb") as wav:
                if wav.getframerate() != recording.rate or wav.getnchannels() != 1 or wav.getsampwidth() != 2:
                    raise ValueError(f"{path.name} must be mono, 16-bit PCM at {recording.rate} Hz")
                key = "me" if path == recording.me_path else "others"
                if key in expected_samples and wav.getnframes() != expected_samples[key]:
                    raise ValueError(f"{path.name} has {wav.getnframes()} samples; TXT says {expected_samples[key]}")
        except (wave.Error, EOFError) as exc:
            raise ValueError(f"cannot read WAV header in {path}: {exc}") from exc
    return paths


def labels_from_metadata(recording: Recording) -> list[tuple[float, float, str]]:
    labels: list[tuple[float, float, str]] = []
    for key, speaker in (("drop_me", "ME"), ("drop_others", "OT")):
        for entry in recording.metadata.get(key, "").splitlines():
            try:
                sample, count, peak = (int(part.strip()) for part in entry.split(",", 2))
            except ValueError as exc:
                raise ValueError(f"invalid {key} entry: {entry!r}") from exc
            if sample < 0 or count < 0:
                raise ValueError(f"negative sample or length in {key}: {entry!r}")
            start = sample / recording.rate
            end = (sample + count) / recording.rate
            labels.append((start, end, f"{speaker} dropped {count} samples (peak {peak})"))
    for entry in recording.metadata.get("slow_sec", "").splitlines():
        match = re.search(r"\bt(\d+)\b.*?\bwrite_ms(\d+)\b.*?\bdrain_ms(\d+)\b.*?\blost(\d+)\b", entry)
        if match:
            second, write_ms, drain_ms, lost = map(int, match.groups())
            labels.append((float(second), float(second),
                           f"SD slow write: write {write_ms} ms, drain {drain_ms} ms, lost {lost}"))
    return sorted(labels, key=lambda row: (row[0], row[1], row[2]))


def project_path(txt_path: Path, output: Path | None, project_format: str) -> Path:
    suffix = ".aup" if project_format == "aup" else ".aup3"
    if output is None:
        return txt_path.with_suffix(suffix)
    output = output.expanduser()
    return output if output.suffix.lower() == suffix else output.with_suffix(suffix)


class AudacityPipe:
    def __init__(self, timeout: float = 30.0):
        self.timeout = timeout
        uid = os.getuid()
        self.to_path = Path(f"/tmp/audacity_script_pipe.to.{uid}")
        self.from_path = Path(f"/tmp/audacity_script_pipe.from.{uid}")
        if not (self.to_path.exists() and self.from_path.exists()):
            raise RuntimeError("Audacity scripting pipes unavailable. Enable mod-script-pipe in Audacity's Modules preferences and restart it.")
        self.writer = None
        self.reader = None

    def __enter__(self):
        self.writer = open(self.to_path, "w", encoding="utf-8", buffering=1)
        self.reader = open(self.from_path, "r", encoding="utf-8", errors="replace")
        return self

    def __exit__(self, *_exc):
        if self.writer:
            self.writer.close()
        if self.reader:
            self.reader.close()

    def command(self, command: str) -> str:
        assert self.writer is not None and self.reader is not None
        self.writer.write(command + "\n")
        self.writer.flush()
        deadline = time.monotonic() + self.timeout
        lines = []
        while time.monotonic() < deadline:
            ready, _, _ = select.select([self.reader], [], [], max(0, deadline - time.monotonic()))
            if not ready:
                break
            line = self.reader.readline()
            if not line:
                break
            if line.strip() == "":
                return "".join(lines).strip()
            lines.append(line)
        raise TimeoutError(f"Audacity did not respond to {command.split(':', 1)[0]} within {self.timeout:g}s")


def audacity_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def create_project(recording: Recording, output: Path, project_format: str) -> Path:
    audio_paths = validate_audio(recording)
    if output.exists():
        raise FileExistsError(f"refusing to overwrite existing project: {output}")
    labels = labels_from_metadata(recording)
    with tempfile.TemporaryDirectory(prefix="myplaud-audacity-") as temp_dir:
        label_path = Path(temp_dir) / "recording-labels.txt"
        if labels:
            label_path.write_text("".join(f"{start:.6f}\t{end:.6f}\t{text}\n"
                                            for start, end, text in labels), encoding="utf-8")
        with AudacityPipe() as audacity:
            audacity.command("New:")
            for path in audio_paths:
                response = audacity.command(f"Import2: Filename={audacity_quote(str(path))}")
                if "Failed" in response or "Error" in response:
                    raise RuntimeError(f"Audacity could not import {path}: {response}")
            if labels:
                response = audacity.command(f"ImportLabels: Filename={audacity_quote(str(label_path))}")
                if "Failed" in response or "Error" in response:
                    raise RuntimeError(f"Audacity could not import diagnostic labels: {response}")
            save_response = audacity.command(
                f"SaveProject2: Filename={audacity_quote(str(output.resolve()))} AddToHistory=0 Compress=0")
            if "Failed" in save_response or "Error" in save_response:
                raise RuntimeError(f"Audacity failed to save project: {save_response}")
    if not output.is_file():
        raise RuntimeError(f"Audacity reported save completion but did not create {output}; response: {save_response}")
    header = output.read_bytes()[:16]
    if project_format == "aup3" and not header.startswith(b"SQLite format 3\x00"):
        raise RuntimeError(f"{output} is not an AUP3 database; use Audacity 3.x for --format aup3")
    if project_format == "aup" and not header.lstrip().startswith(b"<?xml"):
        raise RuntimeError(f"{output} is not a legacy AUP XML project; use Audacity 2.x for --format aup")
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("recording_txt", type=Path, help="Rnnnn.TXT; the paired ME/OT WAV files must be alongside it")
    parser.add_argument("--format", choices=("aup3", "aup"), default="aup3",
                        help="Audacity project format (default: aup3; aup requires Audacity 2.x)")
    parser.add_argument("--output", type=Path, help="output file path (extension is selected by --format)")
    args = parser.parse_args(argv)
    try:
        recording = read_recording(args.recording_txt)
        output = project_path(recording.txt_path, args.output, args.format)
        print(f"PROGRESS {json.dumps({'stage': 'starting', 'message': f'Building {args.format} project for {recording.txt_path.name}'})}", flush=True)
        created = create_project(recording, output, args.format)
    except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"Created Audacity project: {created}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
