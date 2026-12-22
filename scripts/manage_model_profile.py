#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from workflow_io import workflow_lock, now_utc, read_json, write_json


PROFILE_NAME = "model_profile.json"
PROFILE_VERSION = 1
STAGES = ("asr", "translate", "qc")
DEFAULT_PROFILE = {
    "profile_version": PROFILE_VERSION,
    "description": "User-editable stage model preferences for ASMR subtitle work. No API keys or secrets.",
    "defaults": {
        "local_chat_base_url": "http://127.0.0.1:8000/v1",
        "asr_base_url": "",
        "asr_model": "large-v3",
        "translate_model": "Qwen2.5-32B-Instruct-GGUF-Q4_K_M",
        "qc_model": "Qwen2.5-32B-Instruct-GGUF-Q4_K_M",
    },
    "stages": {
        "asr": {
            "backend": "auto",
            "base_url": "",
            "model": "large-v3",
            "interface": "/audio/transcriptions",
            "notes": "Use a Whisper-class model. Auto probes local platform ASR first, then fallbacks.",
        },
        "translate": {
            "backend": "auto",
            "base_url": "http://127.0.0.1:8000/v1",
            "model": "Qwen2.5-32B-Instruct-GGUF-Q4_K_M",
            "interface": "/chat/completions",
            "notes": "Use a non-reasoning instruct/chat model suitable for Japanese-to-Chinese ASMR translation. Probe Qwen3.x reasoning models before bulk use.",
            "model_class": "non_reasoning_instruct",
            "behavior_probe_required": True,
            "require_non_thinking": False,
        },
        "qc": {
            "backend": "auto",
            "base_url": "http://127.0.0.1:8000/v1",
            "model": "Qwen2.5-32B-Instruct-GGUF-Q4_K_M",
            "interface": "/chat/completions",
            "notes": "Can be a faster non-reasoning model for light QC or a stronger verified model for deep QC.",
            "model_class": "non_reasoning_instruct",
            "behavior_probe_required": True,
            "require_non_thinking": False,
        },
    },
    "stage_overrides": [],
}


def profile_path(project_root: Path) -> Path:
    if project_root.name == PROFILE_NAME:
        return project_root
    return project_root / PROFILE_NAME


def config_path(project_root: Path) -> Path:
    if project_root.name == "project_config.json":
        return project_root
    return project_root / "project_config.json"


def run_profile_path(project_root: Path) -> Path:
    if project_root.name == "run_profile.json":
        return project_root
    return project_root / "run_profile.json"


def deep_copy(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False))


def load_profile(project_root: Path) -> dict[str, Any]:
    path = profile_path(project_root)
    if path.exists():
        return read_json(path)
    return deep_copy(DEFAULT_PROFILE)


def merge_project_config(profile: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    models = config.get("models", {}) if isinstance(config.get("models"), dict) else {}
    stages = profile.setdefault("stages", {})
    for name in ("translate", "qc"):
        settings = stages.setdefault(name, {})
        old = tuple(settings.get(key, "") for key in ("model", "backend", "base_url"))
        new = tuple(models.get(name + "_" + key) or
                    (models.get("translate_base_url") if name == "qc" and key == "base_url" else "")
                    or value for key, value in zip(("model", "backend", "base_url"), old))
        if old != new:
            settings.update(model_class="unknown", behavior_probe_required=True)
    if models.get("asr_backend"):
        stages.setdefault("asr", {})["backend"] = models.get("asr_backend")
    if models.get("asr_base_url"):
        stages.setdefault("asr", {})["base_url"] = models.get("asr_base_url")
    if models.get("asr_model"):
        stages.setdefault("asr", {})["model"] = models.get("asr_model")
    if models.get("translate_backend"):
        stages.setdefault("translate", {})["backend"] = models.get("translate_backend")
    if models.get("translate_base_url"):
        stages.setdefault("translate", {})["base_url"] = models.get("translate_base_url")
        stages.setdefault("qc", {})["base_url"] = models.get("translate_base_url")
    if models.get("translate_model"):
        stages.setdefault("translate", {})["model"] = models.get("translate_model")
    if models.get("translate_model_class"):
        stages.setdefault("translate", {})["model_class"] = models.get("translate_model_class")
    if models.get("translate_behavior_probe_required") is not None:
        stages.setdefault("translate", {})["behavior_probe_required"] = bool(models.get("translate_behavior_probe_required"))
    if models.get("translate_require_non_thinking") is not None:
        stages.setdefault("translate", {})["require_non_thinking"] = bool(models.get("translate_require_non_thinking"))
    if models.get("qc_base_url"):
        stages.setdefault("qc", {})["base_url"] = models.get("qc_base_url")
    if models.get("qc_backend"):
        stages.setdefault("qc", {})["backend"] = models.get("qc_backend")
    if models.get("qc_model"):
        stages.setdefault("qc", {})["model"] = models.get("qc_model")
    if models.get("qc_model_class"):
        stages.setdefault("qc", {})["model_class"] = models.get("qc_model_class")
    if models.get("qc_behavior_probe_required") is not None:
        stages.setdefault("qc", {})["behavior_probe_required"] = bool(models.get("qc_behavior_probe_required"))
    if models.get("qc_require_non_thinking") is not None:
        stages.setdefault("qc", {})["require_non_thinking"] = bool(models.get("qc_require_non_thinking"))
    return profile


def merge_run_profile(profile: dict[str, Any], run_profile: dict[str, Any]) -> dict[str, Any]:
    stages = run_profile.get("stages", {}) if isinstance(run_profile.get("stages"), dict) else {}
    target = profile.setdefault("stages", {})
    for stage_name in STAGES:
        source = stages.get(stage_name, {}) if isinstance(stages.get(stage_name), dict) else {}
        if not source:
            continue
        stage_data = target.setdefault(stage_name, {})
        if "flash" in source:
            stage_data["flash"] = source["flash"]
        else:
            stage_data.pop("flash", None)
        if (stage_name != "asr" and any(source.get(key, stage_data.get(key)) != stage_data.get(key)
                                       for key in ("model", "backend", "base_url", "interface"))
                and not source.get("model_class")):
            stage_data.update(model_class="unknown", behavior_probe_required=True)
        for key in ("backend", "base_url", "model", "tool", "tier", "reuse_existing", "model_class"):
            if key in source:
                stage_data[key] = source[key]
        if stage_name == "asr":
            stage_data.setdefault("interface", "/audio/transcriptions")
        else:
            stage_data.setdefault("interface", "/chat/completions")
    profile["updated_at"] = now_utc()
    profile.setdefault("stage_overrides", []).append(
        {
            "source": "run_profile.json",
            "quality_mode": run_profile.get("quality_mode", ""),
            "scope": run_profile.get("scope", ""),
            "output_format": run_profile.get("output_format", ""),
            "updated_at": now_utc(),
        }
    )
    return profile


def confirmed_run(project_root: Path):
    if not run_profile_path(project_root).exists():
        return None
    from check_preflight import load_profile as load_run, validate
    run = load_run(project_root)
    if not run.get("confirmed"):
        return None
    errors = validate(run, "all")
    if errors:
        raise SystemExit(", ".join(errors))
    return run


def load_effective_profile(project_root: Path, from_config=True, from_run_profile=True):
    profile = load_profile(project_root)
    cfg = config_path(project_root)
    if from_config and cfg.exists():
        profile = merge_project_config(profile, read_json(cfg))
    if from_run_profile and (run := confirmed_run(project_root)):
        profile = merge_run_profile(profile, run)
    return profile


def resolve_stage(profile: dict[str, Any], stage: str) -> dict[str, Any]:
    if stage not in STAGES:
        raise SystemExit(f"Unknown stage: {stage}")
    defaults = profile.get("defaults", {}) if isinstance(profile.get("defaults"), dict) else {}
    stages = profile.get("stages", {}) if isinstance(profile.get("stages"), dict) else {}
    data = stages.get(stage, {}) if isinstance(stages.get(stage), dict) else {}
    result = {
        "stage": stage,
        "backend": str(data.get("backend") or "auto"),
        "base_url": str(data.get("base_url") or ""),
        "model": str(data.get("model") or ""),
        "interface": str(data.get("interface") or ""),
        "notes": str(data.get("notes") or ""),
        "model_class": str(data.get("model_class") or "reasoning_or_unknown"),
        "behavior_probe_required": bool(data.get("behavior_probe_required", True)),
        "require_non_thinking": bool(data.get("require_non_thinking", False)),
    }
    if result["backend"] in {"mcp", "off", "none", "reuse_existing"} or data.get("tier") == "off" or data.get("reuse_existing"):
        result.update(base_url="", tool=data.get("tool", ""), disabled=True)
        return result
    if stage == "asr":
        result["model"] = result["model"] or str(defaults.get("asr_model") or "large-v3")
        result["base_url"] = result["base_url"] or str(defaults.get("asr_base_url") or "")
        result["interface"] = result["interface"] or "/audio/transcriptions"
    elif stage == "translate":
        result["model"] = result["model"] or str(defaults.get("translate_model") or "")
        result["base_url"] = result["base_url"] or str(defaults.get("local_chat_base_url") or "")
        result["interface"] = result["interface"] or "/chat/completions"
    else:
        result["model"] = result["model"] or str(defaults.get("qc_model") or defaults.get("translate_model") or "")
        result["base_url"] = result["base_url"] or str(defaults.get("local_chat_base_url") or "")
        result["interface"] = result["interface"] or "/chat/completions"
    return result


def print_shell(stage: dict[str, Any]) -> None:
    prefix = stage["stage"].upper()
    print(f"{prefix}_BACKEND={stage['backend']}")
    if stage.get("base_url"):
        print(f"{prefix}_BASE_URL={stage['base_url']}")
    print(f"{prefix}_MODEL={stage['model']}")
    print(f"{prefix}_INTERFACE={stage['interface']}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage user-editable stage model preferences for ASMR subtitle projects.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    init = subparsers.add_parser("init", help="Create model_profile.json.")
    init.add_argument("project_root")
    init.add_argument("--from-config", action="store_true", help="Seed profile from project_config.json when present.")
    init.add_argument("--overwrite", action="store_true")

    show = subparsers.add_parser("show", help="Show model_profile.json.")
    show.add_argument("project_root")

    set_stage = subparsers.add_parser("set-stage", help="Update one stage in model_profile.json.")
    set_stage.add_argument("project_root")
    set_stage.add_argument("stage", choices=STAGES)
    set_stage.add_argument("--backend")
    set_stage.add_argument("--base-url")
    set_stage.add_argument("--model")
    set_stage.add_argument("--interface")
    set_stage.add_argument("--notes")
    set_stage.add_argument("--model-class")
    set_stage.add_argument("--behavior-probe-required", dest="behavior_probe_required", action=argparse.BooleanOptionalAction, default=None)
    set_stage.add_argument("--require-non-thinking", dest="require_non_thinking", action=argparse.BooleanOptionalAction, default=None)

    resolve = subparsers.add_parser("resolve", help="Resolve effective backend/base_url/model for a stage.")
    resolve.add_argument("project_root")
    resolve.add_argument("stage", choices=STAGES)
    resolve.add_argument("--json", action="store_true")
    resolve.add_argument("--from-config", action="store_true", help="Let project_config.json override missing/profile values.")

    sync_run = subparsers.add_parser("sync-run-profile", help="Sync stage backend/base_url/model from run_profile.json.")
    sync_run.add_argument("project_root")
    sync_run.add_argument("--run-profile", default="", help="Defaults to <project_root>/run_profile.json.")

    args = parser.parse_args()
    root = Path(args.project_root)
    if args.command in {"init", "sync-run-profile", "set-stage"}:
        with workflow_lock(profile_path(root).parent):
            return execute(root, args)
    return execute(root, args)


def execute(root, args):
    if args.command == "init":
        path = profile_path(root)
        if path.exists() and not args.overwrite:
            raise SystemExit(f"Profile exists: {path}; pass --overwrite to replace it.")
        profile = deep_copy(DEFAULT_PROFILE)
        if args.from_config and config_path(root).exists():
            profile = merge_project_config(profile, read_json(config_path(root)))
        profile["created_at"] = now_utc()
        profile["updated_at"] = now_utc()
        write_json(path, profile)
        print(path.as_posix())
        return 0

    if args.command == "show":
        print(json.dumps(load_profile(root), ensure_ascii=False, indent=2))
        return 0

    if args.command == "sync-run-profile":
        path = profile_path(root)
        profile = load_profile(root)
        run_path = Path(args.run_profile) if args.run_profile else run_profile_path(root)
        run_profile = read_json(run_path)
        from check_preflight import validate
        errors = validate({**run_profile, "_preflight_profile_root": str(run_path.resolve().parent)}, "all")
        if errors:
            raise SystemExit(", ".join(errors))
        profile = merge_run_profile(profile, run_profile)
        write_json(path, profile)
        print(path.as_posix())
        return 0

    if args.command == "set-stage":
        path = profile_path(root)
        profile = load_profile(root)
        stage_data = profile.setdefault("stages", {}).setdefault(args.stage, {})
        for arg_name, key in [
            ("backend", "backend"),
            ("base_url", "base_url"),
            ("model", "model"),
            ("interface", "interface"),
            ("notes", "notes"),
            ("model_class", "model_class"),
        ]:
            value = getattr(args, arg_name)
            if value is not None:
                stage_data[key] = value
        if args.behavior_probe_required is not None:
            stage_data["behavior_probe_required"] = args.behavior_probe_required
        if args.require_non_thinking is not None:
            stage_data["require_non_thinking"] = args.require_non_thinking
        profile["updated_at"] = now_utc()
        write_json(path, profile)
        print(path.as_posix())
        return 0

    profile = load_profile(root)
    profile = load_effective_profile(root, args.from_config)
    stage = resolve_stage(profile, args.stage)
    if args.json:
        print(json.dumps(stage, ensure_ascii=False, indent=2))
    else:
        print_shell(stage)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except TimeoutError as exc:
        raise SystemExit(str(exc)) from exc
