"""One authorization, cache and publication path for all ASR backends."""
from __future__ import annotations

import math
from datetime import timedelta
from pathlib import Path

from check_preflight import canonical_asr, load_profile, validate
from media_inputs import asr_audio, collect_audio, is_video, VIDEO_AUDIO_STREAM
from preflight_gate import add_preflight_args, enforce_preflight
from subtitle_io import checked_srt, compose_srt_text, Subtitle
from track_scope import check_subtitles, inputs_for
from validate_subtitles import check_srt_paths
from workflow_io import digest, file_digest, now_utc, read_json, write_json, write_text_atomic


DEFAULT_PROMPT = "これは日本語の成人向けASMR音声です。囁き、吐息、間、擬音が多いです。"


def output_paths(audio_path: Path, out_dir: Path, stem: str = "") -> tuple[Path, Path]:
    name = stem or audio_path.stem
    return out_dir / f"{name}.ja.asr.json", out_dir / f"{name}.ja.asr.srt"


def srt_is_complete(path: Path) -> bool:
    try:
        cues = checked_srt(path)
        return all(a.end <= b.start for a, b in zip(cues, cues[1:]))
    except (OSError, ValueError, IndexError):
        return False


def current_srt_hash(entry):
    # The original hash still binds raw ASR output and join-review timestamps.
    edits = entry.get("accepted_edits")
    return edits[-1]["sha256"] if edits else entry.get("srt_sha256")


def source_matches(entry, source, asr, audio_digest):
    return (source.is_file()
            and (not entry.get("segment_sec") or entry.get("join_version") == 2)
            and (not is_video(source) or entry.get("video_stream") == VIDEO_AUDIO_STREAM)
            and entry.get("model") == asr.get("model")
            and (entry.get("base_url") or "").rstrip("/") == (asr.get("base_url") or "").rstrip("/")
            and (asr["backend"] == "auto" or entry.get("backend") == canonical_asr(asr["backend"]))
            and (audio_digest is None or entry.get("source_sha256") == audio_digest(source)))


def accept_asr(root, directory, stem, reason):
    """Record one reviewed SRT without changing the confirmed profile or sibling outputs."""
    profile = load_profile(root)
    errors = validate(profile, "all")
    if errors:
        raise ValueError("Invalid confirmation: " + ", ".join(errors))
    if not reason.strip():
        raise ValueError("Provide an edit reason")
    if (root / ".qc_applying.json").exists():
        raise ValueError("Finish the interrupted QC operation before accepting a new edit")
    asr = profile["stages"]["asr"]
    track = next((t for t in profile.get("tracks", []) if t["stem"] == stem), None)
    if not track or asr.get("reuse_existing") or asr["backend"] == "reuse_existing":
        raise ValueError("Choose a confirmed, locally tracked ASR output")
    path = directory / f"{stem}.ja.asr.srt"
    manifest_path = directory / "asr_manifest.json"
    check_subtitles(profile, [path])
    if path.is_symlink() or manifest_path.is_symlink() or path.resolve().parent != directory.resolve():
        raise ValueError("Unsafe ASR path")
    manifest = read_json(manifest_path)
    entry = manifest["entries"].get(str(path.resolve()), {})
    source = Path(profile["source_root"]) / track["asr_input"]
    if (not source.resolve().is_relative_to(Path(profile["source_root"]).resolve())
            or entry.get("status") != "success" or not entry.get("signature") or not entry.get("srt_sha256")
            or not source_matches(entry, source, asr, file_digest)):
        raise ValueError("ASR evidence is missing or the source or model has changed")
    previous = current_srt_hash(entry)
    new = file_digest(path)
    if previous == new:
        raise ValueError("No unconfirmed ASR edit for this track")
    if not srt_is_complete(path) or check_srt_paths([path]) or new != file_digest(path):
        raise ValueError("Check ASR contents and timing before accepting this track")
    entry.setdefault("accepted_edits", []).append({
        "previous_sha256": previous, "sha256": new, "accepted_at": now_utc(), "reason": reason.strip(),
    })
    write_json(manifest_path, manifest)


def checked_segments(data: dict) -> list[dict]:
    rows = data.get("segments") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError("ASR requires timed segments. Missing timing or empty response.")
    result = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("text"), str):
            raise ValueError("Invalid ASR segment")
        text = " ".join(row["text"].split())
        if not text:
            continue
        start, end = float(row["start"]), float(row["end"])
        if not (0 <= start < end and math.isfinite(end) and round(start, 3) < round(end, 3)):
            raise ValueError("Invalid ASR timestamps")
        if result and start < result[-1]["start"]:
            raise ValueError("Unordered ASR timestamps")
        result.append({**row, "text": text, "start": start, "end": end})
    if not result:
        raise ValueError("ASR contained no usable text")
    return result


def render_result(data: dict) -> str:
    return compose_srt_text([Subtitle(i, timedelta(seconds=row["start"]), timedelta(seconds=row["end"]), row["text"])
                             for i, row in enumerate(checked_segments(data), 1)])


def write_srt_from_result(data: dict, output: Path) -> bool:
    write_text_atomic(output, render_result(data))
    return True


def add_asr_args(parser, *, batch=False) -> None:
    add_preflight_args(parser)
    if batch:
        parser.add_argument("--audio-dir", dest="input", required=True)
    else:
        parser.add_argument("input")
    parser.add_argument("--additional-input", action="append", default=[], help="Another explicitly selected audio file")
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--model")
    parser.add_argument("--language", default="ja")
    parser.add_argument("--glob", default="*.wav")
    parser.add_argument("--recursive", action="store_true")
    parser.add_argument("--manifest", default="")
    parser.add_argument("--segment-sec", type=float, default=0, help="Opt in to resumable FFmpeg windows")
    parser.add_argument("--overlap-sec", type=float, help="Default is 10 percent, capped at eight seconds")
    parser.add_argument("--no-resume", dest="resume", action="store_false")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--overwrite-edited", action="store_true", help="Back up and replace unverified or edited subtitles.")


def authorize_audio(profile: dict, path: Path, out: Path) -> list[str]:
    root = Path(profile["_preflight_profile_root"])
    recovery = path.parent.parent / "channel_recovery_manifest.json"
    if recovery.is_file() and path.is_relative_to(root / "channel_recovery"):
        report = read_json(recovery)
        if out == Path(report["artifacts"]["asr_out_dir"]).resolve() and out.is_relative_to(root / "channel_recovery"):
            source = Path(profile["source_root"])
            for row in report["windows"]:
                if any(Path(row[key]).resolve() == path and row.get(key + "_sha256") == file_digest(path)
                       for key in ("left_clip", "right_clip")) and any(
                       (source / item["source"]).resolve() == Path(report["audio"]).resolve() for item in profile["tracks"]):
                    return [path.stem]
        raise SystemExit("Channel recovery clip, source or output is not authorized")
    return inputs_for(profile, path)


def run_transcription(args, backend, transcribe) -> int:
    profile = enforce_preflight(args, "asr", backend)
    out = Path(args.out_dir).resolve()
    manifest_path = Path(args.manifest) if args.manifest else out / "asr_manifest.json"
    manifest = read_json(manifest_path) if manifest_path.exists() else {"version": 2, "entries": {}}
    jobs = []
    names = set()
    inputs = collect_audio(Path(args.input), args.glob, args.recursive)
    for extra in args.additional_input:
        if not Path(extra).is_file() or not collect_audio(Path(extra)):
            raise SystemExit("Additional ASR inputs must be audio files")
        inputs.append(Path(extra))
    for audio in inputs:
        resolved = audio.resolve()
        if is_video(audio) != is_video(resolved):
            raise SystemExit(f"Inconsistent video file extension for linked input: {audio}")
        audio = resolved
        stems = authorize_audio(profile, audio, out)
        if not stems or names.intersection(stems):
            raise SystemExit(f"Out-of-scope or ambiguous audio input: {audio}")
        names.update(stems)
        jobs.append((audio, stems))
    if not jobs:
        raise SystemExit("No supported audio files")
    if args.overlap_sec is None:
        args.overlap_sec = min(8.0, args.segment_sec / 10)
    if not args.segment_sec and args.overlap_sec:
        raise ValueError("An overlap requires --segment-sec")
    options = {k: getattr(args, k, None) for k in (
        "model", "base_url", "language", "task", "initial_prompt", "prompt", "word_timestamps",
        "fp16", "device", "segment_sec", "overlap_sec")}
    for audio, stems in jobs:
        audio_hash = file_digest(audio)
        source_hash = audio_hash
        if audio.is_relative_to(Path(profile["_preflight_profile_root"]) / "asr_prepared"):
            source_hash = read_json(audio.parent / "segments.json")["source_sha256"]
        video = {"video_stream": VIDEO_AUDIO_STREAM} if is_video(audio) else {}
        key = digest([2, audio_hash, source_hash, backend, {**options, **video}])
        output_key = digest([key, "join-v2"]) if args.segment_sec else key
        result = None
        for stem in stems:
            raw, srt = output_paths(audio, out, stem)
            previous = manifest["entries"].get(str(srt), {})
            old_hash = file_digest(srt) if srt.exists() else None
            reusable = args.resume and not args.force and previous.get("signature") == output_key
            if reusable and old_hash and current_srt_hash(previous) == old_hash and srt_is_complete(srt):
                print(f"SKIP_EXISTING {srt}")
                continue
            intact = bool(old_hash and previous.get("srt_sha256") == old_hash and not previous.get("accepted_edits"))
            if srt.exists() and srt.stat().st_size and not intact and not args.overwrite_edited:
                raise SystemExit(f"Edited or unverified ASR. Use --overwrite-edited to back up and replace: {srt}")
            if reusable and raw.is_file() and previous.get("json_sha256") == file_digest(raw):
                result = read_json(raw)
            if result is None:
                with asr_audio(audio, Path(profile["_preflight_profile_root"])) as source:
                    if args.segment_sec:
                        from asr_segments import transcribe_windows
                        result = transcribe_windows(source, out / "chunks" / stem / key, args, transcribe, checked_segments)
                    else:
                        result = transcribe(source)
            text = render_result(result)
            if old_hash != (file_digest(srt) if srt.exists() else None):
                raise SystemExit(f"ASR changed during transcription: {srt}")
            if srt.exists() and not intact and srt.stat().st_size:
                from shutil import copy2
                copy2(srt, srt.with_name(f"{srt.name}.{file_digest(srt)[:12]}.bak"))
            write_json(raw, result)
            write_text_atomic(srt, text)
            manifest["entries"][str(srt)] = {
                "audio": {"path": str(audio), "sha256": audio_hash}, "signature": output_key, "backend": backend,
                **video,
                "segment_sec": args.segment_sec, "overlap_sec": args.overlap_sec,
                "join_version": 2, "join_review": result.get("join_review", []),
                "source_sha256": source_hash, "model": args.model, "base_url": getattr(args, "base_url", ""), "status": "success",
                "json_path": str(raw), "srt_path": str(srt), "json_sha256": file_digest(raw),
                "srt_sha256": file_digest(srt), "updated_at": now_utc(),
            }
            write_json(manifest_path, manifest)
            print(f"WROTE {srt}")
    return 0
