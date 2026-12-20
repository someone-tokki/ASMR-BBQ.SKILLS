"""Offline memory administration. Imports never grant their own approval."""
from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

from manage_shared_corpus_review import append_queue_json, build_packet_json, default_queue_paths, queue_report
from subtitle_memory import LAYERS, Memory, VERSION, rebuild, valid
from workflow_io import digest, read_json, write_json, write_text_atomic, writer_lock


def add_parser(commands):
    parser = commands.add_parser("memory", help="Inspect and manage local reference rules")
    actions = parser.add_subparsers(dest="operation", required=True)
    for action in ("status", "search", "review", "rebuild-index", "export", "import"):
        sub = actions.add_parser(action)
        sub.add_argument("work_dir", type=Path)
        if action == "search":
            sub.add_argument("--query", required=True)
            sub.add_argument("--track", default="")
        if action in {"import", "export"}:
            sub.add_argument("--file", required=True, type=Path)


def transfer_rows(memory):
    return [{"kind": r.kind, "key": r.key, "value": r.value}
            for r in memory.rules if r.layer == "user" and not r.track]


def stage_import(root, path, queue):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 4_000_000:
        raise ValueError("Choose a local JSON exchange file up to 4 MB")
    data = read_json(path)
    if (not isinstance(data, dict) or set(data) != {"version", "rules"} or data["version"] != VERSION
            or not isinstance(data["rules"], list) or len(data["rules"]) > 5000):
        raise ValueError("Invalid memory exchange format")
    targets = {"term": "terms", "style": "style", "risk": "risk-notes"}
    candidates = {}
    for row in data["rules"]:
        if (not isinstance(row, dict) or set(row) != {"kind", "key", "value"}
                or not valid(**row)):
            raise ValueError("Invalid rule. Import cancelled.")
        key, value = row["key"].strip(), row["value"].strip()
        entry = f"{key} → {value}" if key else value
        cid = "import-" + digest(row)[:20]
        candidates[cid] = {"id": cid, "target": targets[row["kind"]], "decision": "pending",
                           "evidence_level": "pending", "proposed_entry": entry, "source": "local-import"}
    if not candidates:
        return {"candidates": 0}
    directory = root / "learning/imported"
    if directory.resolve() != directory:
        raise ValueError("Do not stage imports through symlinks")
    base = directory / ("memory-" + digest(data)[:20])
    packet, md = base.with_suffix(".json"), base.with_suffix(".md")
    summary = {"work_id": base.name, "project_root": str(root)}
    with writer_lock(root / ".workflow.lock"):
        if packet.is_symlink() or md.is_symlink():
            raise ValueError("Unsafe import location")
        if not packet.exists():
            staged = build_packet_json(summary, choice="user-review", evidence_paths=[], packet_md=md)
            staged["candidates"] = list(candidates.values())
            write_json(packet, staged)
        if not md.exists():
            write_text_atomic(md, "# 待审记忆\n\n请逐条核实来源和适用范围。在同名 JSON 中记录决定和证据等级。\n\n" +
                              "".join(f"- {c['target']} · {c['proposed_entry']}\n" for c in candidates.values()))
        append_queue_json(queue, summary, md, packet, "user-review")
    return {"packet": str(packet), "candidates": len(candidates), "status": read_json(packet)["status"]}


def execute(root, args):
    operation = args.operation
    _, queue = default_queue_paths()
    if operation == "review":
        return queue_report(queue)
    if operation == "rebuild-index":
        return {"indexed_user_rules": rebuild()}
    if operation == "import":
        return stage_import(root, args.file.expanduser(), queue)
    memory = Memory(root)
    if operation == "search":
        return {"hits": [dict(asdict(r), id=r.id) for r in memory.select(args.query, args.track)]}
    if operation == "export":
        path = args.file.expanduser()
        rows = transfer_rows(memory)
        content = json.dumps({"version": VERSION, "rules": rows}, indent=2, ensure_ascii=False) + "\n"
        if len(content.encode()) > 4_000_000 or len(rows) > 5000:
            raise ValueError("Too many rules for a single exchange file")
        with path.open("x", encoding="utf-8", newline="") as out:
            path.chmod(0o600)
            out.write(content)
        return {"exported_user_rules": len(rows)}
    return {"rules": {layer: sum(r.layer == layer for r in memory.rules) for layer in LAYERS},
            "user_index_used": memory.index_used, "pending": queue_report(queue)["pending_count"],
            "priority": list(reversed(LAYERS)), "private_hints": "loopback_only"}
