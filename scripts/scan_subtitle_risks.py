#!/usr/bin/env python3
from __future__ import annotations

import argparse
import fnmatch
import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable

from resolve_learning_paths import default_user_learning_dir
from subtitle_io import read_subtitles


@dataclass(frozen=True)
class RiskPattern:
    name: str
    pattern: str
    problem: str
    suggestion: str


@dataclass
class Finding:
    path: str
    pattern: str
    matched: str
    problem: str
    suggestion: str
    subtitle_index: int | None = None
    line: int | None = None


DEFAULT_RULES_PATH = Path(__file__).resolve().parents[1] / "data" / "subtitle_risk_patterns.json"


SUPPORTED_SUFFIXES = {".srt", ".vtt", ".txt", ".md"}


def rel(path: Path) -> str:
    return path.as_posix()


def risk_pattern_from_item(item: object, index: int) -> RiskPattern:
    if not isinstance(item, dict):
        raise ValueError(f"patterns[{index}] must be an object")
    missing = [key for key in ("name", "pattern", "problem", "suggestion") if not isinstance(item.get(key), str) or not item[key].strip()]
    if missing:
        raise ValueError(f"patterns[{index}] missing required field(s): {', '.join(missing)}")
    return RiskPattern(
        name=str(item["name"]).strip(),
        pattern=str(item["pattern"]).strip(),
        problem=str(item["problem"]).strip(),
        suggestion=str(item["suggestion"]).strip(),
    )


def load_patterns_from_file(path: Path) -> tuple[RiskPattern, ...]:
    data: Any = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        data = {"version": 1, "patterns": data}
    if not isinstance(data, dict):
        raise ValueError("Risk rules file must be a JSON object")
    if data.get("version") != 1:
        raise ValueError("Risk rules file must have version=1")
    raw_patterns = data.get("patterns")
    if not isinstance(raw_patterns, list):
        raise ValueError("Risk rules file must contain a patterns array")
    patterns = tuple(risk_pattern_from_item(item, index) for index, item in enumerate(raw_patterns))
    names = [pattern.name for pattern in patterns]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise ValueError(f"Duplicate risk pattern name(s): {', '.join(duplicates)}")
    return patterns


def load_risk_patterns(path: Path, *, explicit: bool) -> tuple[RiskPattern, ...]:
    patterns = load_patterns_from_file(path)
    local = default_user_learning_dir() / "data" / "subtitle_risk_patterns.local.json"
    if not explicit and local.exists():
        patterns += load_patterns_from_file(local)
    if len({rule.name for rule in patterns}) != len(patterns):
        raise ValueError("Risk rule names must be unique across built-in and local files")
    return patterns


def compile_patterns(patterns: Iterable[RiskPattern]) -> list[tuple[RiskPattern, re.Pattern[str]]]:
    compiled: list[tuple[RiskPattern, re.Pattern[str]]] = []
    for risk in patterns:
        try:
            compiled.append((risk, re.compile(risk.pattern, re.IGNORECASE)))
        except re.error as exc:
            raise ValueError(f"Invalid regex for risk pattern {risk.name}: {exc}") from exc
    return compiled


def include_path(path: Path, include: list[str], exclude: list[str]) -> bool:
    if path.name.startswith("._"):
        return False
    text = path.as_posix()
    if path.suffix.lower() not in SUPPORTED_SUFFIXES:
        return False
    if include and not any(fnmatch.fnmatch(text, pattern) or fnmatch.fnmatch(path.name, pattern) for pattern in include):
        return False
    if exclude and any(fnmatch.fnmatch(text, pattern) or fnmatch.fnmatch(path.name, pattern) for pattern in exclude):
        return False
    return True


def iter_files(paths: Iterable[Path], include: list[str], exclude: list[str]) -> list[Path]:
    files: list[Path] = []
    for path in paths:
        if path.is_dir():
            for child in sorted(path.rglob("*")):
                if child.is_file() and include_path(child, include, exclude):
                    files.append(child)
        elif path.is_file() and include_path(path, include, exclude):
            files.append(path)
    return sorted(dict.fromkeys(files))


def scan_text(path: Path, text: str, patterns: list[tuple[RiskPattern, re.Pattern[str]]], *, line: int | None = None, subtitle_index: int | None = None) -> list[Finding]:
    findings: list[Finding] = []
    for risk, regex in patterns:
        for match in regex.finditer(text):
            findings.append(
                Finding(
                    path=rel(path),
                    pattern=risk.name,
                    matched=match.group(0),
                    problem=risk.problem,
                    suggestion=risk.suggestion,
                    subtitle_index=subtitle_index,
                    line=line,
                )
            )
    return findings


def scan_srt(path: Path, patterns: list[tuple[RiskPattern, re.Pattern[str]]]) -> list[Finding]:
    try:
        subtitles = read_subtitles(path)
    except Exception:
        return scan_lines(path, patterns)
    findings: list[Finding] = []
    for subtitle in subtitles:
        findings.extend(scan_text(path, subtitle.content, patterns, subtitle_index=subtitle.index))
    return findings


def scan_lines(path: Path, patterns: list[tuple[RiskPattern, re.Pattern[str]]]) -> list[Finding]:
    findings: list[Finding] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
        findings.extend(scan_text(path, line, patterns, line=line_number))
    return findings


def scan_file(path: Path, patterns: list[tuple[RiskPattern, re.Pattern[str]]]) -> list[Finding]:
    suffix = path.suffix.lower()
    if suffix == ".srt":
        return scan_srt(path, patterns)
    if suffix == ".vtt":
        return scan_srt(path, patterns)
    return scan_lines(path, patterns)


def print_report(findings: list[Finding]) -> None:
    if not findings:
        print("RISK SCAN OK")
        return
    print(f"RISK SCAN FOUND {len(findings)} candidate issue(s)")
    for finding in findings:
        location = f"#{finding.subtitle_index}" if finding.subtitle_index is not None else f"line {finding.line}"
        print(
            f"{finding.path} {location}: {finding.pattern} matched {finding.matched!r} - "
            f"{finding.problem} Suggestion: {finding.suggestion}"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="Scan ASMR subtitles and docs for high-risk ASR/translation terms.")
    parser.add_argument("paths", nargs="+", help="Files or directories to scan.")
    parser.add_argument("--rules", default=str(DEFAULT_RULES_PATH), help="Structured JSON risk rule file.")
    parser.add_argument("--include", action="append", default=[], help="Glob to include; may be repeated.")
    parser.add_argument("--exclude", action="append", default=[], help="Glob to exclude; may be repeated.")
    parser.add_argument("--json-out", help="Write a JSON report to this path.")
    parser.add_argument("--fail-on-findings", action="store_true", help="Return exit code 1 when findings are present.")
    args = parser.parse_args()

    rules_path = Path(args.rules)
    explicit_rules = args.rules != str(DEFAULT_RULES_PATH)
    try:
        patterns = compile_patterns(load_risk_patterns(rules_path, explicit=explicit_rules))
    except Exception as exc:
        print(f"ERROR loading risk rules: {exc}", file=sys.stderr)
        return 2

    files = iter_files((Path(path) for path in args.paths), args.include, args.exclude)
    findings: list[Finding] = []
    for path in files:
        findings.extend(scan_file(path, patterns))

    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps([asdict(finding) for finding in findings], ensure_ascii=False, indent=2), encoding="utf-8")

    print_report(findings)
    return 1 if findings and args.fail_on_findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
