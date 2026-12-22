#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from check_preflight import CONFIRMATION_SOURCES, PREFLIGHT_MARKER, REQUIRED_CONFIRMATION_ITEMS, validate
from manage_model_profile import DEFAULT_PROFILE
from track_scope import freeze_tracks, signature
from workflow_io import workflow_lock, now_utc, write_json
from workflow_policy import resolve_qc_tier


PROFILE_NAME = "run_profile.json"
QUALITY_MODES = {"draft", "standard", "premium", "polish", "flash"}
OUTPUT_FORMATS = {"vtt", "srt", "both"}
CHUNK_PRESETS = {"safe", "fast", "turbo"}
QC_TIERS = {"off", "light", "standard", "deep", "two-pass"}

WAV_ONLY_ASR_STRATEGIES = {"not_applicable", "mp3_cache", "original_wav"}
MODE_DEFAULTS = {
    "flash": {"chunk_preset": "fast", "learning_loop": True},
    "draft": {"chunk_preset": "turbo", "learning_loop": False},
    "standard": {"chunk_preset": "fast", "learning_loop": True},
    "premium": {"chunk_preset": "safe", "learning_loop": True},
    "polish": {"chunk_preset": "safe", "learning_loop": True},
}


def profile_path(project_root: Path) -> Path:
    return project_root / PROFILE_NAME


def split_values(values: list[str]) -> list[str]:
    result: list[str] = []
    for value in values:
        for part in value.split(","):
            part = part.strip()
            if part:
                result.append(part)
    return result


def stage(backend: str, base_url: str, model: str, *, reuse_existing: bool | None = None, tier: str = "") -> dict[str, Any]:
    data: dict[str, Any] = {"backend": backend, "base_url": base_url, "model": model}
    if reuse_existing is not None:
        data["reuse_existing"] = reuse_existing
    if tier:
        data["tier"] = tier
    return data


def questionnaire_record(path_value: str, project_root: Path) -> dict[str, str]:
    path = Path(path_value)
    if not path.is_absolute() and (project_root / path).is_file():
        path = project_root / path
    if not path.is_file():
        raise SystemExit(f"Mandatory preflight questionnaire not found: {path}")
    content = path.read_text(encoding="utf-8")
    if PREFLIGHT_MARKER not in content:
        raise SystemExit("Preflight questionnaire is not a generated ASMR-PREFLIGHT v1 checklist.")
    resolved = path.resolve()
    try:
        stored_path = resolved.relative_to(project_root.resolve()).as_posix()
    except ValueError:
        stored_path = resolved.as_posix()
    return {"path": stored_path, "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest()}


def missing_fields(profile: dict[str, Any], root: Path | None = None) -> list[str]:
    return validate({**profile, "_preflight_profile_root": str(root or Path.cwd())}, "all")


def build_profile(args: argparse.Namespace, existing: dict[str, Any] | None = None) -> dict[str, Any]:
    created_at = existing.get("created_at") if existing else now_utc()
    mode_defaults = MODE_DEFAULTS[args.quality_mode]
    try:
        qc_tier = resolve_qc_tier(args.quality_mode, args.qc_backend, args.qc_tier)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    chunk_preset = args.chunk_preset or mode_defaults["chunk_preset"]
    profile: dict[str, Any] = {
        "version": 2,
        "created_at": created_at,
        "updated_at": now_utc(),
        "confirmed": bool(args.confirmed),
        "needs_user_confirmation": not bool(args.confirmed),
        "confirmation_source": args.confirmation_source,
        "confirmation_text": args.confirmation_text,
        "confirmed_at": now_utc() if args.confirmed else "",
        "confirmed_by": (
            "agent_with_user_default_authorization"
            if args.confirmation_source == "user_default_authorized"
            else ("user" if args.confirmed else "")
        ),
        "preflight_questions_presented": bool(args.preflight_questions_presented),
        "preflight_questionnaire": questionnaire_record(args.preflight_questionnaire, Path(args.project_root)) if args.preflight_questionnaire else {},
        "confirmed_items": split_values(args.confirmed_item),
        "audio_scope_summary": args.audio_scope_summary,
        "audio_scope_report": args.audio_scope_report,
        "quality_mode": args.quality_mode,
        "scope": args.scope,
        "selected_audio_dirs": args.selected_audio_dir,
        "selected_audio_files": args.selected_audio_file,
        "asr_audio_preparation": {
            "wav_only_choice_required": bool(args.wav_only_asr_required),
            "wav_only_strategy": args.wav_only_asr_strategy,
            "wav_only_report": args.wav_only_asr_report,
            "wav_only_tracks": split_values(args.wav_only_asr_track),
        },
        "output_format": args.output_format,
        "chunk_preset": chunk_preset,
        "learning_loop": bool(mode_defaults["learning_loop"]),
        "profile_paths": {
            "project_config": (Path(args.project_root) / "project_config.json").as_posix(),
            "model_profile": (Path(args.project_root) / "model_profile.json").as_posix(),
        },
        "stages": {
            "asr": stage(
                args.asr_backend,
                args.asr_base_url,
                args.asr_model,
                reuse_existing=args.reuse_existing_asr,
            ),
            "translate": stage(args.translate_backend, args.translate_base_url, args.translate_model),
            "qc": (stage("off", "", "", tier="off") if qc_tier == "off" else
                   stage(args.qc_backend, args.qc_base_url, args.qc_model, tier=qc_tier)),
        },
        "notes": split_values(args.note),
    }
    if args.quality_mode == "flash":
        profile["stages"]["translate"]["flash"] = {"version": 1, "reasoning": "off"}
        profile["stages"]["qc"]["flash"] = {"version": 1, "reasoning": args.flash_reasoning}
    elif args.flash_reasoning != "off":
        raise SystemExit("--flash-reasoning requires flash mode")
    if args.secondary_asr_backend:
        profile["composite_asr"] = {
            "backend": args.secondary_asr_backend, "model": args.secondary_asr_model.strip(),
            "base_url": args.secondary_asr_base_url.rstrip("/"), "max_seconds": args.secondary_asr_max_seconds,
        }
    elif args.secondary_asr_model or args.secondary_asr_base_url:
        raise SystemExit("Secondary ASR requires --secondary-asr-backend")
    for name in ("translate", "qc"):
        if profile["stages"][name]["backend"] == "mcp":
            profile["stages"][name].update(tool=getattr(args, name + "_tool", ""), base_url="")
    root = Path(args.project_root).resolve()
    errors = []
    if args.confirmed:
        try:
            freeze_tracks(profile, root, getattr(args, "audio_source_report", ""))
        except (KeyError, ValueError, OSError, TypeError) as exc:
            errors.append(str(exc))
    profile["profile_sha256"] = signature(profile)
    profile["missing"] = errors + missing_fields(profile, root)
    if profile["missing"]:
        profile["confirmed"] = False
        profile["needs_user_confirmation"] = True
    return profile


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Create a confirmed or proposed ASMR subtitle run_profile.json.")
    parser.add_argument("project_root")
    parser.add_argument("--quality-mode", default="standard", choices=sorted(QUALITY_MODES))
    parser.add_argument("--flash-reasoning", choices=["off", "budget"], default="off",
                        help="Use budget only for a QC server supporting thinking_budget.")
    parser.add_argument("--secondary-asr-backend", choices=["local-asr-api", "python-whisper", "mlx_whisper", "faster-whisper"])
    parser.add_argument("--secondary-asr-model", default="")
    parser.add_argument("--secondary-asr-base-url", default="")
    parser.add_argument("--secondary-asr-max-seconds", type=int, default=120)
    parser.add_argument("--scope", default="ask", choices=["ask", "all", "selected_dirs", "selected_files"])
    parser.add_argument("--selected-audio-dir", action="append", default=[])
    parser.add_argument("--selected-audio-file", action="append", default=[])
    parser.add_argument("--output-format", default="vtt", choices=sorted(OUTPUT_FORMATS))
    parser.add_argument("--chunk-preset", default="", choices=["", *sorted(CHUNK_PRESETS)])
    parser.add_argument("--qc-tier", default="", choices=["", *sorted(QC_TIERS)])
    parser.add_argument("--asr-backend", default=DEFAULT_PROFILE["stages"]["asr"]["backend"])
    parser.add_argument("--asr-base-url", default=DEFAULT_PROFILE["stages"]["asr"]["base_url"])
    parser.add_argument("--asr-model", default=DEFAULT_PROFILE["stages"]["asr"]["model"])
    parser.add_argument("--reuse-existing-asr", action="store_true")
    parser.add_argument("--translate-backend", default=DEFAULT_PROFILE["stages"]["translate"]["backend"])
    parser.add_argument("--translate-base-url", default=DEFAULT_PROFILE["stages"]["translate"]["base_url"])
    parser.add_argument("--translate-model", default=DEFAULT_PROFILE["stages"]["translate"]["model"])
    parser.add_argument("--qc-backend", default=DEFAULT_PROFILE["stages"]["qc"]["backend"])
    parser.add_argument("--qc-base-url", default=DEFAULT_PROFILE["stages"]["qc"]["base_url"])
    parser.add_argument("--qc-model", default=DEFAULT_PROFILE["stages"]["qc"]["model"])
    parser.add_argument("--translate-tool", default="")
    parser.add_argument("--qc-tool", default="")
    parser.add_argument("--audio-source-report", default="")
    parser.add_argument("--confirmed", action="store_true")
    parser.add_argument("--confirmation-source", default="", choices=["", *sorted(CONFIRMATION_SOURCES)])
    parser.add_argument("--confirmation-text", default="", help="User confirmation text or concise summary.")
    parser.add_argument("--preflight-questions-presented", action="store_true")
    parser.add_argument("--preflight-questionnaire", default="", help="Generated preflight_questionnaire.md shown to the user before confirmation.")
    parser.add_argument(
        "--confirmed-item",
        action="append",
        default=[],
        choices=sorted(REQUIRED_CONFIRMATION_ITEMS | {"wav_only_asr_strategy", "composite_asr"}),
        help="A choice explicitly confirmed by the user. Repeat for every required item.",
    )
    parser.add_argument("--audio-scope-summary", default="")
    parser.add_argument("--audio-scope-report", default="")
    parser.add_argument("--wav-only-asr-required", action="store_true", help="Set only when the selected ASR-input report found WAV-only tracks.")
    parser.add_argument("--wav-only-asr-strategy", choices=sorted(WAV_ONLY_ASR_STRATEGIES), default="not_applicable")
    parser.add_argument("--wav-only-asr-report", default="")
    parser.add_argument("--wav-only-asr-track", action="append", default=[])
    parser.add_argument(
        "--assume-defaults-authorized",
        action="store_true",
        help="Use only when the user explicitly authorized defaults; sets confirmation_source=user_default_authorized.",
    )
    parser.add_argument("--note", action="append", default=[])
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args(argv)
    if args.assume_defaults_authorized and not args.confirmation_source:
        args.confirmation_source = "user_default_authorized"
    if args.confirmed and not args.confirmation_source:
        raise SystemExit(
            "--confirmed now requires --confirmation-source. Use explicit_user, user_default_authorized, or imported_existing."
        )
    if args.confirmed and not args.preflight_questionnaire:
        raise SystemExit("--confirmed requires --preflight-questionnaire generated by render_preflight_questionnaire.py.")
    if args.wav_only_asr_required and args.wav_only_asr_strategy == "not_applicable":
        raise SystemExit("--wav-only-asr-required requires --wav-only-asr-strategy mp3_cache or original_wav.")

    return args


def save_profile(args):
    """Called under the project workflow lock."""
    path = profile_path(Path(args.project_root))
    existing = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
    if existing and not args.overwrite:
        raise SystemExit(f"Run profile exists: {path}; pass --overwrite to replace it.")
    profile = build_profile(args, existing)
    if args.confirmed and not profile["confirmed"]:
        raise SystemExit("Invalid confirmation: " + ", ".join(profile["missing"]))
    write_json(path, profile)
    return profile


def main() -> int:
    args = parse_args()
    root = Path(args.project_root)
    with workflow_lock(root):
        profile = save_profile(args)
    print(profile_path(root).as_posix())
    if profile["needs_user_confirmation"]:
        print("NEEDS_USER_CONFIRMATION")
        if profile["missing"]:
            print("missing: " + ", ".join(profile["missing"]))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except TimeoutError as exc:
        raise SystemExit(str(exc)) from exc
