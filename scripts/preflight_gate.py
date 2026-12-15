from __future__ import annotations

import argparse
from pathlib import Path

from check_preflight import ASR_BACKENDS, load_profile, validate
from workflow_io import api_key


def add_preflight_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--project-root",
        required=True,
        help="Project root containing the confirmed run_profile.json. Required for every ASR, translation, and QC model call.",
    )


def enforce_preflight(args: argparse.Namespace, stage: str, backend: str = '') -> dict:
    profile = load_profile(Path(args.project_root))
    errors = validate(profile, stage)
    entry = profile.get("stages", {}).get(stage, {})
    approved = entry.get("backend")
    if approved in {"none", "off", "mcp", "reuse_existing", "external"} or entry.get("reuse_existing") or entry.get("tier") == "off":
        errors.append(f"Direct {stage} calls are disabled for {approved}")
    if stage == "asr":
        if approved != "auto" and approved not in ASR_BACKENDS.get(backend, {backend}):
            errors.append("ASR backend differs from confirmation")
        if approved == "auto" and backend == "mlx_whisper":
            errors.append("MLX requires an explicit backend")
    elif approved not in {"auto", "openai-compatible", "omlx", "ollama", "lmstudio", "local-api", "openai"}:
        errors.append("Unsupported chat backend")
    for field in ("model", "base_url"):
        if field == "base_url" and stage == "asr" and backend != "local-asr-api":
            continue
        value = entry.get(field) or ""
        if field == "base_url":
            value = value.rstrip("/")
        supplied = getattr(args, field, None)
        if not value or (supplied and (supplied.rstrip("/") if field == "base_url" else supplied) != value):
            errors.append(f"{stage}.{field} differs from confirmation or is unspecified")
        setattr(args, field, value)
    if errors:
        message = [
            f"Preflight gate blocked {stage}. Ask the user the mandatory Preflight questions, "
            "write a confirmed run_profile.json, then retry.",
        ]
        message.extend(f"- {error}" for error in errors)
        raise SystemExit("\n".join(message))
    args.api_key = api_key(stage, getattr(args, "api_key", None), profile)
    args.run_profile = profile
    return profile
