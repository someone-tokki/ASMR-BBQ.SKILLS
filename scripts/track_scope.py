"""Freeze the mapping between delivery names and actual inputs at confirmation."""
from __future__ import annotations

from pathlib import Path

from resolve_wav_only_asr_tracks import build_report
from workflow_io import digest, read_json, visible_files


def signature(profile: dict) -> str:
    return digest({key: value for key, value in profile.items()
                   if key not in {"profile_sha256", "_preflight_profile_root", "missing"}})


def project_paths(root: Path) -> dict:
    config = root / "project_config.json"
    return read_json(config).get("paths", {}) if config.exists() else {}


def rooted(root: Path, value: str) -> Path:
    path = Path(value).expanduser()
    if path.is_absolute():
        return path.resolve()
    return (root / path).resolve() if (root / path).exists() else path.resolve()


def freeze_tracks(profile: dict, root: Path, source_report: str = "") -> None:
    prep = profile["asr_audio_preparation"]
    asr = profile["stages"]["asr"]
    reuse = asr.get("reuse_existing") or asr["backend"] == "reuse_existing"
    inventory = profile.get("audio_scope_report")
    if not inventory and reuse and profile["scope"] == "all":
        directory = Path(project_paths(root).get("asr_dir") or root / "asr")
        profile["tracks"] = [{"stem": p.name.removesuffix(".ja.asr.srt"), "subtitle": str(p.resolve())}
                             for p in visible_files(directory, "*.ja.asr.srt")]
        if not profile["tracks"]:
            raise ValueError("No existing ASR files to confirm")
        return
    if not inventory:
        raise ValueError("An audio scope report is required to freeze selected audio")
    scope = read_json(rooted(root, inventory))
    source = Path(scope["source_root"]).resolve()
    report_path = rooted(root, source_report) if source_report else root / "audio_source_report.json"
    report = read_json(report_path) if source_report or report_path.exists() else None
    if report and Path(report.get("source_root", source)).resolve() != source:
        raise ValueError("Audio reports belong to different source directories")
    declared = read_json(rooted(root, prep["wav_only_report"])) if prep.get("wav_only_report") else {}
    resolved = build_report(scope, report, scope=profile["scope"],
                            selected_dirs=profile["selected_audio_dirs"], selected_files=profile["selected_audio_files"],
                            asr_source_explicit=declared.get("asr_source_explicit", False))
    keys = ("native_mp3_tracks", "wav_only_tracks", "other_input_tracks")
    if declared and (Path(declared["source_root"]).resolve() != source
                     or any(declared.get(key, []) != resolved[key] for key in keys)):
        raise ValueError("ASR selection changed. Regenerate the WAV-only report for the selected scope.")
    tracks = [item for key in keys for item in resolved[key]]
    for item in tracks:
        for key in ("source", "asr_input"):
            path = (source / item[key]).resolve()
            if not path.is_relative_to(source) or not path.is_file():
                raise ValueError(f"Missing or out-of-scope track: {item[key]}")
    if len({t["stem"].casefold() for t in tracks}) != len(tracks):
        raise ValueError("Duplicate delivery names")
    prep["wav_only_choice_required"] = bool(resolved["wav_only_tracks"]) and not reuse
    profile.update(source_root=str(source), tracks=tracks)


def approved_stems(profile: dict) -> set[str]:
    if profile.get("tracks"):
        return {item["stem"] for item in profile["tracks"]}
    if profile.get("scope") == "selected_files":
        return {Path(p).stem for p in profile["selected_audio_files"]}
    return set()


def check_subtitles(profile: dict, paths: list[Path], suffix: str = ".ja.asr.srt") -> None:
    root = Path(profile["_preflight_profile_root"])
    stems = approved_stems(profile)
    if not stems:
        raise SystemExit("Reconfirm the audio inventory before sending subtitles")
    cfg = project_paths(root)
    field = "asr_dir" if suffix == ".ja.asr.srt" else "zh_srt_dir"
    dirs = [Path(cfg[k]).resolve() for k in (field, "promo_" + field) if cfg.get(k)]
    existing = {t["stem"]: t["subtitle"] for t in profile.get("tracks", []) if "subtitle" in t}
    for path in paths:
        stem = path.name.removesuffix(suffix)
        if (not path.name.endswith(suffix) or path.name.startswith("._")
                or (stems and stem not in stems)
                or (dirs and path.resolve().parent not in dirs)
                or (not dirs and not path.resolve().is_relative_to(root))
                or (field == "asr_dir" and stem in existing and str(path.resolve()) != existing[stem])):
            raise SystemExit(f"Subtitle outside confirmed scope: {path}")


def inputs_for(profile: dict, audio: Path) -> list[str]:
    path = audio.resolve()
    root = Path(profile["_preflight_profile_root"])
    if not profile.get("tracks"):
        # Older summaries cannot authorize a new unbounded directory scan.
        if profile.get("scope") != "selected_files":
            raise SystemExit("Reconfirm audio scope with an inventory before new ASR")
        source = Path(project_paths(root).get("source_audio_dir") or root / "audio")
        return [path.stem for p in profile["selected_audio_files"] if (source / p).resolve() == path]
    source = Path(profile["source_root"])
    prep = profile["asr_audio_preparation"]
    cached = path.is_relative_to(root / "asr_prepared")
    if cached:
        from workflow_io import file_digest
        record = read_json(path.parent / "segments.json")
        original = Path(record["source_audio"])
        if (path.as_posix() != record["normalized_audio"] or record["normalized_sha256"] != file_digest(path)
                or record["source_sha256"] != file_digest(original)):
            raise SystemExit("Unverified ASR cache")
        path = original
    result = []
    for track in profile["tracks"]:
        if (source / track["asr_input"]).resolve() != path:
            continue
        needs_cache = track["extension"] in {".wav", ".wave"} and prep["wav_only_strategy"] == "mp3_cache"
        if cached == needs_cache:
            result.append(track["stem"])
    return result
