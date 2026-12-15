#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from concurrent.futures import as_completed, ThreadPoolExecutor
from pathlib import Path
from typing import Any

from tqdm import tqdm

from preflight_gate import add_preflight_args, enforce_preflight
from track_scope import check_subtitles
from translate_srt_omlx import apply_preset, PRESETS
from workflow_io import now_utc, visible_files, write_json


def build_command(args: argparse.Namespace, input_srt: Path, output_srt: Path, position: int) -> list[str]:
    command = [
        sys.executable,
        args.script,
        str(input_srt),
        str(output_srt),
        "--preset",
        args.preset,
        "--chunk-size",
        str(args.chunk_size),
        "--progress-position",
        str(position),
    ]
    optional_pairs = [
        ("model", "--model"),
        ("base_url", "--base-url"),
        ("chunk_mode", "--chunk-mode"),
        ("min_chunk_size", "--min-chunk-size"),
        ("max_chunk_size", "--max-chunk-size"),
        ("target_chars", "--target-chars"),
        ("hard_chars", "--hard-chars"),
        ("context_before", "--context-before"),
        ("context_after", "--context-after"),
        ("timeout", "--timeout"),
        ("model_class", "--model-class"),
        ("chunk_profile", "--chunk-profile"),
        ("reasoning_token_budget", "--reasoning-token-budget"),
        ("sleep", "--sleep"),
    ]
    for attr, flag in optional_pairs:
        value = getattr(args, attr)
        if value is not None:
            command.extend([flag, str(value)])
    if args.overwrite_edited:
        command.append("--overwrite-edited")
    if args.no_resume:
        command.append("--no-resume")
    if args.force:
        command.append("--force")
    if args.plan_only:
        command.append("--plan-only")
    if args.project_root:
        command.extend(["--project-root", args.project_root])
    return command


def translate_one(args: argparse.Namespace, input_srt: Path, output_dir: Path, position: int) -> dict[str, Any]:
    started = time.monotonic()
    output_srt = output_dir / input_srt.name.replace(".ja.asr.srt", ".zh.srt")
    command = build_command(args, input_srt, output_srt, position)
    subprocess.run(command, check=True, env={**os.environ, "TRANSLATE_API_KEY": args.api_key})
    return {
        "input": input_srt.as_posix(),
        "output": output_srt.as_posix(),
        "status": "success",
        "duration_sec": time.monotonic() - started,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input-dir", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--api-key")
    parser.add_argument("--model", default=None)
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--preset", choices=sorted(PRESETS))
    parser.add_argument("--chunk-size", default=None)
    parser.add_argument("--chunk-mode", default=None)
    parser.add_argument("--min-chunk-size", default=None)
    parser.add_argument("--max-chunk-size", default=None)
    parser.add_argument("--target-chars", default=None)
    parser.add_argument("--hard-chars", default=None)
    parser.add_argument("--context-before", default=None)
    parser.add_argument("--context-after", default=None)
    parser.add_argument("--timeout", default=None)
    parser.add_argument("--chunk-profile", help="JSON from resolve_chunk_profile.py")
    parser.add_argument("--model-class", default=None)
    parser.add_argument("--reasoning-token-budget", default=None)
    parser.add_argument("--sleep", default=None)
    parser.add_argument("--workers", type=int, default=1, help="Translate multiple files concurrently. Keep 1 for most local 27B runs.")
    parser.add_argument("--overwrite-edited", action="store_true")
    parser.add_argument("--profile", default="", help="Write batch translation timing profile JSON.")
    parser.add_argument("--no-resume", action="store_true", help="Pass --no-resume to translate_srt_omlx.py.")
    parser.add_argument("--force", action="store_true", help="Rerun files/chunks even if outputs or caches exist.")
    parser.add_argument("--plan-only", action="store_true", help="Build per-file translation manifests without calling the model.")
    parser.add_argument("--script", default=str(Path(__file__).with_name("translate_srt_omlx.py")))
    add_preflight_args(parser)
    args = parser.parse_args()
    profile = enforce_preflight(args, "translate")
    args.preset = args.preset or profile.get("chunk_preset", "fast")
    apply_preset(args)

    input_dir = Path(args.input_dir)
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    input_srts = visible_files(input_dir, "*.ja.asr.srt")
    if not input_srts:
        raise SystemExit("No ASR subtitles")
    check_subtitles(profile, input_srts)
    started = time.monotonic()
    records: list[dict[str, Any]] = []

    with tqdm(
        total=len(input_srts),
        desc="batch translate",
        unit="file",
        dynamic_ncols=True,
        bar_format="{l_bar}{bar:32}| {n_fmt}/{total_fmt} {unit} [{elapsed}<{remaining}, {rate_fmt}] {postfix}",
        position=0,
    ) as progress:
        if args.workers <= 1:
            for input_srt in input_srts:
                progress.set_postfix_str(input_srt.name)
                progress.write(f"BATCH_TRANSLATE {input_srt.name}")
                record = translate_one(args, input_srt, output_dir, 1)
                records.append(record)
                progress.update(1)
        else:
            with ThreadPoolExecutor(max_workers=args.workers) as executor:
                futures = {
                    executor.submit(translate_one, args, input_srt, output_dir, 1 + (index % args.workers)): input_srt
                    for index, input_srt in enumerate(input_srts)
                }
                for future in as_completed(futures):
                    input_srt = futures[future]
                    progress.set_postfix_str(input_srt.name)
                    record = future.result()
                    records.append(record)
                    progress.write(f"{record['status'].upper()} {input_srt.name}")
                    progress.update(1)

    if args.profile:
        profile = {
            "version": 1,
            "stage": "batch_translate",
            "input_dir": input_dir.as_posix(),
            "output_dir": output_dir.as_posix(),
            "duration_sec": time.monotonic() - started,
            "files": len(input_srts),
            "workers": args.workers,
            "preset": args.preset,
            "settings": {
                "chunk_mode": args.chunk_mode,
                "chunk_size": args.chunk_size,
                "min_chunk_size": args.min_chunk_size,
                "max_chunk_size": args.max_chunk_size,
                "target_chars": args.target_chars,
                "hard_chars": args.hard_chars,
                "context_before": args.context_before,
                "context_after": args.context_after,
                "model": args.model,
                "base_url": args.base_url,
            },
            "records": records,
            "updated_at": now_utc(),
        }
        profile_path = Path(args.profile)
        write_json(profile_path, profile)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
