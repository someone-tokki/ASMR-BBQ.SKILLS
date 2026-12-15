#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import shutil
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from subtitle_io import checked_srt, compose_srt_text, format_srt_timestamp, Subtitle
from validate_qc_closure import normalize_decision, text
from workflow_io import digest, file_digest, read_json, write_text_atomic


@dataclass
class ApplyResult:
    issue_id: str
    file: str
    index: int
    decision: str
    status: str
    evidence_level: str = ""
    decision_reason: str = ""
    before: str = ""
    after: str = ""
    message: str = ""


def replacement_text(item: dict[str, Any]) -> str:
    return text(item.get("replacement")) or text(item.get("corrected_zh")) or text(item.get("suggest"))


def zh_path_for(item: dict[str, Any], zh_dir: Path) -> Path:
    file_name = item["file"].removesuffix(".ja.asr.srt") + ".zh.srt"
    return zh_dir / file_name


def subtitle_map(subtitles: list[Subtitle]) -> dict[int, Subtitle]:
    return {subtitle.index: subtitle for subtitle in subtitles}


def load_closure_allowances(path: Path) -> dict[str, dict[str, Any]]:
    report = read_json(path)
    if not isinstance(report, dict) or report.get("status") != "pass":
        raise ValueError("Closure report must have status=pass before QC decisions can be applied.")
    raw_items = report.get("items")
    if not isinstance(raw_items, list):
        raise ValueError("Closure report has no items array.")
    allowances: dict[str, dict[str, Any]] = {}
    for item in raw_items:
        if not isinstance(item, dict) or not item.get("review_sha256"):
            raise ValueError("Regenerate closure for this review")
        issue_id = text(item.get("issue_id"))
        if issue_id:
            allowances[issue_id] = item
    return allowances


def result_for(item: dict[str, Any], *, status: str, message: str = "", before: str = "", after: str = "") -> ApplyResult:
    return ApplyResult(
        issue_id=text(item.get("issue_id")),
        file=text(item.get("file")),
        index=item.get("index") if type(item.get("index")) is int else 0,
        decision=normalize_decision(item.get("decision")),
        status=status,
        evidence_level=text(item.get("evidence_level")),
        decision_reason=text(item.get("decision_reason")),
        before=before,
        after=after,
        message=message,
    )


def closure_allows(item: dict[str, Any], allowance: dict[str, Any] | None) -> str:
    if allowance is None:
        return "Accepted item is missing from the closure report."
    if not allowance.get("apply_allowed") or allowance.get("effective_decision") != "accept":
        return "Closure report did not authorize this accepted item."
    if text(allowance.get("file")) != text(item.get("file")):
        return "Closure report file does not match review item."
    if int(allowance.get("index", 0) or 0) != int(item.get("index", item.get("i", 0)) or 0):
        return "Closure report subtitle index does not match review item."
    if text(allowance.get("replacement")) != replacement_text(item):
        return "Closure report replacement does not match review item. Rerun closure validation."
    if text(allowance.get("evidence_level")) != text(item.get("evidence_level")):
        return "Closure report evidence level does not match review item. Rerun closure validation."
    return ""


def apply_items(
    items: list[dict[str, Any]],
    *,
    zh_dir: Path,
    closure_allowances: dict[str, dict[str, Any]],
    apply: bool,
    allow_stale: bool,
    backup_dir: Path | None,
) -> tuple[list[ApplyResult], int]:
    by_path = {}
    results = []
    pending = {}
    failure_count = 0
    ids = [text(item.get("issue_id")) for item in items]
    if len(ids) != len(set(ids)) or set(ids) != set(closure_allowances):
        return [result_for(item, status="error", message="Incomplete or duplicate decisions") for item in items], 1
    for item, issue_id in zip(items, ids):
        allowance = closure_allowances[issue_id]
        if allowance.get("review_sha256") != digest(item) or item.get("zh_path"):
            results.append(result_for(item, status="error", message="Review or replacement does not match closure validation."))
            failure_count += 1
            continue
        if allowance.get("effective_decision") in {"defer", "reject"}:
            results.append(result_for(item, status="skipped"))
            continue
        error = closure_allows(item, allowance)
        target = zh_path_for(item, zh_dir)
        if error or target.resolve().parent != zh_dir.resolve() or target.is_symlink():
            results.append(result_for(item, status="error", message=error or "Invalid target"))
            failure_count += 1
            continue
        by_path.setdefault(target, []).append(item)

    for path in sorted(by_path):
        file_items = by_path[path]
        if not path.exists():
            results.extend(result_for(item, status="error", message=f"ZH SRT not found: {path}") for item in file_items)
            failure_count += len(file_items)
            continue
        original_hash = file_digest(path)
        subtitles = checked_srt(path)
        by_index = subtitle_map(subtitles)
        planned: list[tuple[dict[str, Any], Subtitle, str]] = []
        file_errors = 0
        for item in file_items:
            try:
                index = int(item.get("index", item.get("i")))
            except Exception:
                results.append(result_for(item, status="error", message="Missing or invalid subtitle index."))
                file_errors += 1
                continue
            subtitle = by_index.get(index)
            if subtitle is None:
                results.append(result_for(item, status="error", message=f"Subtitle index {index} not found in {path}."))
                file_errors += 1
                continue
            new_text = replacement_text(item)
            if not new_text:
                results.append(result_for(item, status="error", message="Accepted item has no replacement.", before=subtitle.content))
                file_errors += 1
                continue
            expected_current = text(item.get("current_zh"))
            if (item.get("start") != format_srt_timestamp(subtitle.start)
                    or item.get("end") != format_srt_timestamp(subtitle.end)):
                results.append(result_for(item, status="stale", message="Subtitle timeline changed."))
                file_errors += 1
                continue
            if subtitle.content == new_text:
                results.append(result_for(item, status="already_correct", before=new_text, after=new_text))
                continue
            if expected_current != subtitle.content.strip() and not allow_stale:
                results.append(result_for(item, status="stale", message="Current subtitle differs from review item.", before=subtitle.content, after=new_text))
                file_errors += 1
                continue
            planned.append((item, subtitle, new_text))

        if file_errors:
            results.extend(result_for(item, status="not_applied", message="Another accepted item for this file failed validation; no changes were written.", before=subtitle.content, after=new_text) for item, subtitle, new_text in planned)
            failure_count += file_errors
            continue
        before_by_index = {subtitle.index: subtitle.content for subtitle in subtitles}
        for _, subtitle, new_text in planned:
            subtitle.content = new_text
        changed_indexes = {index for index, content in before_by_index.items() if by_index[index].content != content}
        allowed_indexes = {subtitle.index for _, subtitle, _ in planned}
        if not changed_indexes.issubset(allowed_indexes):
            results.extend(result_for(item, status="error", message="Change scope exceeded accepted QC targets.", before=before_by_index.get(subtitle.index, ""), after=subtitle.content) for item, subtitle, _ in planned)
            failure_count += len(planned)
            continue
        if apply and planned:
            pending[path] = (original_hash, compose_srt_text(subtitles))
        for item, subtitle, new_text in planned:
            results.append(result_for(item, status="applied" if apply else "would_apply", before=before_by_index[subtitle.index], after=new_text))

    if failure_count:
        for result in results:
            if result.status in {"applied", "would_apply"}:
                result.status = "not_applied"
    elif pending:
        directory = backup_dir or zh_dir / ".qc_backups"
        directory.mkdir(parents=True, exist_ok=True)
        for path, (checksum, _) in pending.items():
            if file_digest(path) != checksum:
                raise ValueError("Subtitle changed before apply")
            backup = directory / path.name
            if backup.exists():
                backup = directory / f"{path.name}.{checksum[:12]}.bak"
            if not backup.exists():
                shutil.copy2(path, backup)
        for path, (_, content) in pending.items():
            write_text_atomic(path, content)
    return results, failure_count


def print_summary(results: list[ApplyResult], *, apply: bool) -> None:
    counts: dict[str, int] = {}
    for result in results:
        counts[result.status] = counts.get(result.status, 0) + 1
    print(f"QC DECISION {'APPLY' if apply else 'DRY RUN'}", file=sys.stderr)
    for status in sorted(counts):
        print(f"{status}: {counts[status]}", file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(description="Apply closure-approved QC decisions to matching Chinese SRT files.")
    parser.add_argument("review_items", help="JSON items from review_qc_report.py, with evidence-backed decision fields.")
    parser.add_argument("--zh-dir", required=True, help="Directory containing matching *.zh.srt files.")
    parser.add_argument("--closure-report", required=True, help="Passing qc_closure_report.json from validate_qc_closure.py.")
    parser.add_argument("--apply", action="store_true", help="Write approved changes. Without this, only reports would_apply.")
    parser.add_argument("--allow-stale", action="store_true", help="Apply even if current_zh differs from the live subtitle text.")
    parser.add_argument("--backup-dir", help="Optional directory to copy original SRT files before writing.")
    parser.add_argument("--json-out", help="Write apply report JSON.")
    args = parser.parse_args()

    raw = read_json(Path(args.review_items))
    if not isinstance(raw, list) or not all(isinstance(row, dict) for row in raw):
        raise SystemExit("review_items must be a JSON array.")
    items = raw
    try:
        closure_allowances = load_closure_allowances(Path(args.closure_report))
    except ValueError as exc:
        raise SystemExit(str(exc))
    results, failure_count = apply_items(
        items,
        zh_dir=Path(args.zh_dir),
        closure_allowances=closure_allowances,
        apply=args.apply,
        allow_stale=args.allow_stale,
        backup_dir=Path(args.backup_dir) if args.backup_dir else None,
    )
    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps([asdict(result) for result in results], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print_summary(results, apply=args.apply)
    return 1 if failure_count else 0


if __name__ == "__main__":
    raise SystemExit(main())
