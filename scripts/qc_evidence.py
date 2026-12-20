"""Project-local evidence for listening and QC. No script text is sent to models."""
from __future__ import annotations

from bisect import bisect_right
from pathlib import Path

from subtitle_io import checked_srt
from workflow_io import file_digest, read_json


def optional(path):
    return read_json(path) if path.is_file() else {}


def listening_report(root: Path, ja_files):
    script = optional(root / "asr_vs_script_report.json")
    manifests = {p: optional(p / "asr_manifest.json").get("entries", {}) for p in {f.parent for f in ja_files}}
    result = {"version": 1, "tracks": {}, "stale": [], "count": 0}
    for path in ja_files:
        stem = path.name.removesuffix(".ja.asr.srt")
        comparison = script.get("tracks", {}).get(stem, {})
        windows = manifests[path.parent].get(str(path.resolve()), {})
        channel = optional(root / "channel_recovery" / stem / "channel_activity_candidates.json")
        if not (comparison or windows.get("join_review") or channel):
            continue
        signature = file_digest(path)
        cues = checked_srt(path)
        ends = [s.end.total_seconds() for s in cues]
        items = []
        indexes = set()

        def candidate(start, end, reason, **metadata):
            start, end = float(start), float(end)
            if not 0 <= start < end:
                raise ValueError("Invalid listening evidence interval")
            left = bisect_right(ends, start)
            right = left
            while right < len(cues) and cues[right].start.total_seconds() < end:
                right += 1
            matched = [s.index for s in cues[left:right]]
            indexes.update(matched)
            items.append({"start": start, "end": end, "reason": reason, "indexes": matched,
                          "context": [dict(index=s.index, ja=s.content)
                                      for s in cues[max(0, left-1):right+1]], **metadata})

        def stale(source):
            result["stale"].append({"track": stem, "source": source})

        if comparison and comparison.get("status") != "not_applicable":
            if comparison.get("ja_sha256") != signature or script.get("version") != 1:
                stale("script")
            else:
                for row in comparison.get("candidates", []):
                    candidate(row["start"], row["end"], "script_mismatch", score=row["score"],
                              source_range=comparison["source_range"], unit=script["unit"],
                              source_sha256=script["source_sha256"])
        if windows.get("join_review"):
            if windows.get("srt_sha256") != signature:
                stale("asr_join")
            else:
                for row in windows["join_review"]:
                    candidate(row["start"], row["end"], "unmatched_overlap")
        if channel:
            if channel.get("main_asr_sha256") != signature:
                stale("channel")
            else:
                for row in channel.get("candidates", []):
                    if row.get("confidence") in {"high", "medium"}:
                        candidate(row["start_seconds"], row["end_seconds"], "channel_activity_only",
                                  side=row["side_hint"], confidence=row["confidence"])
        if items:
            result["tracks"][stem] = {"ja_sha256": signature, "indexes": sorted(indexes),
                                      "items": sorted(items, key=lambda x: x["start"])}
            result["count"] += len(items)
    return result
