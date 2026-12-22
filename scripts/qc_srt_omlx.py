#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from tqdm import tqdm
from flash import Flash, level_for, packed_qc, packs, split_request

from subtitle_prompts import QC_PROMPT as SYSTEM_PROMPT, QC_VERSION as PROMPT_VERSION
from preflight_gate import add_preflight_args, enforce_preflight
from resolve_chunk_profile import apply_limits
from subtitle_memory import memory_for, hint_prompt
from qc_evidence import listening_report
from workflow_policy import qc_dependencies, qc_risk_indexes, rules_for_scan
from subtitle_chunking import (
    build_chunks_from_indexes,
    build_semantic_chunks,
    Chunk,
    chunk_summary,
    item_chars,
    item_risk_score,
)
from subtitle_io import checked_srt, format_srt_timestamp
from track_scope import check_subtitles
from chat_provider import extract_json_array, post_json, retry_response
from workflow_io import digest, file_digest, now_utc, read_json, visible_files, write_json


DEEP_FLAGS = {
    "asr_uncertain",
    "risk_match",
    "adult_term",
    "speaker_ambiguous",
    "pronoun_ambiguous",
    "long_line",
    "possible_noise",
    "needs_context",
}


def load_pairs(ja_path: Path, zh_path: Path) -> list[dict]:
    ja_subs = checked_srt(ja_path)
    zh_subs = checked_srt(zh_path)
    if len(ja_subs) != len(zh_subs):
        raise ValueError(f"count mismatch: {ja_path.name} {len(ja_subs)} != {zh_path.name} {len(zh_subs)}")
    pairs: list[dict] = []
    for ja, zh in zip(ja_subs, zh_subs):
        if ja.index != zh.index or ja.start != zh.start or ja.end != zh.end:
            raise ValueError(f"timeline mismatch at {ja.index}: {ja_path.name}")
        pairs.append(
            {
                "i": ja.index,
                "start": format_srt_timestamp(ja.start),
                "end": format_srt_timestamp(ja.end),
                "ja": ja.content,
                "zh": zh.content,
            }
        )
    return pairs


def qc_chunk(
    items: list[dict],
    context_before: list[dict],
    context_after: list[dict],
    *,
    url: str,
    api_key: str,
    model: str,
    timeout: int,
    context: str,
    qc_pass: str,
    reasoning_token_budget: int,
    hints=(),
    flash=None,
    level=0,
) -> list[dict]:
    context_line = f"本作上下文：{context}\n" if context else ""
    pass_line = (
        "本轮是全量轻 QC：只标出明显错译、编号/结构异常、术语错误、严重 ASR 荒唐句。\n"
        if qc_pass == "light"
        else "本轮是风险深 QC：重点检查高风险、上下文依赖、成人术语、ASR 可疑和长句。\n"
        if qc_pass == "deep"
        else ""
    )
    user_payload = json.dumps(
        {
            "context_before": context_before,
            "target_items": items,
            "context_after": context_after,
        },
        ensure_ascii=False,
        **({"separators": (",", ":")} if flash else {"indent": 2}),
    )
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT + hint_prompt(hints)},
            {
                "role": "user",
                "content": (
                    context_line +
                    pass_line +
                    "检查下面同编号日文 ASR 与中文字幕。"
                    "context_before 和 context_after 只用于理解语义、角色、指代和动作连续性。"
                    "只检查并输出 target_items 的编号，不要输出上下文编号。"
                    "只输出明显需要修改的问题；建议只是候选，不代表会直接自动改字幕。"
                    "返回 JSON 数组，每项格式为 "
                    "{\"i\":编号,\"problem\":\"简短说明\",\"suggest\":\"建议中文字幕\"}。\n"
                    f"{user_payload}"
                ),
            },
        ],
        "temperature": 0.1,
        "max_tokens": max(1200, reasoning_token_budget, sum(len(x["ja"]) + len(x["zh"]) for x in items) * 2 + 800),
        "chat_template_kwargs": {"enable_thinking": False},
    }
    if flash:
        payload["max_tokens"] = max(384, 160 + len(items)*100 + sum(len(x["zh"]) for x in items))
        data = flash.request(post_json, url, api_key, payload, timeout, qc_pass, level=level)
    else:
        data = post_json(url, api_key, payload, timeout)
    content = data["choices"][0]["message"].get("content", "")
    result = extract_json_array(content)
    return checked_issues(result, [row["i"] for row in items], qc_pass)


def checked_issues(rows, indexes, qc_pass):
    if not isinstance(rows, list):
        raise ValueError("Expected a QC issue array")
    result = []
    for row in rows:
        if (not isinstance(row, dict) or type(row.get("i")) is not int or row["i"] not in indexes
                or any(not isinstance(row.get(k), str) or not row[k].strip() for k in ("problem", "suggest"))):
            raise ValueError("Malformed or out-of-scope QC issue")
        issue = {"i": row["i"], "problem": row["problem"].strip(),
                 "suggest": row["suggest"].strip(), "qc_pass": qc_pass}
        if "asr_uncertain" in row:
            if type(row["asr_uncertain"]) is not bool:
                raise ValueError("asr_uncertain must be a boolean")
            issue["asr_uncertain"] = row["asr_uncertain"]
        result.append(issue)
    return result


def read_context(context: str, context_file: str) -> str:
    parts: list[str] = []
    if context:
        parts.append(context.strip())
    if context_file:
        path = Path(context_file)
        parts.append(path.read_text(encoding="utf-8").strip())
    return "\n\n".join(part for part in parts if part).strip()


def pair_risk_score(pair: dict[str, Any]) -> int:
    return item_risk_score(pair)


def pair_chars(pair: dict[str, Any]) -> int:
    return item_chars(pair)


def build_chunks(
    pairs: list[dict[str, Any]],
    *,
    mode: str,
    chunk_size: int,
    min_chunk_size: int,
    max_chunk_size: int,
    target_chars: int,
    hard_chars: int,
    halo: int,
) -> list[Chunk]:
    return build_semantic_chunks(
        pairs,
        mode=mode,
        chunk_size=chunk_size,
        min_chunk_size=min_chunk_size,
        max_chunk_size=max_chunk_size,
        target_chars=target_chars,
        hard_chars=hard_chars,
        halo=halo,
        risk_score_fn=pair_risk_score,
    )


def chunk_range(chunk: Chunk) -> tuple[int, int]:
    return chunk.target_indexes[0], chunk.target_indexes[-1]


def chunk_signature(
    *,
    chunk: Chunk,
    context: str,
    model: str,
    base_url: str,
    pass_name: str,
    settings: dict[str, Any],
    flags: dict[int, list[str]],
) -> str:
    return digest(
        {
            "prompt_version": PROMPT_VERSION,
            "pass": pass_name,
            "target_indexes": chunk.target_indexes,
            "items": chunk.items,
            "context_before": chunk.context_before,
            "context_after": chunk.context_after,
            "flags": {str(index): flags.get(index, []) for index in chunk.target_indexes},
            "context": context,
            "model": model,
            "base_url": base_url.rstrip("/"),
            "settings": settings,
        }
    )


def chunk_cache_path(chunk_dir: Path, *, pass_name: str, file_no: int, chunk_no: int, start_i: int, end_i: int) -> Path:
    return chunk_dir / f"{pass_name}_file_{file_no:03d}_chunk_{chunk_no:04d}_{start_i}-{end_i}.json"


def load_cached_chunk(path, signature, indexes, qc_pass):
    try:
        cached = read_json(path)
        if (cached["status"] == "ok" and cached["signature"] == signature
                and cached["sha256"] == digest(cached["issues"])):
            return checked_issues(cached["issues"], indexes, qc_pass)
    except (ValueError, KeyError, OSError, TypeError):
        pass
    return None


def default_chunk_dir(out: Path) -> Path:
    return out.parent / f"{out.stem}_chunks"


def load_translation_flags(flags_dir: Path, zh_path: Path) -> dict[int, list[str]]:
    candidates = [
        flags_dir / f"{zh_path.name}.flags.json",
        zh_path.with_suffix(zh_path.suffix + ".flags.json"),
    ]
    for path in candidates:
        if not path.exists():
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {int(key): [str(flag) for flag in value] for key, value in data.items() if isinstance(value, list)}
    return {}


def select_deep_index_groups(
    pairs: list[dict[str, Any]],
    *,
    flags: dict[int, list[str]],
    neighbor_window: int,
    max_group_size: int,
) -> list[list[int]]:
    selected_positions: set[int] = set()
    for pos, pair in enumerate(pairs):
        index = int(pair["i"])
        pair_flags = set(flags.get(index, []))
        zh = str(pair.get("zh", ""))
        suspicious = bool(pair_flags & DEEP_FLAGS)
        suspicious = suspicious or pair_risk_score(pair) >= 1
        suspicious = suspicious or pair_chars(pair) >= 180
        suspicious = suspicious or any("\u3040" <= ch <= "\u30ff" for ch in zh)
        suspicious = suspicious or any(marker in zh for marker in ["???", "？？？", "�", "□"])
        if not suspicious:
            continue
        for offset in range(-neighbor_window, neighbor_window + 1):
            selected = pos + offset
            if 0 <= selected < len(pairs):
                selected_positions.add(selected)
    groups: list[list[int]] = []
    current: list[int] = []
    previous_pos: int | None = None
    for pos in sorted(selected_positions):
        if previous_pos is None or pos == previous_pos + 1:
            current.append(int(pairs[pos]["i"]))
        else:
            if current:
                groups.extend(current[start : start + max_group_size] for start in range(0, len(current), max_group_size))
            current = [int(pairs[pos]["i"])]
        previous_pos = pos
    if current:
        groups.extend(current[start : start + max_group_size] for start in range(0, len(current), max_group_size))
    return groups


def build_qc_plan(
    pairs: list[dict[str, Any]],
    *,
    qc_tier: str,
    flags: dict[int, list[str]],
    previous_manifest: dict[str, Any],
    file_name: str,
    args: argparse.Namespace,
) -> list[tuple[str, list[Chunk]]]:
    def chunks_for(pass_name: str, source_pairs: list[dict[str, Any]], *, small: bool = False) -> list[Chunk]:
        # A partial, stale or hand-edited plan must never define full-pass coverage.
        if not small and args.reuse_chunk_boundaries:
            previous = previous_manifest.get("files", {}).get(file_name, {})
            if previous.get("pairs_sha256") == digest(source_pairs):
                groups = [c["target_indexes"] for c in previous["chunks"] if c["pass"] == pass_name]
                if ([i for group in groups for i in group] == [row["i"] for row in source_pairs]
                        and all(0 < len(group) <= args.max_chunk_size for group in groups)):
                    chunks = build_chunks_from_indexes(source_pairs, groups, halo=args.context_halo)
                    if all(sum(item_chars(item) for item in c.items) <= args.hard_chars for c in chunks):
                        return chunks
        return build_chunks(
            source_pairs, mode=args.chunk_mode, chunk_size=min(args.chunk_size, 8) if small else args.chunk_size,
            min_chunk_size=min(args.min_chunk_size, 2) if small else args.min_chunk_size,
            max_chunk_size=min(args.max_chunk_size, 10) if small else args.max_chunk_size,
            target_chars=min(args.target_chars, getattr(args, "deep_target_chars", 420)) if small else args.target_chars,
            hard_chars=min(args.hard_chars, getattr(args, "deep_hard_chars", 650)) if small else args.hard_chars,
            halo=0 if small else args.context_halo,
        )

    if args.deep_neighbor_window < 0 or args.max_chunk_size < 1:
        raise ValueError("Invalid QC window")
    deep_chunks = []
    if qc_tier in {"deep", "two-pass"}:
        groups = select_deep_index_groups(pairs, flags=flags, neighbor_window=args.deep_neighbor_window,
                                          max_group_size=min(args.max_chunk_size, 10))
        indexed = {row["i"]: row for row in pairs}
        targets = [part.target_indexes for group in groups
                   for part in chunks_for("deep", [indexed[i] for i in group], small=True)]
        deep_chunks = build_chunks_from_indexes(pairs, targets, halo=args.context_halo, reason="risk_window")
    if qc_tier == "light":
        return [("light", chunks_for("light", pairs))]
    if qc_tier == "deep":
        return [("deep", deep_chunks)] if deep_chunks else []
    if qc_tier == "two-pass":
        plan = [("light", chunks_for("light", pairs))]
        if deep_chunks:
            plan.append(("deep", deep_chunks))
        return plan
    return [("standard", chunks_for("standard", pairs))]


def run_flash_jobs(jobs, flash, args, context, report):
    url = args.base_url + "/chat/completions"
    for pack in tqdm(packs(jobs, min(4800, args.hard_chars * 3)), unit="request"):
        pending = []
        for job in pack:
            name, chunk, record, cache, hints = job
            existing = (load_cached_chunk(cache, record["signature"], chunk.target_indexes, record["pass"])
                        if args.resume and not args.force else None)
            if existing is None:
                pending.append(job)
            else:
                record.update(status="cached", issue_count=len(existing))
                report[name].extend(existing)
        results = (packed_qc(flash, pending, post_json, checked_issues, url, args.api_key, args.model,
                             args.timeout, context) if len(pending) > 1 else {})
        # Persist valid windows before any individual repair, including on interrupted runs.
        def save(job, issues):
            name, chunk, record, cache, _ = job
            issues = checked_issues(issues, chunk.target_indexes, record["pass"])
            write_json(cache, {"status": "ok", "signature": record["signature"], "issues": issues,
                               "sha256": digest(issues)})
            record.update(status="ok", issue_count=len(issues))
            report[name].extend(issues)

        for n, issues in results.items():
            save(pending[n-1], issues)
        for n, job in enumerate(pending, 1):
            if n in results:
                continue
            name, chunk, record, cache, hints = job

            def check(items, before, after):
                return qc_chunk(items, before, after, url=url, api_key=args.api_key, model=args.model,
                                timeout=args.timeout, context=context, qc_pass=record["pass"], hints=hints,
                                reasoning_token_budget=0, flash=flash, level=record["level"])

            parts = split_request(check, chunk.items, chunk.context_before, chunk.context_after)
            save(job, [issue for part in parts for issue in part])
    for issues in report.values():
        issues.sort(key=lambda row: (row["qc_pass"] == "deep", row["i"]))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--asr-dir", required=True)
    parser.add_argument("--zh-dir", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--api-key")
    parser.add_argument("--model")
    parser.add_argument("--base-url")
    parser.add_argument("--chunk-size", type=int, default=18, help="Fixed chunk size, or target chunk size when --chunk-mode dynamic.")
    parser.add_argument("--chunk-mode", choices=["dynamic", "fixed"], default="dynamic")
    parser.add_argument("--qc-tier", choices=["standard", "light", "deep", "two-pass"])
    parser.add_argument("--min-chunk-size", type=int, default=8)
    parser.add_argument("--max-chunk-size", type=int, default=32)
    parser.add_argument("--target-chars", type=int, default=1400)
    parser.add_argument("--hard-chars", type=int, default=2200)
    parser.add_argument("--context-halo", type=int, default=3)
    parser.add_argument("--flags-dir", default="", help="Directory containing <zh_file>.flags.json from translation. Defaults to --zh-dir.")
    parser.add_argument("--deep-neighbor-window", type=int, default=1)
    parser.add_argument("--reuse-chunk-boundaries", action="store_true", default=True)
    parser.add_argument("--no-reuse-chunk-boundaries", dest="reuse_chunk_boundaries", action="store_false")
    parser.add_argument("--chunk-dir", default="", help="Directory for resumable QC chunk cache. Defaults to <out_stem>_chunks next to --out.")
    parser.add_argument("--no-resume", dest="resume", action="store_false", help="Ignore cached successful QC chunks.")
    parser.add_argument("--force", action="store_true", help="Rerun all QC chunks even if cached chunks exist.")
    parser.add_argument("--plan-only", action="store_true", help="Build chunk manifest without calling the model.")
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument("--chunk-profile", help="JSON from resolve_chunk_profile.py")
    parser.add_argument("--model-class", default="", help="Optional model class hint, e.g. non_reasoning_instruct or reasoning.")
    parser.add_argument("--reasoning-token-budget", type=int, default=0, help="Minimum max_tokens budget for reasoning/hidden-thinking models. Prefer non-reasoning models for light/full QC.")
    parser.add_argument("--context", default="", help="Brief work-specific context and known ASR risks for QC.")
    parser.add_argument("--context-file", default="", help="Optional Markdown/text context profile to include in QC prompts.")
    add_preflight_args(parser)
    parser.set_defaults(resume=True)
    args = parser.parse_args()
    profile = enforce_preflight(args, "qc")
    root = Path(args.project_root)
    memory = memory_for(root, profile["stages"]["qc"])
    patterns = rules_for_scan()
    args.qc_tier = args.qc_tier or profile["stages"]["qc"].get("tier") or "two-pass"
    if Path(args.out).resolve() == (root / "qc_report.json").resolve():
        if args.qc_tier != profile["stages"]["qc"].get("tier", "two-pass") or args.qc_tier == "deep":
            raise SystemExit("Main QC report must match the confirmed full tier. Use a separate output for focused QC.")
        if args.chunk_dir and Path(args.chunk_dir).resolve() != (root / "qc_report_chunks").resolve():
            raise SystemExit("Keep the main QC manifest beside the main report")
    limits = apply_limits(args, "qc")
    args.deep_hard_chars = limits.get("deep_hard_chars", args.hard_chars)
    args.deep_target_chars = limits.get("deep_target_chars", args.target_chars)
    asr_dir, zh_dir, out = Path(args.asr_dir), Path(args.zh_dir), Path(args.out)
    chunk_dir = Path(args.chunk_dir) if args.chunk_dir else default_chunk_dir(out)
    flags_dir = Path(args.flags_dir) if args.flags_dir else zh_dir
    context = read_context(args.context, args.context_file)
    if profile.get("composite_asr"):
        context += ("\n即使日文通顺，若有同音误听、漏词、多人重叠或噪音误识别的具体迹象，请报告该编号，"
                    "在问题对象中加布尔字段 asr_uncertain=true，在 problem 中说明疑点。"
                    "听不到原音时不要猜词，可沿用当前译文作为 suggest。仅有中文措辞或风格问题时不要标记。")
    settings = {k: getattr(args, k) for k in (
        "model", "base_url", "chunk_mode", "qc_tier", "chunk_size", "min_chunk_size", "max_chunk_size",
        "target_chars", "hard_chars", "context_halo", "deep_neighbor_window", "deep_hard_chars",
        "deep_target_chars", "reasoning_token_budget")}
    settings["prompt"] = digest(SYSTEM_PROMPT)
    policy = profile["stages"]["qc"].get("flash")
    flash = Flash(policy, root) if policy else None
    if flash:
        settings["flash"] = policy
    ja_files = visible_files(asr_dir, "*.ja.asr.srt")
    zh_files = visible_files(zh_dir, "*.zh.srt")
    if not ja_files or {p.name.removesuffix(".ja.asr.srt") for p in ja_files} != {
            p.name.removesuffix(".zh.srt") for p in zh_files}:
        raise SystemExit("QC requires non-empty, matching JA and ZH directories")
    check_subtitles(profile, ja_files)
    check_subtitles(profile, zh_files, ".zh.srt")
    manifest = {"version": 3, "settings": settings, "files": {}, "status": "planned"}
    previous = {}
    plan_path = chunk_dir / "plan.json"
    if args.reuse_chunk_boundaries and plan_path.exists():
        try:
            saved = read_json(plan_path)
            if saved["settings"] == settings and saved["plan_sha256"] == digest(saved["files"]):
                previous = saved
        except (ValueError, KeyError, TypeError, OSError):
            pass
    jobs, report, fingerprints = [], {}, {}
    listening = listening_report(root, ja_files, profile)
    dependency = qc_dependencies(root, profile, ja_files, zh_files, memory=memory,
                                 flags_dir=flags_dir, patterns=patterns, listening=listening)
    for file_no, ja in enumerate(ja_files, 1):
        zh = zh_dir / (ja.name.removesuffix(".ja.asr.srt") + ".zh.srt")
        fingerprints[ja], fingerprints[zh] = file_digest(ja), file_digest(zh)
        pairs = load_pairs(ja, zh)
        flags = load_translation_flags(flags_dir, zh)
        track = ja.name.removesuffix(".ja.asr.srt")
        for index in qc_risk_indexes(pairs, patterns, memory, track, listening):
            flags.setdefault(index, []).append("risk_match")
        if flash:
            for index in listening.get("tracks", {}).get(track, {}).get("indexes", []):
                flags.setdefault(index, []).append("asr_uncertain")
        plan = build_qc_plan(pairs, qc_tier=args.qc_tier, flags=flags, previous_manifest=previous, file_name=ja.name, args=args)
        if args.qc_tier != "deep" and [i for c in plan[0][1] for i in c.target_indexes] != [p["i"] for p in pairs]:
            raise ValueError("Incomplete full QC coverage")
        targeted = [i for phase, chunks in plan if phase == "deep" for c in chunks for i in c.target_indexes]
        if args.qc_tier in {"deep", "two-pass"}:
            expected = select_deep_index_groups(pairs, flags=flags, neighbor_window=args.deep_neighbor_window,
                                                max_group_size=min(args.max_chunk_size, 10))
            if targeted != [i for group in expected for i in group]:
                raise ValueError("Incomplete risk QC coverage")
        report[ja.name] = []
        records = []
        manifest["files"][ja.name] = {"chunks": records, "ja_sha256": fingerprints[ja], "zh_sha256": fingerprints[zh],
                                      "count": len(pairs), "pairs_sha256": digest(pairs), "deep_indexes": targeted}
        for phase, chunks in plan:
            for chunk in chunks:
                hints = memory.chunk([*chunk.context_before, *chunk.items, *chunk.context_after],
                                     ja.name.removesuffix(".ja.asr.srt"))
                sig = chunk_signature(chunk=chunk, context=context, model=args.model, base_url=args.base_url,
                                      pass_name=phase, settings={**settings, "memory": digest(hint_prompt(hints))}, flags=flags)
                first, last = chunk_range(chunk)
                path = chunk_cache_path(chunk_dir, pass_name=phase, file_no=file_no, chunk_no=chunk.chunk_no,
                                        start_i=first, end_i=last)
                record = {**chunk_summary(chunk), "memory_ids": [h["id"] for h in hints], "pass": phase, "signature": sig, "status": "planned",
                          "cache_path": str(path), "chunk_no": chunk.chunk_no}
                records.append(record)
                if flash:
                    record["level"] = level_for(flags, chunk.target_indexes) if phase == "deep" and flash.budgeted else 0
                jobs.append((ja.name, chunk, record, path, hints))
    manifest["plan_sha256"] = digest(manifest["files"])
    write_json(plan_path, manifest)
    if args.plan_only:
        print(chunk_dir / "plan.json")
        return 0
    if not jobs:
        raise SystemExit("No QC targets for this tier. A deep-only run cannot certify full coverage.")
    marker = Path(str(out) + ".status.json")
    write_json(marker, {"status": "running"})
    if flash:
        run_flash_jobs(jobs, flash, args, context, report)
        jobs = []
    for name, chunk, record, cache, hints in tqdm(jobs, unit="chunk", disable=bool(flash)):
        sig, phase = record["signature"], record["pass"]
        issues = load_cached_chunk(cache, sig, chunk.target_indexes, phase) if args.resume and not args.force else None
        if issues is None:
            issues = retry_response(lambda: qc_chunk(
                chunk.items, chunk.context_before, chunk.context_after, url=args.base_url + "/chat/completions",
                api_key=args.api_key, model=args.model, timeout=args.timeout, context=context, qc_pass=phase,
                reasoning_token_budget=args.reasoning_token_budget, hints=hints))
            issues = checked_issues(issues, chunk.target_indexes, phase)
            write_json(cache, {"status": "ok", "signature": sig, "issues": issues, "sha256": digest(issues)})
            record["status"] = "ok"
        else:
            record["status"] = "cached"
        record["issue_count"] = len(issues)
        report[name].extend(issues)
    if any(file_digest(path) != value for path, value in fingerprints.items()):
        raise SystemExit("Subtitles changed during QC")
    if dependency != qc_dependencies(root, profile, ja_files, zh_files, flags_dir=flags_dir):
        raise SystemExit("QC evidence changed during the run")
    manifest.update(status="complete", updated_at=now_utc())
    write_json(chunk_dir / "manifest.json", manifest)
    write_json(out, report)
    write_json(marker, {"status": "complete", "profile_sha256": profile.get("profile_sha256"), "sha256": file_digest(out), "tier": args.qc_tier,
                        "dependency": dependency, "manifest_sha256": file_digest(chunk_dir / "manifest.json"),
                        "inputs": {p.name: value for p, value in fingerprints.items()}})
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
