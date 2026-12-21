#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from track_scope import signature


ASR_BACKENDS = {
    "local-asr-api": {"local-asr-api", "local-platform-asr-api", "local-service", "openai-compatible", "openai-audio", "api"},
    "python-whisper": {"python-whisper", "openai-whisper", "whisper"},
    "mlx_whisper": {"mlx_whisper", "mlx-whisper", "mlx"},
}


def canonical_asr(backend: str) -> str:
    return next((key for key, aliases in ASR_BACKENDS.items() if backend in aliases), backend)


MODEL_STAGES = {"asr", "translate", "qc"}
CONFIRMATION_SOURCES = {"explicit_user", "user_default_authorized", "imported_existing"}
REQUIRED_CONFIRMATION_ITEMS = {"scope", "quality_mode", "asr", "translate", "qc", "output_format"}
PREFLIGHT_MARKER = "<!-- ASMR-PREFLIGHT v1 required-items: scope,quality_mode,asr,translate,qc,output_format,wav_only_asr_strategy -->"


def load_profile(project_root: Path) -> dict[str, Any]:
    path = project_root / "run_profile.json"
    if not path.exists():
        raise SystemExit(
            "Preflight confirmation missing: run_profile.json not found. "
            "The agent must ask the user to confirm ASR/translation/QC models, quality mode, scope, and output format before running."
        )
    profile = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(profile, dict):
        raise SystemExit("Invalid run_profile.json")
    profile["_preflight_profile_root"] = project_root.resolve().as_posix()
    return profile


def require(condition: bool, message: str, errors: list[str]) -> None:
    if not condition:
        errors.append(message)


def validate(profile: dict[str, Any], stage: str) -> list[str]:
    errors: list[str] = []
    if profile.get("version") == 2:
        require(bool(profile.get("tracks")), "No confirmed tracks", errors)
        require(profile.get("profile_sha256") == signature(profile), "Profile changed after confirmation", errors)
    require(profile.get("confirmed") is True, "run_profile.json is not confirmed", errors)
    require(
        profile.get("confirmation_source") in CONFIRMATION_SOURCES,
        "confirmation_source is missing or invalid; auto mode is not user confirmation",
        errors,
    )
    confirmed_items = set(profile.get("confirmed_items", []))
    for item in sorted(REQUIRED_CONFIRMATION_ITEMS - confirmed_items):
        require(False, f"user confirmation for {item} is missing", errors)
    if profile.get("confirmation_source") == "user_default_authorized":
        require(bool(profile.get("confirmation_text")), "confirmation_text is required when defaults were user-authorized", errors)
    require(
        profile.get("preflight_questions_presented") is True,
        "preflight_questions_presented must be true; the agent must show the mandatory questions/summary before model calls",
        errors,
    )
    questionnaire = profile.get("preflight_questionnaire", {})
    if not isinstance(questionnaire, dict) or not questionnaire.get("path") or not questionnaire.get("sha256"):
        errors.append("generated preflight_questionnaire record is missing")
    else:
        questionnaire_path = Path(str(questionnaire["path"]))
        if not questionnaire_path.is_absolute():
            questionnaire_path = Path(str(profile.get("_preflight_profile_root", "."))) / questionnaire_path
        if not questionnaire_path.is_file():
            errors.append("generated preflight_questionnaire file is missing")
        else:
            content = questionnaire_path.read_text(encoding="utf-8")
            digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
            if PREFLIGHT_MARKER not in content:
                errors.append("preflight_questionnaire is not an ASMR-PREFLIGHT v1 checklist")
            if digest != questionnaire["sha256"]:
                errors.append("preflight_questionnaire changed after user confirmation; render and confirm it again")
    require(profile.get("quality_mode") in {"draft", "standard", "premium", "polish", "flash"}, "quality_mode is missing or invalid", errors)
    require(profile.get("output_format") in {"vtt", "srt", "both"}, "output_format is missing or invalid", errors)
    require(profile.get("scope") in {"all", "selected_dirs", "selected_files"}, "scope must be confirmed as all, selected_dirs, or selected_files", errors)
    if profile.get("scope") == "selected_dirs":
        require(bool(profile.get("selected_audio_dirs")), "selected_audio_dirs is required for selected_dirs scope", errors)
    if profile.get("scope") == "selected_files":
        require(bool(profile.get("selected_audio_files")), "selected_audio_files is required for selected_files scope", errors)
    if profile.get("scope") == "all":
        require(
            bool(profile.get("audio_scope_summary") or profile.get("audio_scope_report")),
            "scope=all requires audio_scope_summary or audio_scope_report so discovered folders were not silently skipped",
            errors,
        )
    stages = profile.get("stages", {}) if isinstance(profile.get("stages"), dict) else {}
    flash = profile.get("quality_mode") == "flash"
    if not all(isinstance(stages.get(name, {}), dict) for name in MODEL_STAGES):
        errors.append("Invalid model stage entry")
        return errors
    if flash:
        require(profile.get("version") == 2 and stages.get("qc", {}).get("tier") == "two-pass",
                "Flash requires a confirmed two-pass QC profile", errors)
    for role in ("translate", "qc"):
        entry = stages.get(role, {})
        if flash:
            allowed = ["off", "budget"] if role == "qc" else ["off"]
            require(entry.get("flash") in [{"version": 1, "reasoning": policy} for policy in allowed]
                    and entry.get("backend") != "mcp", "Flash requires HTTP chat stages and a valid reasoning policy", errors)
        elif "flash" in entry:
            errors.append("Flash settings require flash mode")
    if "composite_asr" in profile:
        from composite_asr import validate_config
        require(profile.get("version") == 2 and "composite_asr" in confirmed_items,
                "Confirm the secondary recognizer and its audio budget", errors)
        try:
            validate_config(profile)
        except ValueError as exc:
            errors.append(str(exc))
    names = MODEL_STAGES if stage == "all" else {stage}
    preparation = profile.get("asr_audio_preparation", {}) if isinstance(profile.get("asr_audio_preparation"), dict) else {}
    if "asr" in names and preparation.get("wav_only_choice_required") is True:
        require(
            preparation.get("wav_only_strategy") in {"mp3_cache", "original_wav"},
            "selected WAV-only ASR tracks require wav_only_strategy=mp3_cache or original_wav",
            errors,
        )
        require(bool(preparation.get("wav_only_report")), "selected WAV-only ASR tracks require wav_only_report", errors)
        require(
            "wav_only_asr_strategy" in confirmed_items,
            "user confirmation for WAV-only MP3-cache/original-WAV choice is missing",
            errors,
        )
    for name in names:
        current = stages.get(name, {}) if isinstance(stages.get(name), dict) else {}
        backend = current.get("backend")
        require(bool(backend), f"{name}.backend is missing", errors)
        if name == "qc" and profile.get("version") == 2:
            from workflow_policy import resolve_qc_tier
            try:
                resolve_qc_tier(profile.get("quality_mode"), backend, current.get("tier", ""))
            except ValueError as exc:
                errors.append(f"Reconfirm QC: {exc}")
        if backend in {"none", "off"} or (name == "qc" and current.get("tier") == "off"):
            require(name == "qc" and profile.get("quality_mode") == "draft",
                    f"{name} cannot be disabled in this mode", errors)
            continue
        if name == "asr" and (current.get("reuse_existing") or backend == "reuse_existing"):
            continue
        if backend == "mcp":
            require(name != "asr" and bool(current.get("tool")), f"{name}.tool is missing", errors)
            continue
        require(bool(current.get("model")), f"{name}.model is missing", errors)
        api_backend = backend in ASR_BACKENDS["local-asr-api"]
        if name != "asr" or current.get("base_url") or (api_backend and profile.get("version") == 2):
            url = urlsplit(current.get("base_url") or "")
            require(url.scheme in {"http", "https"} and bool(url.hostname) and not (
                url.username or url.password or url.query or url.fragment), f"{name}.base_url is missing or invalid", errors)
        if name == "asr" and backend in ASR_BACKENDS["python-whisper"] | ASR_BACKENDS["mlx_whisper"]:
            require(not current.get("base_url"), "Local Whisper does not use an API URL", errors)
        if name == "asr" and backend == "auto" and current.get("base_url"):
            from media_inputs import local_url
            require(local_url(current["base_url"]), "Remote ASR requires explicit backend", errors)
        if name != "asr":
            require(str(current.get("model", "")).lower() not in {"large-v3", "whisper", "whisper-large-v3"},
                    f"{name}.model looks like an ASR model", errors)
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description="Hard gate before ASMR subtitle model calls.")
    parser.add_argument("project_root")
    parser.add_argument("--stage", default="all", choices=["all", "asr", "translate", "qc"])
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    profile = load_profile(Path(args.project_root))
    errors = validate(profile, args.stage)
    result = {"ok": not errors, "stage": args.stage, "errors": errors}
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif errors:
        print("Preflight confirmation invalid.")
        for error in errors:
            print(f"- {error}")
    else:
        print(f"Preflight OK for {args.stage}")
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
