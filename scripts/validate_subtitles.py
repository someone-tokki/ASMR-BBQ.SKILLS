#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable

from subtitle_io import parse_srt_text, read_subtitles, Subtitle
from workflow_io import visible_files


@dataclass
class Issue:
    level: str
    code: str
    path: str
    message: str
    index: int | None = None


WORK_ARTIFACT_SUFFIXES = (
    ".ja.asr.srt",
    ".ja.asr.json",
    ".partial.json",
)
WORK_ARTIFACT_NAMES = {
    "qc_report.json",
    "validate_report.json",
    "risk_report.json",
    "readability_report.json",
    "review_notes.md",
    "asr_vs_script_report.md",
}


def rel(path: Path) -> str:
    return path.as_posix()


def parse_srt_file(path: Path) -> tuple[list[Subtitle], list[Issue]]:
    try:
        return parse_srt_text(path.read_text(encoding="utf-8")), []
    except Exception as exc:
        return [], [Issue("error", "parse_error", rel(path), f"Could not parse SRT: {exc}")]


def check_subtitles(path: Path, subtitles: list[Subtitle]) -> list[Issue]:
    issues: list[Issue] = []
    if not subtitles:
        return [Issue("error", "empty_subtitles", rel(path), "No subtitle cues")]
    previous_end = None
    previous_index = 0
    for subtitle in subtitles:
        if subtitle.index != previous_index + 1:
            issues.append(
                Issue(
                    "error",
                    "index_not_continuous",
                    rel(path),
                    f"Expected subtitle index {previous_index + 1}, found {subtitle.index}",
                    subtitle.index,
                )
            )
        previous_index = subtitle.index

        if subtitle.start >= subtitle.end:
            issues.append(
                Issue(
                    "error",
                    "invalid_time_range",
                    rel(path),
                    "Subtitle start must be before end",
                    subtitle.index,
                )
            )
        if previous_end is not None and subtitle.start < previous_end:
            issues.append(
                Issue(
                    "error",
                    "time_overlap",
                    rel(path),
                    "Subtitle starts before the previous subtitle ends",
                    subtitle.index,
                )
            )
        if not subtitle.content.strip():
            issues.append(Issue("error", "empty_subtitle", rel(path), "Subtitle content is empty", subtitle.index))
        previous_end = subtitle.end

    return issues


def iter_srt_files(paths: Iterable[Path]) -> list[Path]:
    files: list[Path] = []
    for path in paths:
        if path.is_dir():
            files.extend(visible_files(path, "*.srt"))
        elif path.suffix.lower() == ".srt":
            files.append(path)
    return sorted(dict.fromkeys(files))


def check_srt_paths(paths: Iterable[Path]) -> list[Issue]:
    issues: list[Issue] = []
    files = iter_srt_files(paths)
    if not files:
        return [Issue("error", "no_files", ".", "No SRT inputs")]
    for path in files:
        subtitles, parse_issues = parse_srt_file(path)
        issues.extend(parse_issues)
        if not parse_issues:
            issues.extend(check_subtitles(path, subtitles))
    return issues


def compare_subtitle_pair(ja_path: Path, zh_path: Path) -> list[Issue]:
    issues: list[Issue] = []
    if not zh_path.exists():
        return [Issue("error", "missing_translation", rel(zh_path), f"Missing translation for {ja_path.name}")]

    ja_subs, ja_issues = parse_srt_file(ja_path)
    zh_subs, zh_issues = parse_srt_file(zh_path)
    issues.extend(ja_issues)
    issues.extend(zh_issues)
    if ja_issues or zh_issues:
        return issues

    issues.extend(check_subtitles(ja_path, ja_subs))
    issues.extend(check_subtitles(zh_path, zh_subs))

    if len(ja_subs) != len(zh_subs):
        issues.append(
            Issue(
                "error",
                "count_mismatch",
                rel(zh_path),
                f"ASR has {len(ja_subs)} subtitles but translation has {len(zh_subs)}",
            )
        )

    for ja, zh in zip(ja_subs, zh_subs):
        if ja.index != zh.index:
            issues.append(
                Issue(
                    "error",
                    "pair_index_mismatch",
                    rel(zh_path),
                    f"Expected index {ja.index} from {ja_path.name}, found {zh.index}",
                    zh.index,
                )
            )
        if ja.start != zh.start or ja.end != zh.end:
            issues.append(
                Issue(
                    "error",
                    "pair_timeline_mismatch",
                    rel(zh_path),
                    f"Timeline differs from {ja_path.name} at index {ja.index}",
                    zh.index,
                )
            )
    return issues


def check_pairs(asr_dir: Path, zh_dir: Path) -> list[Issue]:
    issues: list[Issue] = []
    if not asr_dir.exists():
        return [Issue("error", "missing_asr_dir", rel(asr_dir), "ASR directory does not exist")]
    if not zh_dir.exists():
        return [Issue("error", "missing_zh_dir", rel(zh_dir), "Translation directory does not exist")]

    ja_files = visible_files(asr_dir, "*.ja.asr.srt")
    if not ja_files:
        issues.append(Issue("error", "no_asr_files", rel(asr_dir), "No *.ja.asr.srt files found"))
    expected = {p.name.removesuffix(".ja.asr.srt") + ".zh.srt" for p in ja_files}
    for path in visible_files(zh_dir, "*.zh.srt"):
        if path.name not in expected:
            issues.append(Issue("error", "extra_translation", rel(path), "No matching ASR"))
    for ja_path in ja_files:
        zh_path = zh_dir / ja_path.name.replace(".ja.asr.srt", ".zh.srt")
        issues.extend(compare_subtitle_pair(ja_path, zh_path))
    return issues


def check_final_dir(final_dir: Path, *, allow_work_artifacts: bool = False, expected=None, output_format=None) -> list[Issue]:
    issues: list[Issue] = []
    if not final_dir.exists():
        return [Issue("error", "missing_final_dir", rel(final_dir), "Final subtitle directory does not exist")]

    zh_vtts = visible_files(final_dir, "*.zh.vtt")
    zh_srts = visible_files(final_dir, "*.zh.srt")
    if not zh_vtts and not zh_srts:
        issues.append(Issue("error", "no_final_subtitles", rel(final_dir), "No *.zh.vtt or *.zh.srt files found"))

    actual = {p.name for p in zh_vtts + zh_srts}
    if expected is None and output_format:
        expected = {p.stem.removesuffix(".zh"): None for p in zh_vtts + zh_srts}
    if expected is not None:
        suffixes = ({"srt", "vtt"} if output_format == "both" else {output_format}) if output_format else {
            p.suffix[1:] for p in zh_vtts + zh_srts}
        required = {f"{stem}.zh.{ext}" for stem in expected for ext in suffixes}
        for name in sorted(actual ^ required):
            issues.append(Issue("error", "delivery_scope", name, "Missing or unexpected final track/format"))
    for path in zh_vtts + zh_srts:
        try:
            cues = read_subtitles(path)
            issues.extend(check_subtitles(path, cues))
            source = (expected or {}).get(path.stem.removesuffix(".zh"))
            if source and cues != read_subtitles(source):
                issues.append(Issue("error", "delivery_mismatch", rel(path), "Final text or timeline differs from reviewed SRT"))
        except (ValueError, IndexError, OSError) as exc:
            issues.append(Issue("error", "parse_error", rel(path), str(exc)))
    for path in sorted(final_dir.iterdir()):
        if path.is_dir():
            continue
        name = path.name
        if name in WORK_ARTIFACT_NAMES or any(name.endswith(suffix) for suffix in WORK_ARTIFACT_SUFFIXES):
            if allow_work_artifacts:
                continue
            issues.append(
                Issue(
                    "warning",
                    "work_artifact_in_final_dir",
                    rel(path),
                    "Final directory appears to contain an intermediate work artifact",
                )
            )
    return issues


def print_report(issues: list[Issue]) -> None:
    if not issues:
        print("VALIDATION OK")
        return

    errors = [issue for issue in issues if issue.level == "error"]
    warnings = [issue for issue in issues if issue.level == "warning"]
    print(f"VALIDATION FOUND {len(errors)} error(s), {len(warnings)} warning(s)")
    for issue in issues:
        index = f" #{issue.index}" if issue.index is not None else ""
        print(f"{issue.level.upper()} {issue.code} {issue.path}{index}: {issue.message}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate ASMR SRT subtitle structure and ASR/translation alignment.")
    parser.add_argument("paths", nargs="*", help="SRT files or directories to validate individually.")
    parser.add_argument("--asr-dir", help="Directory containing *.ja.asr.srt files.")
    parser.add_argument("--zh-dir", help="Directory containing matching *.zh.srt files.")
    parser.add_argument("--project-root")
    parser.add_argument("--format", choices=["srt", "vtt", "both"])
    parser.add_argument("--final-dir", help="Final delivery directory to check for subtitle presence and mixed work artifacts.")
    parser.add_argument("--allow-work-artifacts", action="store_true", help="Allow reports/configs in --final-dir. Use when final VTT files are intentionally exported to PROJECT_ROOT.")
    parser.add_argument("--json-out", help="Write a JSON report to this path.")
    parser.add_argument("--warnings-as-errors", action="store_true", help="Return exit code 1 when warnings are present.")
    args = parser.parse_args()

    issues: list[Issue] = []
    if args.paths:
        issues.extend(check_srt_paths(Path(path) for path in args.paths))
    if args.asr_dir or args.zh_dir:
        if not args.asr_dir or not args.zh_dir:
            issues.append(Issue("error", "missing_pair_argument", ".", "--asr-dir and --zh-dir must be provided together"))
        else:
            issues.extend(check_pairs(Path(args.asr_dir), Path(args.zh_dir)))
    if args.final_dir:
        expected = ({p.name.removesuffix(".zh.srt"): p for p in visible_files(Path(args.zh_dir), "*.zh.srt")}
                    if args.zh_dir else None)
        if args.project_root:
            from check_preflight import load_profile, validate
            from track_scope import approved_stems
            profile = load_profile(Path(args.project_root))
            errors = validate(profile, "all")
            if errors:
                raise SystemExit(", ".join(errors))
            args.format = profile["output_format"]
            if approved_stems(profile):
                from track_scope import project_paths
                paths = project_paths(Path(args.project_root))
                sources = dict(expected or {})
                for key in ("zh_srt_dir", "promo_zh_srt_dir"):
                    directory = paths.get(key)
                    if not directory and key == "zh_srt_dir":
                        directory = Path(args.project_root) / "srt_work"
                    if directory:
                        for p in visible_files(Path(directory), "*.zh.srt"):
                            stem = p.name.removesuffix(".zh.srt")
                            if stem in sources and sources[stem].resolve() != p.resolve():
                                issues.append(Issue("error", "ambiguous_track", str(p), "Duplicate working subtitle"))
                            sources[stem] = p
                expected = {stem: sources.get(stem) for stem in approved_stems(profile)}
                for stem, source in expected.items():
                    if not source:
                        issues.append(Issue("error", "missing_reviewed_source", stem, "Missing reviewed subtitle"))
        issues.extend(check_final_dir(Path(args.final_dir), allow_work_artifacts=args.allow_work_artifacts,
                                      expected=expected, output_format=args.format))
    if not args.paths and not (args.asr_dir or args.zh_dir) and not args.final_dir:
        issues.append(Issue("error", "no_input", ".", "Provide paths, --asr-dir/--zh-dir, or --final-dir"))

    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps([asdict(issue) for issue in issues], ensure_ascii=False, indent=2), encoding="utf-8")

    print_report(issues)
    has_errors = any(issue.level == "error" for issue in issues)
    has_warnings = any(issue.level == "warning" for issue in issues)
    return 1 if has_errors or (args.warnings_as_errors and has_warnings) else 0


if __name__ == "__main__":
    raise SystemExit(main())
