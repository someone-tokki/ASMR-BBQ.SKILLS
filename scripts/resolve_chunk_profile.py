#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from workflow_io import now_utc, read_json, write_json


PROFILE_FILE = Path(__file__).resolve().parents[1] / "data" / "model_chunk_profiles.json"


def model_class_from_profile(profile: dict[str, Any], stage: str) -> str:
    stages = profile.get("stages", {}) if isinstance(profile.get("stages"), dict) else {}
    stage_data = stages.get(stage, {}) if isinstance(stages.get(stage), dict) else {}
    value = str(stage_data.get("model_class") or "").strip()
    return value or "unknown"


def load_profiles(path: Path | None) -> dict[str, Any]:
    profiles = read_json(path or PROFILE_FILE)["profiles"]
    if not isinstance(profiles, dict) or "unknown" not in profiles:
        raise ValueError("Invalid chunk profile table")
    return profiles


def apply_limits(args, stage: str) -> dict:
    from manage_model_profile import load_effective_profile
    profile = load_effective_profile(Path(args.project_root))
    model_class = args.model_class or model_class_from_profile(profile, stage)
    _, defaults, _ = resolve_profile(model_class, load_profiles(None))
    if getattr(args, "chunk_profile", None):
        report = read_json(Path(args.chunk_profile))
        target = report.get("target", {})
        if (report.get("stage") != stage or target.get("model") != args.model
                or str(target.get("base_url", "")).rstrip("/") != args.base_url
                or target.get("backend") != profile["stages"][stage]["backend"]):
            raise SystemExit("Chunk profile does not match the confirmed model stage")
        defaults = report["defaults"]
    limits = defaults[stage]
    if limits.get("bulk_translation") is False and not args.plan_only:
        raise SystemExit("Model class unsuitable for bulk translation")
    for key in ("target_chars", "hard_chars", "max_chunk_size", "min_chunk_size"):
        bound = limits.get("light_" + key, limits.get(key))
        if bound:
            setattr(args, key, min(getattr(args, key), bound))
    args.reasoning_token_budget = max(args.reasoning_token_budget, limits.get("reasoning_token_budget", 0))
    return limits


def resolve_profile(model_class: str, profiles: dict[str, Any]) -> tuple[str, dict[str, Any], list[str]]:
    notes: list[str] = []
    if model_class in profiles:
        return model_class, profiles[model_class], notes
    if model_class.startswith("reasoning") and model_class != "reasoning_or_unknown":
        notes.append("Model class looks reasoning-like; using reasoning_verified profile defaults.")
        return "reasoning_verified", profiles["reasoning_verified"], notes
    if model_class in {"non_reasoning_instruct", "balanced", "fast", "translation", "qc"}:
        notes.append("Model class is non-reasoning-like; using balanced_non_reasoning profile defaults.")
        return "balanced_non_reasoning", profiles["balanced_non_reasoning"], notes
    notes.append("Unknown model class; using conservative safe defaults and require model probe before bulk work.")
    return "unknown", profiles["unknown"], notes


def main() -> int:
    parser = argparse.ArgumentParser(description="Resolve model-aware chunk profiles for translation and QC.")
    parser.add_argument("project_root")
    parser.add_argument("stage", choices=["translate", "qc"])
    parser.add_argument("--model-stage-report", default="", help="Optional JSON report from prepare_model_stage.py.")
    parser.add_argument("--model-profile", default="", help="Optional explicit model_profile.json path. Defaults to <project_root>/model_profile.json.")
    parser.add_argument("--profile-file", default="", help="Defaults to data/model_chunk_profiles.json next to this script when present.")
    parser.add_argument("--config", default="", help="Optional project_config.json path.")
    parser.add_argument("--json-out", default="")
    args = parser.parse_args()

    root = Path(args.project_root)
    model_profile_path = Path(args.model_profile) if args.model_profile else root / "model_profile.json"
    from manage_model_profile import load_effective_profile
    profile = read_json(model_profile_path) if args.model_profile else load_effective_profile(root)
    if args.config:
        config_path = Path(args.config)
        if config_path.exists():
            cfg = read_json(config_path)
            models = cfg.get("models", {}) if isinstance(cfg.get("models"), dict) else {}
            profile.setdefault("stages", {}).setdefault(args.stage, {})
            stage_data = profile["stages"][args.stage]
            if models.get(f"{args.stage}_model_class"):
                stage_data["model_class"] = models.get(f"{args.stage}_model_class")
    stage_data = profile.get("stages", {}).get(args.stage, {}) if isinstance(profile.get("stages"), dict) else {}
    model_class = str(stage_data.get("model_class") or "unknown")
    report: dict[str, Any] = {}
    if args.model_stage_report:
        report_path = Path(args.model_stage_report)
        if not report_path.is_file():
            raise SystemExit(f"Missing model stage report: {report_path}")
        report = read_json(report_path)
        target = report.get("target", {})
        if (report.get("stage") != args.stage or report.get("status") not in {"OK", "WARN"}
                or any(str(target.get(k, "")).rstrip("/") != str(stage_data.get(k, "")).rstrip("/")
                       for k in ("model", "base_url", "backend"))):
            raise SystemExit(f"Failed or mismatched model stage report: {report_path}")
        model_class = str(target.get("model_class") or model_class)
    profile_file = Path(args.profile_file) if args.profile_file else PROFILE_FILE
    profiles = load_profiles(profile_file)
    resolved_class, defaults, notes = resolve_profile(model_class, profiles)
    result = {
        "schema_version": 1,
        "created_at": now_utc(),
        "stage": args.stage,
        "model_class": resolved_class,
        "source_model_class": model_class,
        "target": {key: stage_data.get(key) for key in ("model", "base_url", "backend")},
        "defaults": defaults,
        "profile_file": profile_file.as_posix() if profile_file.exists() else "builtin",
        "notes": notes,
        "model_stage_report": args.model_stage_report,
    }
    if args.json_out:
        write_json(Path(args.json_out), result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
