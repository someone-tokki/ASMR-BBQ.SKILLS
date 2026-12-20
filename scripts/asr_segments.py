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
    """Match adjacent windows before filtering. Never discard an unpaired cue."""
    candidates, review = [], []
    previous = []
    for number, (plan, rows) in enumerate(windows):
        offset = plan["start_sec"]
        current = []
        for row in rows:
            cue = offset_segment(row, offset)
            cue["end"] = min(cue["end"], duration)
            if cue["end"] <= cue["start"]:
                raise ValueError("Invalid ASR window boundary")
            current.append(cue)
        right_edge = offset + plan["overlap_before_sec"]
        left = [c for c in previous if c["end"] > offset]
        right = [c for c in current if c["start"] < right_edge]
        matched = set()
        cursor = 0
        for i, cue in enumerate(current):
            if cue['start'] >= right_edge:
                continue
            options = []
            for pos, other in enumerate(left[cursor:], cursor):
                overlap = min(cue["end"], other["end"]) - max(cue["start"], other["start"])
                span = max(cue["end"], other["end"]) - min(cue["start"], other["start"])
                if other["text"].strip() == cue["text"].strip() and overlap / span >= 0.4:
                    options.append((overlap / span, pos))
            if not options:
                continue
            _, pos = max(options)
            cursor = pos + 1
            old = left[pos]
            matched.update([id(old), id(cue)])
            if (cue["start"] - offset) > (right_edge - old["end"]):
                old.update(cue)
            current[i] = old
        for cue in left + right:
            if id(cue) not in matched:
                review.append({"window": number + 1, "start": cue["start"], "end": cue["end"],
                               "text": cue["text"], "reason": "unmatched_overlap"})
        candidates.extend(c for c in current if id(c) not in matched)
        previous = current
    kept = []
    for cue in sorted(candidates, key=lambda row: (row["start"], row["end"])):
        if kept and cue["start"] < kept[-1]["end"]:
            prev = kept[-1]
            seam = round((prev["end"] + cue["start"]) / 2, 3)
            if not prev["start"] < seam < cue["end"]:
                raise ValueError("Unresolved segment overlap. Inspect the ASR checkpoints.")
            prev["end"] = cue["start"] = seam
        cue["id"] = len(kept)
        kept.append(cue)
    if not kept:
        raise ValueError("No timed speech found in ASR windows")
    for cue in kept:
        if cue.get("words"):
            cue["words"] = [dict(w, start=max(cue["start"], w["start"]), end=min(cue["end"], w["end"]))
                            for w in cue["words"] if w["end"] > cue["start"] and w["start"] < cue["end"]]
    return {"segments": kept, "text": "".join(row["text"] for row in kept), "join_review": review}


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
