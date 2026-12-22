#!/usr/bin/env python3
"""Report selected ASR tracks that have no safe MP3 input option.

This is a preflight decision helper. It never converts audio or changes scope.
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any

from media_inputs import duration_error, is_video
from select_asr_audio_source import path_warnings, track_key as normalized_key
from workflow_io import digest


MP3_EXTENSIONS = {".mp3"}
WAV_EXTENSIONS = {".wav", ".wave"}
DEFAULT_DURATION_TOLERANCE = 0.02


def load_json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected an object in {path}")
    return data


def normalized_path(value: str, source_root: Path) -> str:
    path = Path(value)
    if path.is_absolute():
        try:
            return path.resolve().relative_to(source_root.resolve()).as_posix()
        except ValueError:
            return path.as_posix()
    return path.as_posix()


def track_key(path: str) -> str:
    return normalized_key(Path(path))


def is_safe_mp3_candidate(item: dict[str, Any], *, target_duration, tolerance: float,
                          probe_unavailable: bool = False) -> bool:
    path = str(item["path"])
    if Path(path).suffix.lower() != ".mp3" or Path(path).name.startswith("._"):
        return False
    if path_warnings(path, int(item.get("size_bytes") or 0)):
        return False
    error = duration_error(target_duration, item.get("duration_seconds"))
    if error is not None:
        return error <= tolerance
    return probe_unavailable and bool(target_duration) and item.get("duration_seconds") is None


def selected_scope_files(report: dict[str, Any], *, scope: str, selected_dirs: list[str], selected_files: list[str]) -> list[dict[str, Any]]:
    root = Path(str(report.get("source_root", ".")))
    folders = report.get("folders", [])
    if not isinstance(folders, list):
        raise ValueError("audio scope report has no folders list")
    wanted_dirs = {normalized_path(value, root) for value in selected_dirs}
    wanted_files = {normalized_path(value, root) for value in selected_files}
    selected: list[dict[str, Any]] = []
    for folder in folders:
        if not isinstance(folder, dict):
            continue
        folder_name = normalized_path(str(folder.get("folder", "")), root)
        folder_selected = scope == "all" or folder_name in wanted_dirs
        for item in folder.get("files", []):
            if not isinstance(item, dict):
                continue
            path = normalized_path(str(item.get("path", "")), root)
            if Path(path).name.startswith("._"):
                continue
            if scope == "selected_files":
                include = path in wanted_files
            else:
                include = folder_selected
            if include:
                selected.append({**item, "path": path})
    found = {item["path"] for item in selected}
    missing = (wanted_files - found if scope == "selected_files" else
               wanted_dirs - {Path(p).parent.as_posix() for p in found} if scope == "selected_dirs" else set())
    if missing or not found:
        raise ValueError(f"No matching audio for selection: {sorted(missing)}")
    return selected


def preferred_no_se_by_counterpart(source_report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    preferred: dict[str, dict[str, Any]] = {}
    for item in source_report.get("recommended_asr_files", []):
        if not isinstance(item, dict) or item.get("requires_review"):
            continue
        for counterpart in item.get("matched_counterparts", []):
            preferred[str(counterpart)] = item
    return preferred


def build_report(scope_report: dict[str, Any], source_report: dict[str, Any] | None, *, scope: str, selected_dirs: list[str], selected_files: list[str], asr_source_explicit: bool = False) -> dict[str, Any]:
    selected = selected_scope_files(scope_report, scope=scope, selected_dirs=selected_dirs, selected_files=selected_files)
    report = source_report or {}
    indexed = {item["path"]: item for item in report.get("files", [])}
    preferred = preferred_no_se_by_counterpart(report)
    tolerance = min(DEFAULT_DURATION_TOLERANCE, float(report.get("duration_tolerance", DEFAULT_DURATION_TOLERANCE)))
    stems = Counter(Path(item["path"]).stem.casefold() for item in selected)
    native_mp3_tracks, wav_only_tracks, other_tracks = [], [], []
    pinned = report.get("user_selected")
    for item in sorted(selected, key=lambda x: x["path"]):
        original = item["path"]
        path = Path(original)
        key = track_key(original)
        stem = path.stem
        if stems[stem.casefold()] > 1:
            stem = f"{stem}__{digest(original)[:10]}"
        chosen, reason = original, "native_selected_scope_source"
        target = indexed.get(original, {}).get("duration_seconds") or item.get("duration_sec")
        if pinned:
            matches = [p for p in indexed if p == pinned or
                       (Path(p).parent.as_posix() == pinned and track_key(p) == key)]
            if len(matches) != 1 or (len(selected) > 1 and pinned in indexed):
                raise ValueError(f"Ambiguous explicit ASR input for {original}")
            chosen, reason = matches[0], "user_override"
        elif is_video(path):
            reason = "extract_video_audio"
        elif not asr_source_explicit:
            if original in preferred:
                chosen, reason = preferred[original]["path"], "aligned_no_se_source"
            if Path(chosen).suffix.lower() in WAV_EXTENSIONS:
                alternatives = [
                    p for p, source in indexed.items()
                    if track_key(p) == key and is_safe_mp3_candidate(
                        source, target_duration=target, tolerance=tolerance,
                        probe_unavailable=report.get("ffprobe_available") is False)
                ]
                if alternatives:
                    chosen = min(alternatives, key=lambda p: (
                        indexed[p].get("category") != "no_se",
                        duration_error(target, indexed[p].get("duration_seconds")) or 0, p))
                    reason = ("cross_directory_equivalent_native_mp3" if indexed[chosen].get("duration_seconds")
                              else "cross_directory_native_mp3_name_match_duration_unavailable")
        extension = Path(chosen).suffix.lower()
        record = {"track_key": key, "stem": stem, "source": original, "asr_input": chosen,
                  "extension": extension, "source_reason": reason, "scope_files": [original]}
        if extension in MP3_EXTENSIONS:
            native_mp3_tracks.append(record)
        elif extension in WAV_EXTENSIONS:
            wav_only_tracks.append(record)
        else:
            other_tracks.append(record)
    return {
        "version": 1,
        "source_root": str(scope_report.get("source_root", "")),
        "scope": scope,
        "selected_audio_dirs": selected_dirs,
        "selected_audio_files": selected_files,
        "asr_source_explicit": asr_source_explicit,
        "selected_file_count": len(selected),
        "native_mp3_tracks": native_mp3_tracks,
        "wav_only_tracks": wav_only_tracks,
        "other_input_tracks": other_tracks,
        "wav_only_choice_required": bool(wav_only_tracks),
        "policy": "Before asking about WAV conversion, resolve safe same-track MP3 alternatives across all work directories. A duration-matched, non-preview native MP3 is used automatically unless the user explicitly selected WAV as the ASR source. Ask about temporary MP3 caching only when no safe native MP3 exists.",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Identify selected ASR tracks that need a WAV-only preparation choice.")
    parser.add_argument("--audio-scope-report", required=True)
    parser.add_argument("--audio-source-report", default="")
    parser.add_argument("--scope", required=True, choices=["all", "selected_dirs", "selected_files"])
    parser.add_argument("--selected-audio-dir", action="append", default=[])
    parser.add_argument("--selected-audio-file", action="append", default=[])
    parser.add_argument("--asr-source-explicit", action="store_true", help="Use only when the user explicitly required the selected files as ASR inputs; disables cross-directory MP3 substitution.")
    parser.add_argument("--json-out", default="")
    args = parser.parse_args()
    scope_report = load_json(Path(args.audio_scope_report))
    source_report = load_json(Path(args.audio_source_report)) if args.audio_source_report else None
    report = build_report(scope_report, source_report, scope=args.scope, selected_dirs=args.selected_audio_dir, selected_files=args.selected_audio_file, asr_source_explicit=args.asr_source_explicit)
    if args.json_out:
        output = Path(args.json_out)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
