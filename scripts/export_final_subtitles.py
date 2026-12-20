#!/usr/bin/env python3
from __future__ import annotations

import argparse
from pathlib import Path

from subtitle_io import checked_srt, compose_srt_text, compose_vtt, read_subtitles
from validate_subtitles import check_subtitles
from workflow_io import digest, file_digest, read_json, visible_files, write_json, write_text_atomic, writer_lock, text_digest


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
    with writer_lock(provenance.with_suffix(".lock")):
        return _export(inputs, input_root, output_dir, output_format, overwrite, root, provenance)


def preview_delivery(inputs, input_root, output_dir, output_format):
    """Preflight a full delivery without creating locks, directories or files."""
    root = output_dir.resolve()
    provenance = root.parent / f".{root.name}.subtitle_exports.json"
    targets = {p.name for source in inputs for p in output_paths(source, input_root, output_dir, output_format)}
    existing = {p.name for ext in ("srt", "vtt") for p in visible_files(output_dir, f"*.zh.{ext}")}
    extras = sorted(existing - targets)
    if extras:
        raise ValueError(f"Archive previously delivered files outside the new scope first: {extras}")
    return _export(inputs, input_root, output_dir, output_format, True, root, provenance, preview=True)


def _export(inputs, input_root, output_dir, output_format, overwrite, root, provenance, *, preview=False):
    ledger = read_json(provenance) if provenance.exists() else {}
    journal = provenance.with_suffix(".pending.json")
    pending = read_json(journal) if journal.exists() else None
    jobs, plan = {}, {}
    for source in inputs:
        source_hash = file_digest(source)
        cues = checked_srt(source)
        if any(issue.level == "error" for issue in check_subtitles(source, cues)):
            raise ValueError(f"Invalid reviewed subtitles: {source}")
        for target in output_paths(source, input_root, output_dir, output_format):
            if target.is_symlink() or not target.resolve().is_relative_to(root) or source.resolve() == target.resolve():
                raise ValueError(f"Unsafe export target: {target}")
            key = target.resolve().relative_to(root).as_posix().casefold()
            if key in jobs:
                raise ValueError(f"Duplicate output: {target}")
            content = (compose_vtt if target.suffix == ".vtt" else compose_srt_text)(cues)
            source_id = digest(str(source.resolve()))
            current = file_digest(target) if target.exists() else None
            previous = ledger.get(key, {})
            original = current if pending is None else pending.get(key, {}).get("before")
            if original and (previous.get("source_id") != source_id or
                             (previous.get("sha256") != original and not (pending and previous.get("sha256") == text_digest(content)))):
                raise ValueError(f"Unverified or conflicting delivery name: {target}")
            if current and not overwrite and cues != read_subtitles(target):
                raise ValueError(f"Existing export differs, specify --overwrite: {target}")
            after = current if original and not overwrite else text_digest(content)
            plan[key] = dict(source_id=source_id, input=source_hash, before=original, after=after)
            if current not in {original, after}:
                raise ValueError(f"Final subtitle edited outside this export: {target}")
            jobs[key] = source, target, cues, content

    if pending is not None and pending != plan:
        raise ValueError("Unfinished delivery has different inputs. Verify and archive it before changing scope.")
    if preview:
        actions = {}
        for key, (_, target, _, _) in jobs.items():
            current = file_digest(target) if target.is_file() else None
            actions[target.name] = ("keep" if current == plan[key]["after"] else "update" if current else "create")
        return {"recovering": pending is not None, "targets": actions}
    write_json(journal, plan)
    results = []
    for key, (source, target, cues, content) in jobs.items():
        record = plan[key]
        current = file_digest(target) if target.exists() else None
        if (target.is_symlink() or not target.resolve().is_relative_to(root)
                or current not in {record["before"], record["after"]} or file_digest(source) != record["input"]):
            raise ValueError(f"Files changed during export: {target}")
        status = "skipped_exists"
        if current != record["after"]:
            write_text_atomic(target, content)
            status = "wrote"
        if file_digest(target) != record["after"] or read_subtitles(target) != cues:
            raise ValueError(f"Export verification failed: {target}")
        ledger[key] = {"source_id": record["source_id"], "sha256": record["after"]}
        results.append({"input": str(source), "output": str(target), "status": status})
    write_json(provenance, ledger)
    journal.unlink()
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
