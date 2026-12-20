#!/usr/bin/env python3
from __future__ import annotations

import argparse
import re
import subprocess
from dataclasses import dataclass
from difflib import SequenceMatcher
from html.parser import HTMLParser
from pathlib import Path

from subtitle_io import checked_srt, Subtitle
from workflow_io import file_digest, visible_files, write_json, write_text_atomic


@dataclass
class MatchResult:
    start_page: int
    end_page: int
    ratio: float
    script_text: str


def normalize(text: str) -> str:
    text = text.replace("︙", "…")
    text = re.sub(r"\s+", "", text)
    text = re.sub(r"[0-9０-９]", "", text)
    text = re.sub(r"[-‐‑–—―ー−]+", "ー", text)
    text = re.sub(r"[、。,.!?！？♡❤♪『』「」()\[\]（）…・:：;；\"'“”]", "", text)
    return text


def clean_pdf_page(text: str) -> str:
    lines: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if re.fullmatch(r"-\s*\d+\s*-", line):
            continue
        if re.fullmatch(r"[\d\s]+", line):
            continue
        lines.append(line)
    return "\n".join(lines)


def extract_pdf_pages(pdf: Path) -> list[str]:
    out = subprocess.check_output(["pdftotext", "-layout", str(pdf), "-"], text=True)
    return [clean_pdf_page(page) for page in out.removesuffix("\f").split("\f")]


class ScriptText(HTMLParser):
    """Extract visible text offline, without loading external resources."""
    def __init__(self):
        super().__init__()
        self.hidden = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "head", "template"}:
            self.hidden += 1
        elif not self.hidden and tag in {"br", "p", "div", "li", "tr"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "head", "template"}:
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def script_blocks(path):
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return extract_pdf_pages(path), "page"
    if suffix not in {".txt", ".html", ".htm", ".md"}:
        raise ValueError("Expected a PDF, UTF-8 text, Markdown or HTML script")
    text = path.read_text(encoding="utf-8-sig")
    html = suffix in {".html", ".htm"}
    if html:
        parser = ScriptText()
        parser.feed(text)
        parser.close()
        text = "".join(parser.parts)
    lines = text.splitlines()
    return ["\n".join(lines[i:i+40]) for i in range(0, len(lines), 40)], "visible_line" if html else "line"


def read_srt_text(path: Path) -> tuple[str, list[Subtitle]]:
    subs = checked_srt(path)
    return "\n".join(sub.content for sub in subs), subs


def best_page_window(asr_norm: str, pages: list[str], *, max_window: int = 12) -> MatchResult:
    best = MatchResult(1, 1, 0.0, pages[0] if pages else "")
    page_norms = [normalize(page) for page in pages]
    for start in range(len(pages)):
        if not page_norms[start]:
            continue
        for end in range(start, min(len(pages), start + max_window)):
            script_norm = "".join(page_norms[start : end + 1])
            if not script_norm:
                continue
            matcher = SequenceMatcher(None, asr_norm, script_norm, autojunk=False)
            if matcher.real_quick_ratio() <= best.ratio or matcher.quick_ratio() <= best.ratio:
                continue
            ratio = matcher.ratio()
            if ratio > best.ratio:
                best = MatchResult(start + 1, end + 1, ratio, "\n".join(pages[start : end + 1]))
    return best


def suspicious_segments(subs: list[Subtitle], script_norm: str, limit: int | None = None) -> list[tuple[int, str, float]]:
    suspicious: list[tuple[int, str, float]] = []
    for sub in subs:
        text_norm = normalize(sub.content)
        if len(text_norm) < 4:
            continue
        if text_norm in script_norm:
            continue
        # Compare against short windows around likely substrings by brute force stride.
        best = 0.0
        window = max(12, min(len(text_norm) * 3, 120))
        for i in range(0, max(1, len(script_norm) - window), max(1, window // 3)):
            ratio = SequenceMatcher(None, text_norm, script_norm[i : i + window], autojunk=False).ratio()
            if ratio > best:
                best = ratio
        if best < 0.45:
            suspicious.append((sub.index, sub.content.replace("\n", " "), best))
    return suspicious[:limit]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--script", "--pdf", dest="script", required=True)
    parser.add_argument("--json-out", type=Path, help="Defaults to the Markdown report stem with .json")
    parser.add_argument("--skip-track", action="append", default=[], help="Stem without corresponding script")
    parser.add_argument("--asr-dir", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()

    source = Path(args.script)
    asr_dir = Path(args.asr_dir)
    out = Path(args.out)

    signature = file_digest(source)
    pages, unit = script_blocks(source)
    if not any(normalize(page) for page in pages):
        raise ValueError("No readable script text")
    output = args.json_out or out.with_suffix(".json")
    if len({path.resolve() for path in (source, out, output)}) != 3:
        raise ValueError("Choose separate input, Markdown and JSON paths")
    report = {"version": 1, "source_sha256": signature, "unit": unit, "tracks": {}}
    rows: list[str] = [
        f"# {source.stem} ASR 与台本比对",
        "",
        f"- Script blocks parsed: {len(pages)}",
        "- Similarity is fuzzy text similarity after removing punctuation/spaces/numbers.",
        "",
        "| Track | Source range | Similarity | ASR segments | Notes |",
        "|---|---:|---:|---:|---|",
    ]

    detail_sections: list[str] = []
    for srt_path in visible_files(asr_dir, "*.ja.asr.srt"):
        stem = srt_path.name.removesuffix(".ja.asr.srt")
        sha = file_digest(srt_path)
        if stem in args.skip_track:
            report["tracks"][stem] = {"ja_sha256": sha, "status": "not_applicable"}
            continue
        text, subs = read_srt_text(srt_path)
        asr_norm = normalize(text)
        match = best_page_window(asr_norm, pages)
        script_norm = normalize(match.script_text)
        suspicious = suspicious_segments(subs, script_norm)
        if file_digest(srt_path) != sha:
            raise ValueError("ASR changed during script comparison")
        start, end = match.start_page, match.end_page
        if unit != "page":
            start, end = (start - 1) * 40 + 1, (end - 1) * 40 + len(pages[end - 1].split("\n"))
        by_index = {cue.index: cue for cue in subs}
        report["tracks"][stem] = {
            "ja_sha256": sha, "source_range": [start, end], "similarity": round(match.ratio, 4),
            "status": "compared", "candidates": [
                {"index": i, "start": by_index[i].start.total_seconds(), "end": by_index[i].end.total_seconds(),
                 "score": round(score, 4), "reason": "script_mismatch"} for i, _, score in suspicious]}
        note = "good" if match.ratio >= 0.58 else "needs review"
        rows.append(
            f"| `{srt_path.stem}` | {unit} {start}-{end} | {match.ratio:.3f} | {len(subs)} | {note}; suspicious={len(suspicious)} |"
        )
        detail_sections.append(f"## {srt_path.stem}\n")
        detail_sections.append(f"- Best range: {unit} {start}-{end}\n")
        detail_sections.append(f"- Similarity: {match.ratio:.3f}\n")
        if suspicious:
            detail_sections.append("- Low-confidence ASR segments:\n")
            for index, content, score in suspicious[:12]:
                clipped = content[:90] + ("..." if len(content) > 90 else "")
                detail_sections.append(f"  - #{index} score={score:.2f}: `{clipped}`\n")
        else:
            detail_sections.append("- Low-confidence ASR segments: none in sampled threshold.\n")
        detail_sections.append("\n")

    if file_digest(source) != signature:
        raise ValueError("Script changed during comparison")
    write_text_atomic(out, "\n".join(rows) + "\n\n" + "".join(detail_sections))
    write_json(output, report)
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
