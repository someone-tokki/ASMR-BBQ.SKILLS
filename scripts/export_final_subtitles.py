#!/usr/bin/env python3
from __future__ import annotations

import argparse
from pathlib import Path

from subtitle_io import checked_srt, compose_srt_text, compose_vtt, read_subtitles
from validate_subtitles import check_subtitles
from workflow_io import digest, file_digest, read_json, visible_files, write_json, write_text_atomic


OUTPUT_FORMATS = {"vtt", "srt", "both"}


def rel(path: Path, base: Path) -> Path:
    try:
        return path.relative_to(base)
    except ValueError:
        return Path(path.name)


def output_paths(input_path: Path, input_root: Path, output_dir: Path, output_format: str) -> list[Path]:
    relative = rel(input_path, input_root)
    paths: list[Path] = []
    if output_format in {"srt", "both"}:
        paths.append(output_dir / relative)
    if output_format in {"vtt", "both"}:
        paths.append(output_dir / relative.with_suffix(".vtt"))
    return paths


def collect_inputs(input_path: Path, pattern: str, recursive: bool) -> tuple[list[Path], Path]:
    if input_path.is_dir():
        glob_pattern = f"**/{pattern}" if recursive else pattern
        files = visible_files(input_path, glob_pattern)
        if not files:
            raise SystemExit(f"No SRT files matched {glob_pattern!r} in {input_path}")
        return files, input_path
    if not input_path.exists():
        raise SystemExit(f"Input does not exist: {input_path}")
    if input_path.suffix.lower() != ".srt":
        raise SystemExit(f"Input must be an .srt file or directory: {input_path}")
    return [input_path], input_path.parent


def export_files(inputs, input_root, output_dir, output_format, overwrite):
    root = output_dir.resolve()
    provenance = root.parent / f".{root.name}.subtitle_exports.json"
    ledger = read_json(provenance) if provenance.exists() else {}
    jobs = {}
    for source in inputs:
        cues = checked_srt(source)
        if any(issue.level == "error" for issue in check_subtitles(source, cues)):
            raise ValueError(f"Invalid reviewed subtitles: {source}")
        for target in output_paths(source, input_root, output_dir, output_format):
            if target.is_symlink() or not target.resolve().is_relative_to(root) or source.resolve() == target.resolve():
                raise ValueError(f"Unsafe export target: {target}")
            key = target.resolve().relative_to(root).as_posix().casefold()
            entry = ledger.get(key, {})
            if key in jobs or (target.exists() and entry.get("source_id") != digest(str(source.resolve()))):
                raise ValueError(f"Unverified or conflicting delivery name: {target}")
            if target.exists() and file_digest(target) != entry.get("sha256"):
                raise ValueError(f"Final subtitle edited outside this export: {target}")
            if target.exists() and not overwrite and cues != read_subtitles(target):
                raise ValueError(f"Existing export differs, specify --overwrite: {target}")
            jobs[key] = source, target, cues
    results = []
    for key, (source, target, cues) in jobs.items():
        status = "skipped_exists"
        if overwrite or not target.exists():
            write_text_atomic(target, (compose_vtt if target.suffix == ".vtt" else compose_srt_text)(cues))
            status = "wrote"
        if read_subtitles(target) != cues:
            raise ValueError(f"Export verification failed: {target}")
        ledger[key] = {"source_id": digest(str(source.resolve())), "sha256": file_digest(target)}
        results.append({"input": str(source), "output": str(target), "status": status})
    write_json(provenance, ledger)
    return results


def export_file(input_path, input_root, output_dir, output_format, overwrite):
    return export_files([input_path], input_root, output_dir, output_format, overwrite)


def main() -> int:
    parser = argparse.ArgumentParser(description="Export final ASMR subtitles from reviewed .zh.srt work files.")
    parser.add_argument("input", help="Input .srt file or directory, normally $ZH_SRT_DIR.")
    parser.add_argument("output_dir", help="Final subtitle directory, normally $FINAL_SUBTITLE_DIR.")
    parser.add_argument("--format", default="vtt", choices=sorted(OUTPUT_FORMATS), help="Final output format.")
    parser.add_argument("--glob", default="*.zh.srt", help="Glob used when input is a directory.")
    parser.add_argument("--recursive", action="store_true", help="Search input directory recursively.")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing final subtitle files.")
    parser.add_argument("--json-out", help="Write a JSON export report.")
    args = parser.parse_args()

    input_path = Path(args.input)
    output_dir = Path(args.output_dir)
    input_files, input_root = collect_inputs(input_path, args.glob, args.recursive)

    results = export_files(input_files, input_root, output_dir, args.format, args.overwrite)

    for item in results:
        print(f"{item['status'].upper()} {item['output']}")

    report = {
        "input": input_path.as_posix(),
        "output_dir": output_dir.as_posix(),
        "format": args.format,
        "count": len(results),
        "results": results,
    }
    if args.json_out:
        json_path = Path(args.json_out)
        write_json(json_path, report)
        print(f"WROTE {json_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
