#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from tqdm import tqdm

from preflight_gate import add_preflight_args, enforce_preflight
from resolve_chunk_profile import apply_limits
from subtitle_chunking import build_semantic_chunks, Chunk, chunk_summary
from subtitle_io import checked_srt, compose_srt_text, format_srt_timestamp, Subtitle
from track_scope import check_subtitles
from workflow_io import digest, file_digest, now_utc, read_json, write_json, write_text_atomic


SYSTEM_PROMPT = """你是专业的日译中 ASMR 字幕翻译器。
要求：
- 输出自然、有人情味、符合情境的简体中文。
- 保留亲密、撒娇、停顿、耳语的感觉，但不要生硬直译。
- 拟声词、喘息、亲吻/耳语/摩擦等重复声音可以简化为短中文或方括号提示，例如「[耳语]」「[亲吻声]」「……」。
- 修正常见 ASR 错字，但不要改写剧情。
- 只返回 JSON 数组，不要解释，不要 Markdown。
"""

ALLOWED_FLAGS = {
    "asr_uncertain",
    "adult_term",
    "speaker_ambiguous",
    "pronoun_ambiguous",
    "onomatopoeia",
    "long_line",
    "possible_noise",
    "needs_context",
}

PROMPT_VERSION = "translate-v3"

PRESETS = {
    "safe": {
        "chunk_mode": "dynamic",
        "chunk_size": 12,
        "min_chunk_size": 6,
        "max_chunk_size": 24,
        "target_chars": 900,
        "hard_chars": 1300,
        "context_before": 3,
        "context_after": 3,
    },
    "fast": {
        "chunk_mode": "dynamic",
        "chunk_size": 18,
        "min_chunk_size": 8,
        "max_chunk_size": 32,
        "target_chars": 1400,
        "hard_chars": 2200,
        "context_before": 2,
        "context_after": 2,
    },
    "turbo": {
        "chunk_mode": "dynamic",
        "chunk_size": 24,
        "min_chunk_size": 10,
        "max_chunk_size": 40,
        "target_chars": 1800,
        "hard_chars": 2600,
        "context_before": 1,
        "context_after": 1,
    },
}


def simplify_source_text(text: str) -> str:
    compact = re.sub(r"\s+", "", text)
    if len(compact) < 100:
        return text
    counts: dict[str, int] = {}
    for char in compact:
        counts[char] = counts.get(char, 0) + 1
    dominant = max(counts.values()) / max(1, len(compact))
    unique = len(counts)
    repeated_noise = dominant > 0.45 or unique <= 12
    soundish = bool(re.search(r"[んあぁはハアぅうっッ♡아青]+", compact))
    if repeated_noise and soundish:
        # Keep actual speech and punctuation. A repeated sound alone cannot
        # establish which action produced it.
        return re.sub(r"(.)\1{11,}", lambda match: match[1] * 6 + "…", text)
    return text


def post_json(url: str, api_key: str, payload: dict, timeout: int) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", errors="replace").strip()
        except Exception:
            detail = ""
        if len(detail) > 1000:
            detail = detail[:1000] + "...[truncated]"
        model = str(payload.get("model") or "")
        message = f"HTTP {exc.code} from {url} while calling model '{model}'."
        if exc.code == 500:
            message += (
                " For local stage switches, common causes are: the previous stage model still occupies memory; "
                "the target model failed to load or is too large; the backend cannot hot-switch models from the "
                "request model field; the model id is wrong; or the service needs a manual reload/restart. "
                "Run scripts/prepare_model_stage.py for the target stage before retrying."
            )
        if detail:
            message += f" Response body: {detail}"
        raise RuntimeError(message) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Could not reach {url}: {exc}") from exc


def extract_json_array(text: str) -> list[dict]:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    parsed = json.loads(text)
    if not isinstance(parsed, list) or any(not isinstance(row, dict) for row in parsed):
        raise ValueError("Expected a JSON array of objects")
    return parsed


def validated_translation(rows, indexes):
    result, flags = {}, {}
    for row in rows:
        index, zh, tags = row.get("i"), row.get("zh"), row.get("flags", [])
        if type(index) is not int or index not in indexes or index in result:
            raise ValueError(f"Invalid, duplicate or unexpected translation index {index}")
        if not isinstance(zh, str) or not zh.strip() or any(not line.strip() for line in zh.strip().splitlines()):
            raise ValueError(f"Invalid translation at {index}")
        if not isinstance(tags, list) or any(tag not in ALLOWED_FLAGS for tag in tags):
            raise ValueError(f"Invalid flags at {index}")
        result[index], flags[index] = zh.strip(), tags
    if set(result) != set(indexes):
        raise ValueError("Incomplete translation")
    return result, flags


def retry_response(call):
    for attempt in range(3):
        try:
            return call()
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            if attempt == 2:
                raise
            time.sleep(0.25 * (attempt + 1))


def translate_chunk(
    items: list[dict],
    context_before: list[dict],
    context_after: list[dict],
    *,
    url: str,
    api_key: str,
    model: str,
    timeout: int,
    reasoning_token_budget: int,
) -> tuple[dict[int, str], dict[int, list[str]]]:
    user_payload = json.dumps(
        {
            "context_before": context_before,
            "target_items": items,
            "context_after": context_after,
        },
        ensure_ascii=False,
        indent=2,
    )
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    "把 target_items 中每个 text 从日文翻译成简体中文。"
                    "context_before 和 context_after 只用于理解语义、角色关系、指代和动作连续性。"
                    "不要输出上下文编号，也不要把上下文字幕内容写入 target_items 的译文。"
                    "必须返回与 target_items 同样长度的 JSON 数组，每项格式为 "
                    "{\"i\": 原编号, \"zh\": \"中文字幕\", \"flags\": [\"可选风险标签\"]}。"
                    "flags 只能从 asr_uncertain、adult_term、speaker_ambiguous、pronoun_ambiguous、"
                    "onomatopoeia、long_line、possible_noise、needs_context 中选择；没有风险可为空数组。\n"
                    f"{user_payload}"
                ),
            },
        ],
        "temperature": 0.2,
        "max_tokens": max(1200, reasoning_token_budget, sum(len(item["text"]) for item in items) * 4 + 600),
        "chat_template_kwargs": {"enable_thinking": False},
    }
    data = post_json(url, api_key, payload, timeout)
    content = data["choices"][0]["message"].get("content", "")
    translated = extract_json_array(content)
    return validated_translation(translated, [item["i"] for item in items])


def chunk_range(chunk: Chunk) -> tuple[int, int]:
    return chunk.target_indexes[0], chunk.target_indexes[-1]


def chunk_signature(
    *,
    chunk: Chunk,
    context_before: list[dict[str, Any]],
    context_after: list[dict[str, Any]],
    model: str,
    base_url: str,
    settings: dict[str, Any],
) -> str:
    payload = {
        "prompt_version": PROMPT_VERSION,
        "model": model,
        "base_url": base_url.rstrip("/"),
        "settings": settings,
        "target_indexes": chunk.target_indexes,
        "items": chunk.items,
        "context_before": context_before,
        "context_after": context_after,
    }
    return digest(payload)


def chunk_cache_path(cache_dir: Path, *, chunk_no: int, start_i: int, end_i: int) -> Path:
    return cache_dir / f"chunk_{chunk_no:04d}_{start_i}-{end_i}.json"


def load_cached_chunk(path, signature, indexes):
    try:
        data = read_json(path)
        if data["status"] == "ok" and data["signature"] == signature and digest(data["rows"]) == data["sha256"]:
            return validated_translation(data["rows"], indexes)
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        pass
    return None


def apply_preset(args: argparse.Namespace) -> None:
    if not args.preset:
        return
    preset = PRESETS[args.preset]
    for key, value in preset.items():
        if getattr(args, key) is None:
            setattr(args, key, value)


def subtitle_to_item(sub: Subtitle) -> dict:
    return {
        "i": sub.index,
        "start": format_srt_timestamp(sub.start),
        "end": format_srt_timestamp(sub.end),
        "text": simplify_source_text(sub.content),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("input_srt")
    parser.add_argument("output_srt")
    parser.add_argument("--model")
    parser.add_argument("--base-url")
    parser.add_argument("--api-key")
    parser.add_argument("--preset", choices=sorted(PRESETS))
    parser.add_argument("--chunk-size", type=int, default=None)
    parser.add_argument("--chunk-mode", choices=["dynamic", "fixed"], default=None)
    parser.add_argument("--min-chunk-size", type=int, default=None)
    parser.add_argument("--max-chunk-size", type=int, default=None)
    parser.add_argument("--target-chars", type=int, default=None)
    parser.add_argument("--hard-chars", type=int, default=None)
    parser.add_argument("--context-before", type=int, default=None)
    parser.add_argument("--context-after", type=int, default=None)
    parser.add_argument("--flags-out", default="", help="Write translation risk flags JSON. Defaults to <output>.flags.json.")
    parser.add_argument("--manifest-out", default="", help="Write translation chunk manifest. Defaults to <output>.translate_manifest.json.")
    parser.add_argument("--chunk-cache-dir", default="", help="Directory for resumable translation chunk cache. Defaults to <output_stem>.translate_chunks.")
    parser.add_argument("--no-resume", dest="resume", action="store_false", help="Ignore cached successful translation chunks.")
    parser.add_argument("--force", action="store_true", help="Rerun all translation chunks even if cached chunks exist.")
    parser.add_argument("--overwrite-edited", action="store_true")
    parser.add_argument("--profile", default="", help="Write per-file translation timing profile JSON.")
    parser.add_argument("--plan-only", action="store_true", help="Build translation chunk manifest without calling the model.")
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--chunk-profile", help="JSON from resolve_chunk_profile.py")
    parser.add_argument("--model-class", default="", help="Optional model class hint, e.g. non_reasoning_instruct or reasoning.")
    parser.add_argument("--reasoning-token-budget", type=int, default=0, help="Minimum max_tokens budget for reasoning/hidden-thinking models. Prefer switching models instead of raising this for bulk translation.")
    parser.add_argument("--sleep", type=float, default=0.0)
    parser.add_argument("--progress-position", type=int, default=0)
    add_preflight_args(parser)
    parser.set_defaults(resume=True)
    args = parser.parse_args()
    profile = enforce_preflight(args, "translate")
    args.preset = args.preset or profile.get("chunk_preset", "fast")
    apply_preset(args)
    apply_limits(args, "translate")
    if min(args.context_before, args.context_after) < 0:
        raise SystemExit("Negative context window")
    src, out = Path(args.input_srt), Path(args.output_srt)
    check_subtitles(profile, [src])
    if out.name.endswith(".zh.srt") and out.name.removesuffix(".zh.srt") != src.name.removesuffix(".ja.asr.srt"):
        raise SystemExit("Translation must retain the confirmed track name")
    if out.resolve() == src.resolve():
        raise SystemExit("Translation may not replace the source")
    flags_path = Path(args.flags_out or str(out) + ".flags.json")
    manifest_path = Path(args.manifest_out or str(out) + ".translate_manifest.json")
    cache_dir = Path(args.chunk_cache_dir) if args.chunk_cache_dir else out.parent / f"{out.stem}.translate_chunks"
    started = time.monotonic()
    src_hash = file_digest(src)
    cues = checked_srt(src)
    chunks = build_semantic_chunks([subtitle_to_item(c) for c in cues], mode=args.chunk_mode, chunk_size=args.chunk_size,
        min_chunk_size=args.min_chunk_size, max_chunk_size=args.max_chunk_size, target_chars=args.target_chars,
        hard_chars=args.hard_chars, halo=max(args.context_before, args.context_after))
    settings = {key: getattr(args, key) for key in [*PRESETS[args.preset], "model", "base_url", "reasoning_token_budget"]}
    settings.update(prompt=digest(SYSTEM_PROMPT), input_sha256=src_hash)
    manifest = {"version": 3, "input_srt": str(src), "output_srt": str(out), "settings": settings,
                "prompt_version": PROMPT_VERSION, "chunks": []}
    jobs = []
    for chunk in chunks:
        before = chunk.context_before[-args.context_before:] if args.context_before else []
        after = chunk.context_after[:args.context_after]
        signature = chunk_signature(chunk=chunk, context_before=before, context_after=after,
                                    model=args.model, base_url=args.base_url, settings=settings)
        start, end = chunk_range(chunk)
        cache = chunk_cache_path(cache_dir, chunk_no=chunk.chunk_no, start_i=start, end_i=end)
        record = {**chunk_summary(chunk), "status": "planned", "signature": signature, "cache_path": str(cache)}
        manifest["chunks"].append(record)
        jobs.append((chunk, before, after, record, cache))
    plan = out.with_suffix(out.suffix + ".translate_plan.json")
    write_json(plan, manifest)
    if args.plan_only:
        print(plan)
        return 0
    old_hash = file_digest(out) if out.exists() else None
    if out.exists() and out.stat().st_size:
        prior = read_json(manifest_path) if manifest_path.exists() else {}
        if old_hash != prior.get("output_sha256"):
            if not args.overwrite_edited:
                raise SystemExit(f"Edited or unverified translation: {out}. Use --overwrite-edited to back up and replace.")
            from shutil import copy2
            copy2(out, out.with_name(f"{out.name}.{old_hash[:12]}.bak"))
    translations, flags = {}, {}
    for chunk, before, after, record, cache in tqdm(jobs, unit="chunk", position=args.progress_position):
        cached = (load_cached_chunk(cache, record["signature"], chunk.target_indexes)
                  if args.resume and not args.force else None)
        if cached:
            values, tags = cached
            record["status"] = "cached"
        else:
            values, tags = retry_response(lambda: translate_chunk(
                chunk.items, before, after, url=args.base_url + "/chat/completions", api_key=args.api_key,
                model=args.model, timeout=args.timeout, reasoning_token_budget=args.reasoning_token_budget))
            rows = [{"i": i, "zh": text, "flags": tags.get(i, [])} for i, text in values.items()]
            validated_translation(rows, chunk.target_indexes)
            write_json(cache, {"signature": record["signature"], "status": "ok", "rows": rows, "sha256": digest(rows)})
            record["status"] = "ok"
            if args.sleep:
                time.sleep(args.sleep)
        translations.update(values)
        flags.update(tags)
    text = compose_srt_text([Subtitle(c.index, c.start, c.end, translations[c.index]) for c in cues])
    if file_digest(src) != src_hash or (file_digest(out) if out.exists() else None) != old_hash:
        raise SystemExit("Subtitles changed while translating")
    write_text_atomic(out, text)
    write_json(flags_path, flags)
    metrics = {"stage": "translate", "duration_sec": time.monotonic() - started, "chunks": len(chunks),
               "cached_chunks": sum(r["status"] == "cached" for r in manifest["chunks"]), "updated_at": now_utc()}
    manifest.update(output_sha256=file_digest(out), status="complete", profile=metrics)
    write_json(manifest_path, manifest)
    if args.profile:
        write_json(Path(args.profile), metrics)
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
