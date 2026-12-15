#!/usr/bin/env python3
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


RISK_TERMS = [
    "耳舐め",
    "耳舐",
    "耳なめ",
    "おちんちん",
    "ちんちん",
    "射精",
    "中出し",
    "フェラ",
    "手コキ",
    "乳首",
    "挿入",
    "騎乗位",
    "キス",
    "喘",
    "耳舔",
    "舔耳",
    "口交",
    "手冲",
    "乳头",
    "插入",
    "骑乘",
]


@dataclass(frozen=True)
class Chunk:
    chunk_no: int
    items: list[dict[str, Any]]
    context_before: list[dict[str, Any]]
    context_after: list[dict[str, Any]]
    reason: str

    @property
    def target_indexes(self) -> list[int]:
        return [int(item["i"]) for item in self.items]


def item_text(item: dict[str, Any]) -> str:
    parts = [str(item.get(key, "")) for key in ("text", "ja", "zh")]
    return "\n".join(part for part in parts if part)


def item_chars(item: dict[str, Any]) -> int:
    return len(item_text(item))


def item_risk_score(item: dict[str, Any]) -> int:
    text = item_text(item)
    score = sum(1 for term in RISK_TERMS if term in text)
    if len(text) > 140:
        score += 1
    if "\n" in str(item.get("zh", "")):
        score += 1
    if any(marker in text for marker in ["???", "？？？", "�", "□"]):
        score += 2
    if any("\u3040" <= ch <= "\u30ff" for ch in str(item.get("zh", ""))):
        score += 1
    return score


def time_gap(prev: dict[str, Any], current: dict[str, Any]) -> float:
    from subtitle_io import parse_timestamp

    def seconds(value):
        return parse_timestamp(value).total_seconds() if isinstance(value, str) and ":" in value else float(value)

    if "start" not in current or "end" not in prev:
        return 0.0
    return seconds(current["start"]) - seconds(prev["end"])


def natural_boundary(prev: dict[str, Any], current: dict[str, Any], *, gap_seconds: float) -> bool:
    if time_gap(prev, current) >= gap_seconds:
        return True
    text = item_text(prev).strip()
    if text.endswith(("。", "！", "？", "…", "……", ".", "!", "?")) and len(text) >= 18:
        return True
    return False


def add_halo(items: list[dict[str, Any]], chunks: list[tuple[list[dict[str, Any]], str]], halo: int) -> list[Chunk]:
    index_to_position = {int(item["i"]): pos for pos, item in enumerate(items)}
    result: list[Chunk] = []
    for chunk_no, (target_items, reason) in enumerate(chunks, start=1):
        start_pos = index_to_position[int(target_items[0]["i"])]
        end_pos = index_to_position[int(target_items[-1]["i"])]
        before = items[max(0, start_pos - halo) : start_pos]
        after = items[end_pos + 1 : end_pos + 1 + halo]
        result.append(
            Chunk(
                chunk_no=chunk_no,
                items=target_items,
                context_before=before,
                context_after=after,
                reason=reason,
            )
        )
    return result


def build_semantic_chunks(
    items: list[dict[str, Any]],
    *,
    mode: str,
    chunk_size: int,
    min_chunk_size: int,
    max_chunk_size: int,
    target_chars: int,
    hard_chars: int,
    halo: int = 0,
    gap_seconds: float = 1.2,
    risk_score_fn: Callable[[dict[str, Any]], int] = item_risk_score,
) -> list[Chunk]:
    if not items:
        return []
    if min(chunk_size, min_chunk_size, max_chunk_size, target_chars, hard_chars) < 1 or halo < 0:
        raise ValueError("Invalid chunk limits")
    raw_chunks = []
    current = []
    chars = risk = 0
    for item in items:
        size = item_chars(item)
        if size > hard_chars:
            raise ValueError(f"Subtitle {item['i']} exceeds hard character limit {hard_chars}")
        reason = ""
        if chars + size > hard_chars:
            reason = "hard_chars"
        elif len(current) >= max_chunk_size:
            reason = "max_chunk_size"
        elif mode == "fixed":
            if len(current) >= chunk_size:
                reason = "fixed_size"
        elif len(current) >= min_chunk_size:
            if risk >= 5:
                reason = "risk_density"
            elif chars >= target_chars and natural_boundary(current[-1], item, gap_seconds=gap_seconds):
                reason = "semantic_gap_or_sentence"
            elif len(current) >= chunk_size and chars >= target_chars:
                reason = "target_chars"
        if reason:
            raw_chunks.append((current, reason))
            current = []
            chars = risk = 0
        current.append(item)
        chars += size
        risk += risk_score_fn(item)
    if current:
        raw_chunks.append((current, "end"))
    return add_halo(items, raw_chunks, halo)


def build_chunks_from_indexes(
    items: list[dict[str, Any]],
    target_index_groups: list[list[int]],
    *,
    halo: int,
    reason: str = "manifest_reuse",
) -> list[Chunk]:
    by_index = {int(item["i"]): item for item in items}
    raw: list[tuple[list[dict[str, Any]], str]] = []
    for group in target_index_groups:
        target = [by_index[index] for index in group if index in by_index]
        if target and len(target) == len(group):
            raw.append((target, reason))
    return add_halo(items, raw, halo)


def chunk_summary(chunk: Chunk) -> dict[str, Any]:
    return {
        "start_i": chunk.target_indexes[0],
        "end_i": chunk.target_indexes[-1],
        "target_indexes": chunk.target_indexes,
        "context_before_indexes": [int(item["i"]) for item in chunk.context_before],
        "context_after_indexes": [int(item["i"]) for item in chunk.context_after],
        "count": len(chunk.items),
        "chars": sum(item_chars(item) for item in chunk.items),
        "risk_score": sum(item_risk_score(item) for item in chunk.items),
        "reason": chunk.reason,
    }
