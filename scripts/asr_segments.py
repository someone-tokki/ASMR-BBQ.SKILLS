"""Persistent checkpoints for optional, overlapping ASR windows."""
from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

from media_inputs import audio_duration
from prepare_asr_audio_cache import build_segments
from workflow_io import digest, read_json, write_json


def offset_segment(row, offset):
    data = dict(row)
    for key in ("start", "end"):
        if key in data:
            data[key] = round(float(data[key]) + offset, 3)
    if data.get("words"):
        data["words"] = [offset_segment(word, offset) for word in data["words"]]
    return data


def merge_windows(windows, duration):
    # Adjacent windows own opposite halves of their shared context. A midpoint
    # on the seam belongs to the later window, including after a restart.
    kept = []
    for plan, rows in windows:
        start = plan["start_sec"]
        left = start + plan["overlap_before_sec"] / 2
        right = plan["end_sec"] - plan["overlap_after_sec"] / 2
        for row in rows:
            cue = offset_segment(row, start)
            cue["end"] = min(cue["end"], duration)
            if not left <= (cue["start"] + cue["end"]) / 2 < right:
                continue
            if kept and cue["start"] < kept[-1]["end"]:
                prev = kept[-1]
                if prev["text"] == cue["text"]:
                    if cue["end"] - cue["start"] > prev["end"] - prev["start"]:
                        cue["id"] = prev["id"]
                        kept[-1] = cue
                    continue
                # Preserve both utterances when timing jitter straddles a seam.
                seam = round((prev["end"] + cue["start"]) / 2, 3)
                if not prev["start"] < seam < cue["end"]:
                    raise ValueError("Unresolved segment overlap. Inspect the ASR checkpoints.")
                prev["end"] = cue["start"] = seam
            cue["id"] = len(kept)
            kept.append(cue)
    if not kept:
        raise ValueError("No timed speech found in ASR windows")
    return {"segments": kept, "text": "".join(row["text"] for row in kept)}


def transcribe_windows(audio: Path, cache: Path, args, transcribe, check):
    duration = audio_duration(audio)
    if not duration:
        raise ValueError("Cannot segment audio with unknown duration")
    plans = build_segments(duration, segment_sec=args.segment_sec, overlap_sec=args.overlap_sec)
    write_json(cache / "plan.json", {"duration": duration, "windows": plans})
    windows = []
    for plan in plans:
        path = cache / f"part_{plan['segment_index']:05d}.json"
        rows = None
        if args.resume and not args.force and path.exists():
            try:
                data = read_json(path)
                if data["plan"] == plan and data["sha256"] == digest(data["rows"]):
                    rows = check({"segments": data["rows"]}) if data["rows"] else []
            except (ValueError, KeyError, TypeError, OSError):
                pass
        if rows is None:
            with tempfile.TemporaryDirectory(dir=cache) as temp:
                clip = Path(temp) / path.with_suffix(".wav").name
                length = plan["end_sec"] - plan["start_sec"]
                subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", str(plan["start_sec"]),
                                "-i", str(audio), "-t", str(length), "-vn", "-ar", "16000", str(clip)], check=True)
                result = transcribe(clip)
                # Only an explicit no-speech response is a valid silent window.
                silent = isinstance(result, dict) and result.get("segments") == [] and result.get("text") == ""
                rows = [] if silent else check(result)
                if any(row["end"] > length + 0.25 for row in rows):
                    raise ValueError("ASR segment exceeds its audio window")
                write_json(path, {"plan": plan, "rows": rows, "sha256": digest(rows)})
        windows.append((plan, rows))
    return merge_windows(windows, duration)
