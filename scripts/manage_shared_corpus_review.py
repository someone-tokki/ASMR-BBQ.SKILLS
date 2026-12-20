#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from resolve_learning_paths import build_report as build_learning_paths_report, default_user_learning_dir
from update_learning_library import read_config
from workflow_io import digest, now_utc, write_json, write_text_atomic, writer_lock


CHOICES = {"agent-assisted", "user-review", "skip"}
MARKDOWN_TARGETS = {
    "style": "references/style.md",
    "terms": "references/terms.md",
    "risk-notes": "references/risk-notes.md",
    "risk_notes": "references/risk-notes.md",
    "pending": "references/pending.md",
}


def load_learning_paths(project_root: Path, path: str, *, create: bool) -> dict[str, Any]:
    if path:
        target = Path(path).expanduser()
        if target.exists():
            return json.loads(target.read_text(encoding="utf-8"))
    return build_learning_paths_report(project_root, create=create)


def ensure_file(path: Path, title: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text(f"# {title}\n\n", encoding="utf-8")


def read_json_if_exists(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def project_summary(config: dict[str, Any]) -> dict[str, str]:
    paths = config.get("paths", {}) if isinstance(config.get("paths"), dict) else {}
    settings = config.get("settings", {}) if isinstance(config.get("settings"), dict) else {}
    models = config.get("models", {}) if isinstance(config.get("models"), dict) else {}
    return {
        "work_id": str(config.get("work_id") or "UNKNOWN"),
        "project_type": str(config.get("project_type") or "unknown"),
        "project_root": str(paths.get("project_root") or ""),
        "delivery": str(config.get("delivery", "")),
        "output_format": str(settings.get("output_format") or "unknown"),
        "asr_backend": str(models.get("asr_backend") or "unknown"),
        "translate_backend": str(models.get("translate_backend") or "unknown"),
        "qc_model": str(models.get("qc_model") or "unknown"),
    }


def build_packet(summary: dict[str, str], *, choice: str, evidence_paths: list[str]) -> str:
    lines = [
        f"# Shared Corpus Review - {summary['work_id']}",
        "",
        f"- created_at: {now_utc()}",
        f"- review_choice: {choice}",
        f"- work_id: {summary['work_id']}",
        f"- project_type: {summary['project_type']}",
        f"- project_root: `{summary['project_root']}`",
        f"- output_format: {summary['output_format']}",
        f"- tools: ASR `{summary['asr_backend']}` / translate `{summary['translate_backend']}` / QC `{summary['qc_model']}`",
        "",
        "## Evidence Paths",
        "",
    ]
    if evidence_paths:
        lines.extend(f"- `{item}`" for item in evidence_paths)
    else:
        lines.append("- TODO: add final subtitles, QC report, risk report, readability report, review notes, or user corrections.")
    lines.extend(
        [
            "",
            "## Candidate Items",
            "",
            "Use one block per candidate. Do not move any candidate to the shared user corpus until the user approves it.",
            "",
            "```markdown",
            "### Candidate: <short name>",
            "",
            "- target: style / terms / risk-notes / risk-patterns / pending",
            "- evidence_level: confirmed / project-only / pending / false-positive",
            "- source: RJxxxx / track / subtitle indexes / report path",
            "- ja_or_asr: ...",
            "- current_zh: ...",
            "- proposed_shared_rule: ...",
            "- boundaries: when this applies and when it must not apply",
            "- pollution_risk: low / medium / high",
            "- decision: pending / approve / reject",
            "- reviewer: user / agent-assisted",
            "```",
            "",
            "## Review Result",
            "",
            "- approved_items: TODO / none",
            "- rejected_items: TODO / none",
            "- pending_items: TODO / none",
            "- shared_files_updated: TODO / none",
            "",
        ]
    )
    return "\n".join(lines)


def build_packet_json(summary: dict[str, str], *, choice: str, evidence_paths: list[str], packet_md: Path) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "created_at": now_utc(),
        "status": "pending_review" if choice != "skip" else "skipped",
        "review_choice": choice,
        "work": summary,
        "packet_md": packet_md.as_posix(),
        "evidence_paths": evidence_paths,
        "candidates": [
            {
                "id": "TODO-001",
                "target": "style|terms|risk-notes|risk-patterns|pending",
                "title": "TODO short candidate title",
                "evidence_level": "confirmed|project-only|pending|false-positive",
                "source": "RJxxxx / track / subtitle indexes / report path",
                "ja_or_asr": "",
                "current_zh": "",
                "proposed_entry": "Markdown entry to append after approval, or empty until reviewed.",
                "proposed_json": None,
                "boundaries": "When this applies and when it must not apply.",
                "pollution_risk": "low|medium|high",
                "decision": "pending",
                "reviewer": "",
                "review_notes": "",
            }
        ],
        "applied": [],
    }


def append_queue_json(index_json_path: Path, summary: dict[str, str], packet_md: Path, packet_json: Path, choice: str) -> None:
    with writer_lock(index_json_path.with_suffix(".lock")):
        _enqueue(index_json_path, summary, packet_md, packet_json, choice)


def _enqueue(index_json_path, summary, packet_md, packet_json, choice):
    entries = read_json_if_exists(index_json_path, [])
    if not isinstance(entries, list):
        raise ValueError("Invalid queue index")
    for entry in entries:
        if isinstance(entry, dict) and entry.get("packet_json") and Path(entry["packet_json"]).resolve() == packet_json.resolve():
            save_queue(index_json_path, entries)
            return
    entries.append(
        {
            "work_id": summary["work_id"],
            "choice": choice,
            "status": "pending_review",
            "created_at": now_utc(),
            "project_root": summary["project_root"],
            "packet_md": packet_md.as_posix(),
            "packet_json": packet_json.as_posix(),
            "next_action": "Fill candidates, set candidate decision=approve/reject/pending, then run manage_shared_corpus_review.py --apply-approved --packet <packet_json>.",
        }
    )
    save_queue(index_json_path, entries)


def save_queue(path, entries):
    write_json(path, entries)
    md = path.with_suffix(".md")
    marker = "<!-- generated queue -->"
    previous = md.read_text(encoding="utf-8") if md.is_file() else "# Shared Corpus Review Queue"
    lines = [previous.split(marker)[0].rstrip(), "", marker]
    lines.extend(f"- {e['work_id']}: {e['choice']} · {e['status']} · `{e['packet_md']}`"
                 for e in entries if isinstance(e, dict) and all(k in e for k in ("work_id", "choice", "status", "packet_md")))
    write_text_atomic(path.with_suffix(".md"), "\n".join(lines) + "\n")


def default_queue_paths() -> tuple[Path, Path]:
    user_dir = default_user_learning_dir()
    return user_dir / "review_queue" / "index.md", user_dir / "review_queue" / "index.json"


def queue_report(index_json_path: Path) -> dict[str, Any]:
    entries = read_json_if_exists(index_json_path, [])
    if not isinstance(entries, list):
        raise ValueError("Invalid queue index")
    normalized = [entry for entry in entries if isinstance(entry, dict)]
    pending_entries = [
        entry
        for entry in normalized
        if str(entry.get("status") or "pending") in {"pending", "pending_review"}
    ]
    return {
        "created_at": now_utc(),
        "queue_json_path": index_json_path.as_posix(),
        "total_count": len(normalized),
        "pending_count": len(pending_entries),
        "entries": normalized,
        "pending_entries": pending_entries,
    }


def print_queue(index_json_path: Path) -> dict[str, Any]:
    report = queue_report(index_json_path)
    entries = report["entries"]
    if not entries:
        print("No shared corpus review queue entries.")
        return report
    for idx, entry in enumerate(entries, start=1):
        print(
            f"{idx}. {entry.get('work_id', 'UNKNOWN')} "
            f"status={entry.get('status', 'unknown')} "
            f"choice={entry.get('choice', 'unknown')} "
            f"packet={entry.get('packet_json') or entry.get('packet_md') or ''}"
        )
    print(f"Pending review entries: {report['pending_count']}")
    return report


def append_markdown_once(path: Path, title: str, entry: str, marker: str) -> bool:
    if not entry.strip():
        return False
    ensure_file(path, title)
    existing = path.read_text(encoding="utf-8")
    block = f"\n<!-- shared-corpus:{marker} -->\n{entry.rstrip()}\n"
    if f"<!-- shared-corpus:{marker} -->" in existing:
        return block in existing  # Retry after the reference was saved but the packet was not.
    write_text_atomic(path, existing.rstrip() + "\n" + block)
    return True


def append_risk_pattern_once(path: Path, candidate: dict[str, Any]) -> bool:
    item = candidate.get("proposed_json")
    if not isinstance(item, dict):
        return False
    from scan_subtitle_risks import DEFAULT_RULES_PATH, compile_patterns, load_patterns_from_file, risk_pattern_from_item
    rule = risk_pattern_from_item(item, 0)
    previous = load_patterns_from_file(path) if path.exists() else ()
    compile_patterns((*previous, rule))
    if rule in previous:
        return True
    if rule.name in {p.name for p in previous + load_patterns_from_file(DEFAULT_RULES_PATH)}:
        return False
    data = read_json_if_exists(path, [])
    if isinstance(data, list):
        data = {"version": 1, "patterns": data}
    data["patterns"].append(item)
    write_json(path, data)
    return True


def update_queue_status(index_json_path: Path, packet_json: Path, status: str) -> None:
    with writer_lock(index_json_path.with_suffix(".lock")):
        _update_queue_status(index_json_path, packet_json, status)


def _update_queue_status(index_json_path, packet_json, status):
    entries = read_json_if_exists(index_json_path, [])
    if not isinstance(entries, list):
        return
    changed = False
    for entry in entries:
        if isinstance(entry, dict) and entry.get("packet_json") and Path(entry["packet_json"]).resolve() == packet_json.resolve():
            entry["status"] = status
            entry["updated_at"] = now_utc()
            changed = True
    if changed:
        save_queue(index_json_path, entries)


def apply_approved(packet_json: Path, *, user_learning_dir: Path | None = None) -> dict[str, Any]:
    with writer_lock((user_learning_dir or default_user_learning_dir()) / ".learning.lock"):
        return _apply_approved(packet_json, user_learning_dir=user_learning_dir)


def _apply_approved(packet_json, *, user_learning_dir):
    packet = read_json_if_exists(packet_json, {})
    if not isinstance(packet, dict) or not isinstance(packet.get("candidates"), list):
        raise SystemExit(f"Invalid packet JSON: {packet_json}")
    user_dir = user_learning_dir or default_user_learning_dir()
    target_paths = {
        "style": user_dir / "references/style.md",
        "terms": user_dir / "references/terms.md",
        "risk-notes": user_dir / "references/risk-notes.md",
        "risk_notes": user_dir / "references/risk-notes.md",
        "pending": user_dir / "references/pending.md",
        "risk-patterns": user_dir / "data/subtitle_risk_patterns.local.json",
        "risk_patterns": user_dir / "data/subtitle_risk_patterns.local.json",
    }
    titles = {
        "style": "User ASMR Style Rules",
        "terms": "User ASMR Terms",
        "risk-notes": "User ASMR Risk Notes",
        "risk_notes": "User ASMR Risk Notes",
        "pending": "User ASMR Pending Notes",
    }
    applied = list(packet.get("applied", []))
    seen = {x["id"] for x in applied}
    work = packet.get("work", {}).get("work_id")
    if not work or work == "UNKNOWN":
        work = digest(str(packet_json.resolve()))[:16]
    if packet.get("work", {}).get("delivery"):
        work += ":" + packet["work"]["delivery"][:16]
    ids = [str(c.get("id", "")) for c in packet["candidates"] if isinstance(c, dict)]
    if len(ids) != len(packet["candidates"]) or len(set(ids)) != len(ids) or "" in ids:
        raise ValueError("Missing or duplicate candidate IDs")
    pending = False
    skipped: list[dict[str, str]] = []
    for candidate in packet.get("candidates", []):
        candidate_id = str(candidate["id"])
        if candidate_id in seen:
            continue
        if candidate.get("decision") != "approve":
            pending |= candidate.get("decision") not in {"reject", "skip"}
            continue
        target = str(candidate.get("target") or "").strip()
        if target != "pending" and candidate.get("evidence_level") != "confirmed":
            skipped.append({"id": candidate_id, "reason": "confirmed evidence required"})
            continue
        path = target_paths.get(target)
        if not path:
            skipped.append({"id": candidate_id, "reason": f"unknown target {target}"})
            continue
        if target in {"risk-patterns", "risk_patterns"}:
            try:
                changed = append_risk_pattern_once(path, candidate)
            except ValueError as exc:
                skipped.append({"id": candidate_id, "reason": str(exc)})
                continue
        else:
            changed = append_markdown_once(path, titles.get(target, target), str(candidate.get("proposed_entry") or ""), f"{work}:{candidate_id}")
        if changed:
            applied.append({"id": candidate_id, "target": target, "path": path.as_posix()})
        else:
            skipped.append({"id": candidate_id, "reason": "empty, duplicate, or unsupported payload"})
    packet["applied"] = applied
    packet["status"] = "pending_review" if pending or skipped else ("applied" if applied else "reviewed_no_changes")
    packet["updated_at"] = now_utc()
    write_json(packet_json, packet)
    queue_json = user_dir / "review_queue/index.json"
    update_queue_status(queue_json, packet_json, packet["status"])
    return {"packet_json": packet_json.as_posix(), "applied": applied, "skipped": skipped, "status": packet["status"]}


def main() -> int:
    parser = argparse.ArgumentParser(description="Create or queue shared corpus review packets without promoting items automatically.")
    parser.add_argument("project_root", nargs="?")
    parser.add_argument("--choice", choices=sorted(CHOICES), help="User choice after task finalization.")
    parser.add_argument("--list-queue", action="store_true", help="List pending shared corpus review queue entries.")
    parser.add_argument("--apply-approved", action="store_true", help="Apply approved candidates from a review packet JSON to the shared corpus.")
    parser.add_argument("--packet", default="", help="Review packet JSON path for --apply-approved.")
    parser.add_argument("--user-learning-dir", default="", help="Override shared user learning directory for applying approved items.")
    parser.add_argument("--learning-paths", default="")
    parser.add_argument("--evidence", action="append", default=[], help="Evidence path to include in the review packet. Can be repeated.")
    parser.add_argument("--json-out", default="")
    args = parser.parse_args()

    if args.list_queue:
        queue_json = Path(args.user_learning_dir).expanduser() / "review_queue/index.json" if args.user_learning_dir else default_queue_paths()[1]
        report = print_queue(queue_json)
        if args.json_out:
            out = Path(args.json_out).expanduser()
            out.parent.mkdir(parents=True, exist_ok=True)
            write_json(out, report)
        return 0

    if args.apply_approved:
        if not args.packet:
            raise SystemExit("--packet is required with --apply-approved")
        user_dir = Path(args.user_learning_dir).expanduser() if args.user_learning_dir else None
        report = apply_approved(Path(args.packet).expanduser(), user_learning_dir=user_dir)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    if not args.project_root or not args.choice:
        raise SystemExit("project_root and --choice are required unless using --list-queue or --apply-approved")

    project_root = Path(args.project_root).expanduser()
    if args.user_learning_dir:
        learning_paths = build_learning_paths_report(project_root, user_learning_dir=Path(args.user_learning_dir).expanduser(),
                                                     create=args.choice != "skip")
    else:
        learning_paths = load_learning_paths(project_root, args.learning_paths, create=args.choice != "skip")
    work_paths = learning_paths.get("work_paths", {}) if isinstance(learning_paths.get("work_paths"), dict) else {}
    user_paths = learning_paths.get("user_paths", {}) if isinstance(learning_paths.get("user_paths"), dict) else {}

    packet_path = Path(work_paths.get("shared_corpus_review") or project_root / "learning" / "shared_corpus_review.md")
    packet_json_path = Path(work_paths.get("shared_corpus_review_json") or project_root / "learning" / "shared_corpus_review.json")
    queue_path = Path(user_paths.get("review_queue") or Path.home() / "ASMR-Subtitle-Translator" / "learning" / "review_queue" / "index.md")
    queue_json_path = Path(user_paths.get("review_queue_json") or Path.home() / "ASMR-Subtitle-Translator" / "learning" / "review_queue" / "index.json")

    config = read_config(project_root)
    summary = project_summary(config)
    if config.get("delivery"):
        label = "shared_corpus_review_" + config["delivery"][:16]
        packet_path = packet_path.with_name(label + ".md")
        packet_json_path = packet_json_path.with_name(label + ".json")
    if not summary["project_root"]:
        summary["project_root"] = project_root.as_posix()

    if args.choice != "skip":
        packet_path.parent.mkdir(parents=True, exist_ok=True)
        if not packet_path.exists():
            packet_path.write_text(build_packet(summary, choice=args.choice, evidence_paths=args.evidence), encoding="utf-8")
        if not packet_json_path.exists():
            write_json(packet_json_path, build_packet_json(summary, choice=args.choice, evidence_paths=args.evidence, packet_md=packet_path))
        append_queue_json(queue_json_path, summary, packet_path, packet_json_path, args.choice)

    report = {
        "created_at": now_utc(),
        "choice": args.choice,
        "work_id": summary["work_id"],
        "packet_path": packet_path.as_posix() if args.choice != "skip" else "",
        "packet_json_path": packet_json_path.as_posix() if args.choice != "skip" else "",
        "queue_path": queue_path.as_posix() if args.choice != "skip" else "",
        "queue_json_path": queue_json_path.as_posix() if args.choice != "skip" else "",
        "promoted_to_shared_corpus": False,
        "next_action": "Review candidates and explicitly approve items before promotion." if args.choice != "skip" else "Keep learning project-local only.",
    }
    if args.json_out:
        out = Path(args.json_out).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        write_json(out, report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
