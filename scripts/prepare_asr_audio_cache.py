#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from media_inputs import audio_duration, collect_audio, is_video
from workflow_io import digest, file_digest, now_utc, read_json, write_json


def wav_only_inputs_from_report(path: Path) -> tuple[Path, set[str]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("wav_only_choice_required") is not True:
        raise SystemExit("Temporary MP3 preparation is blocked: the WAV-only report does not require it.")
    source_root_text = str(data.get("source_root", "")).strip()
    if not source_root_text:
        raise SystemExit("Temporary MP3 preparation is blocked: WAV-only report has no source_root.")
    source_root = Path(source_root_text).expanduser()
    allowed = {
        str(track.get("asr_input", ""))
        for track in data.get("wav_only_tracks", [])
        if isinstance(track, dict) and str(track.get("extension", "")).lower() in {".wav", ".wave"}
    }
    if not allowed:
        raise SystemExit("Temporary MP3 preparation is blocked: WAV-only report contains no approved WAV inputs.")
    return source_root, allowed


def relative_to_source(path: Path, source_root: Path) -> str:
    try:
        return path.resolve().relative_to(source_root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None


def safe_stem(path: Path) -> str:
    stem = path.stem.strip() or "audio"
    return "".join(char if char.isalnum() or char in "._-" else "_" for char in stem)


def build_segments(duration: float | None, *, segment_sec: float, overlap_sec: float) -> list[dict[str, Any]]:
    if not (math.isfinite(segment_sec) and 0 <= overlap_sec < segment_sec and segment_sec - overlap_sec >= 0.001):
        raise ValueError("Require finite segment_sec and 0 <= overlap_sec <= segment_sec - 0.001")
    if duration is not None and not math.isfinite(duration):
        raise ValueError("Non-finite duration")
    if not duration or duration <= 0:
        return [
            {
                "segment_index": 1,
                "start_sec": 0.0,
                "end_sec": None,
                "overlap_before_sec": 0.0,
                "overlap_after_sec": overlap_sec,
                "status": "planned_unknown_duration",
            }
        ]
    segments: list[dict[str, Any]] = []
    start = 0.0
    index = 1
    while start < duration:
        end = min(duration, start + segment_sec)
        segments.append(
            {
                "segment_index": index,
                "start_sec": round(start, 3),
                "end_sec": round(end, 3),
                "overlap_before_sec": overlap_sec if index > 1 else 0.0,
                "overlap_after_sec": overlap_sec if end < duration else 0.0,
                "status": "planned",
            }
        )
        if end >= duration:
            break
        start = max(0.0, end - overlap_sec)
        index += 1
    return segments


def normalize_audio(source: Path, target: Path, *, force: bool, output_format: str) -> str:
    if target.exists() and not force:
        return "cached"
    if not ffmpeg_available():
        return "ffmpeg_unavailable"
    target.parent.mkdir(parents=True, exist_ok=True)
    channels = "2" if output_format == "mp3" else "1"
    command = [
        "ffmpeg",
        "-y",
        "-i",
        source.as_posix(),
        "-ac",
        channels,
        "-ar",
        "16000",
    ]
    if output_format == "mp3":
        command.extend(["-codec:a", "libmp3lame", "-b:a", "64k"])
    with tempfile.TemporaryDirectory(dir=target.parent) as work:
        output = Path(work) / target.name
        subprocess.run([*command, str(output)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        output.replace(target)
    return "created"


def prepare_file(audio: Path, cache_root: Path, *, segment_sec: float, overlap_sec: float, normalize: bool, output_format: str, force: bool) -> dict[str, Any]:
    audio = audio.resolve()
    track_dir = cache_root.resolve() / f"{safe_stem(audio)}__{digest(str(audio))[:10]}_{output_format}"
    normalized_channels = 2 if output_format == "mp3" else 1
    normalized = track_dir / f"{audio.stem}.{output_format}"
    duration = audio_duration(audio)
    segments = build_segments(duration, segment_sec=segment_sec, overlap_sec=overlap_sec)
    meta = track_dir / "segments.json"
    prior = read_json(meta) if meta.exists() else {}
    source_hash = file_digest(audio)
    normalize_status = "not_requested"
    if normalize:
        if normalized.exists() and (prior.get("normalized_audio") != normalized.as_posix() or
                                    prior.get("normalized_sha256") != file_digest(normalized)):
            raise ValueError(f"Refusing to replace unverified cache: {normalized}")
        normalize_status = normalize_audio(audio, normalized, force=force or prior.get("source_sha256") != source_hash,
                                           output_format=output_format)
        if normalize_status == "ffmpeg_unavailable":
            raise SystemExit("Normalization requires ffmpeg")
    record = {
        "version": 1,
        "source_audio": audio.as_posix(),
        "source_sha256": source_hash,
        "normalized_sha256": file_digest(normalized) if normalize else "",
        "track_dir": track_dir.as_posix(),
        "normalized_audio": normalized.as_posix() if normalize_status in {"created", "cached"} else "",
        "normalized_channels": normalized_channels if normalize_status in {"created", "cached"} else 0,
        "normalize_status": normalize_status,
        "duration_sec": duration,
        "segment_sec": segment_sec,
        "overlap_sec": overlap_sec,
        "segments": segments,
        "resume_policy": "ASR may transcribe missing segments only; do not delete successful segment transcripts on rerun.",
        "vad_policy": "VAD is intentionally not applied here. If later enabled, it must preserve quiet whispers, breaths, and important pauses.",
        "updated_at": now_utc(),
    }
    write_json(meta if normalize else track_dir / "plan.json", record)
    return record


def main() -> int:
    parser = argparse.ArgumentParser(description="Prepare a conservative ASR audio cache and segment resume plan.")
    parser.add_argument("input", help="Audio file or directory.")
    parser.add_argument("--cache-dir", required=True, help="Usually $PROJECT_ROOT/asr_prepared.")
    parser.add_argument("--glob", default="*.wav")
    parser.add_argument("--recursive", action="store_true")
    parser.add_argument("--segment-sec", type=float, default=900.0)
    parser.add_argument("--overlap-sec", type=float, default=8.0)
    parser.add_argument("--normalize", action="store_true", help="Use ffmpeg to create normalized audio; MP3 caches preserve stereo and WAV caches use mono.")
    parser.add_argument("--normalize-format", choices=["wav", "mp3"], default="wav", help="Use a 16 kHz stereo MP3 for faster WAV-only ASR I/O; WAV preparation remains 16 kHz mono by default.")
    parser.add_argument("--wav-only-report", default="", help="Required for temporary MP3 conversion; restricts conversion to resolver-approved WAV-only tracks.")
    parser.add_argument("--cleanup-mp3", action="store_true", help="Delete only verified generated MP3 cache files, then exit.")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--json-out", default="")
    args = parser.parse_args()

    input_path = Path(args.input)
    cache_root = Path(args.cache_dir)
    if args.cleanup_mp3:
        removed = 0
        if cache_root.exists():
            for meta in cache_root.glob("*_mp3/segments.json"):
                record = read_json(meta)
                source = Path(record["source_audio"])
                prepared = meta.parent / f"{source.stem}.mp3"
                if (meta.parent.name == f"{safe_stem(source)}__{digest(str(source))[:10]}_mp3"
                        and prepared.is_file() and not prepared.is_symlink()
                        and prepared.resolve().is_relative_to(cache_root.resolve())
                        and prepared.resolve().as_posix() == record.get("normalized_audio")
                        and file_digest(prepared) == record.get("normalized_sha256")):
                    prepared.unlink()
                    removed += 1
        print(json.dumps({"cache_dir": cache_root.as_posix(), "removed_mp3_files": removed}, ensure_ascii=False))
        return 0
    # The ASR runner extracts video tracks on demand, outside this persistent cache.
    audio_files = [path for path in collect_audio(input_path, args.glob, args.recursive) if not is_video(path)]
    if input_path.is_file() and is_video(input_path):
        raise SystemExit("Pass the original video directly to the transcription command for temporary extraction.")
    if args.normalize and args.normalize_format == "mp3":
        if not args.wav_only_report:
            raise SystemExit("Temporary MP3 preparation requires --wav-only-report; do not convert WAV when a native MP3 source may exist.")
        source_root, allowed = wav_only_inputs_from_report(Path(args.wav_only_report))
        audio_files = [audio for audio in audio_files if relative_to_source(audio, source_root) in allowed]
    if not audio_files:
        raise SystemExit(f"No resolver-approved WAV-only audio files found: {input_path}")
    records = [
        prepare_file(
            audio,
            cache_root,
            segment_sec=args.segment_sec,
            overlap_sec=args.overlap_sec,
            normalize=args.normalize,
            output_format=args.normalize_format,
            force=args.force,
        )
        for audio in audio_files
    ]
    report = {
        "version": 1,
        "cache_dir": cache_root.as_posix(),
        "audio_count": len(records),
        "normalize_requested": args.normalize,
        "normalize_format": args.normalize_format,
        "ffmpeg_available": ffmpeg_available(),
        "records": records,
        "updated_at": now_utc(),
    }
    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
