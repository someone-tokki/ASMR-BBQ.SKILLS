"""Opt-in request policy for Flash. Counters never include prompts or reasoning text."""
from __future__ import annotations

import json
import time
from pathlib import Path

from chat_provider import extract_json_array
from workflow_io import now_utc


class Truncated(ValueError):
    """Retry a smaller piece, never the same truncated payload."""


class ReasoningLeak(RuntimeError):
    """A backend ignored a confirmed generation control."""


def count(value):
    return value if type(value) is int and value >= 0 else None


def counters(response):
    usage = response.get("usage") or {}
    details = usage.get("completion_tokens_details") or usage.get("output_tokens_details") or {}
    stats = response.get("stats") or {}
    parts = [details.get("reasoning_tokens"), usage.get("reasoning_tokens"),
             stats.get("reasoning_output_tokens")]
    tokens = max((n for n in map(count, parts) if n is not None), default=None)
    choice = response["choices"][0]
    message = choice["message"]
    text = message.get("content") or ""
    separate = any(str(message.get(key) or "").strip() for key in ("reasoning_content", "reasoning", "thinking"))
    inline = any(s in text.lower() for s in ("<think>", "</think>", "<thinking>", "</thinking>"))
    return {"reasoning_tokens": tokens, "reasoning_detected": bool(separate or inline or tokens),
            "inline": inline, "output_tokens": count(usage.get("completion_tokens", usage.get("output_tokens"))),
            "finish_reason": choice.get("finish_reason")}


def level_for(flags, indexes):
    tags = {tag for i in indexes for tag in flags.get(i, ())}
    # Unclear audio requires listening, not text speculation.
    if tags & {"asr_uncertain", "possible_noise"}:
        return 0
    if "needs_context" in tags and tags & {"speaker_ambiguous", "pronoun_ambiguous"}:
        return 2
    return int(bool(tags & {"speaker_ambiguous", "pronoun_ambiguous", "needs_context"}))


class Flash:
    def __init__(self, policy: dict, root: Path | None = None):
        self.supports_budget = policy["reasoning"] == "budget"
        self.budgeted = self.supports_budget
        self.root = root
        self.events = []

    def request(self, send, url, key, payload, timeout, phase, *, level=0, windows=1):
        # A ceiling on *all* output is different from an independent thinking cap.
        budget = (0, 256, 768)[level] if self.budgeted and phase == "deep" else 0
        body = {**payload, "chat_template_kwargs": {"enable_thinking": bool(budget)},
                "max_tokens": payload["max_tokens"] + budget}
        if self.supports_budget:
            body["thinking_budget"] = budget
        start = time.monotonic()
        result = send(url, key, body, timeout)
        metrics = counters(result)
        event = {"time": now_utc(), "phase": phase, "windows": windows,
                 "elapsed_sec": round(time.monotonic() - start, 3), "budget": budget, **metrics}
        self.events.append(event)
        if self.root:
            path = self.root / "flash_metrics.jsonl"
            if path.is_symlink():
                raise RuntimeError("Unsafe Flash metrics path")
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(event) + "\n")
        if budget and (metrics["reasoning_tokens"] is None or metrics["reasoning_tokens"] > budget
                       or metrics["inline"] or metrics["finish_reason"] == "length"):
            # An unmetered provider cannot safely keep using optional reasoning.
            self.budgeted = False
            return self.request(send, url, key, payload, timeout, phase, windows=windows)
        if not budget and metrics["reasoning_detected"]:
            raise ReasoningLeak("Flash detected reasoning despite disable controls. Check backend or template before resuming.")
        if self.budgeted and metrics["reasoning_tokens"] is None:
            self.budgeted = False
        if metrics["finish_reason"] == "length":
            if not (result["choices"][0]["message"].get("content") or "").strip():
                raise ReasoningLeak("Flash exhausted output tokens without visible text. Verify reasoning controls.")
            raise Truncated("Flash output truncated. Reduce block size or check hidden reasoning.")
        return result


def probe(policy, stage, model, url, key, timeout, max_sec):
    """Exercise the same L0 templates, parsing and control fields used in production."""
    runner = Flash(policy)
    kwargs = dict(url=url, api_key=key, model=model, timeout=timeout,
                  reasoning_token_budget=0, flash=runner)
    if stage == "translate":
        from translate_srt_omlx import translate_chunk
        translate_chunk([{"i": 1, "text": "おやすみ。"}], [], [], **kwargs)
    else:
        from qc_srt_omlx import qc_chunk
        qc_chunk([{"i": 1, "ja": "おやすみ。", "zh": "晚安。"}], [], [], context="", qc_pass="light", **kwargs)
    if runner.events[0]["elapsed_sec"] > max_sec:
        raise RuntimeError("Flash structured probe exceeded latency threshold")
    return runner.events[0]


def split_request(call, items, before, after, depth=0):
    """Bound recovery costs. Preserve context and validate each child independently."""
    try:
        return [call(items, before, after)]
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        if depth >= 2:
            raise
        if len(items) < 2:
            if isinstance(exc, Truncated):
                raise
            return [call(items, before, after)]
        middle = len(items) // 2
        left, right = items[:middle], items[middle:]
        return (split_request(call, left, before, (right + after)[:2], depth+1)
                + split_request(call, right, (before + left)[-2:], after, depth+1))


def packs(jobs, max_chars):
    """Bundle small, isolated windows from one track only. Never merge their context."""
    pack, cost = [], 0
    for job in jobs:
        name, chunk, record, _, hints = job
        size = len(compact([chunk.context_before, chunk.items, chunk.context_after, hints]))
        if pack and (record["pass"] != "deep" or name != pack[0][0]
                     or record["level"] != pack[0][2]["level"]
                     or len(pack) >= 3 or cost + size > max_chars):
            yield pack
            pack, cost = [], 0
        if record["pass"] != "deep" or size > max_chars:
            yield [job]
        else:
            pack.append(job)
            cost += size
    if pack:
        yield pack


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def packed_qc(runner, pack, send, validate, url, key, model, timeout, context):
    from subtitle_memory import hint_prompt
    from subtitle_prompts import QC_PROMPT
    windows = [{"window": n, "hints": hint_prompt(hints), "context_before": c.context_before,
                "target_items": c.items, "context_after": c.context_after}
               for n, (_, c, _, _, hints) in enumerate(pack, 1)]
    prompt = (
        "风险深检。每个窗口相互独立，禁止跨窗推断。只检查本窗口 target_items 的编号。"
        "每窗返回一项，window 是输入的整数编号，issues 是问题数组，每个问题包含整数 i、"
        "非空中文 problem 和 suggest。没有问题也要返回该窗口并填写空数组。"
        '格式示例 [{"window":1,"issues":[]}]\n'
    )
    data = compact({"context": context, "windows": windows})
    payload = {"model": model, "messages": [{"role": "system", "content": QC_PROMPT},
               {"role": "user", "content": prompt + data}], "temperature": 0.1,
               "max_tokens": 800 + 120 * sum(len(w["target_items"]) for w in windows)}
    try:
        response = runner.request(send, url, key, payload, timeout, "deep",
                                  level=pack[0][2]["level"], windows=len(pack))
        rows = extract_json_array(response["choices"][0]["message"]["content"])
        if any(type(row.get("window")) is not int or not 1 <= row["window"] <= len(pack) for row in rows):
            return {}
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return {}
    valid = {}
    for n, job in enumerate(pack, 1):
        matches = [r for r in rows if r["window"] == n]
        if len(matches) == 1:
            try:
                valid[n] = validate(matches[0].get("issues"), job[1].target_indexes, "deep")
            except ValueError:
                pass  # Redo only this invalid window via the ordinary single-window contract.
    return valid
