from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta


@dataclass
class Subtitle:
    index: int
    start: timedelta
    end: timedelta
    content: str


TIMESTAMP_RE = re.compile(r"^(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})$")


def parse_timestamp(value: str) -> timedelta:
    match = TIMESTAMP_RE.match(value.strip())
    if not match:
        raise ValueError(f"Invalid timestamp: {value!r}")
    hours, minutes, seconds, milliseconds = match.groups()
    if int(minutes) >= 60 or int(seconds) >= 60:
        raise ValueError(f"Invalid timestamp: {value!r}")
    return timedelta(
        hours=int(hours),
        minutes=int(minutes),
        seconds=int(seconds),
        milliseconds=int(milliseconds.ljust(3, "0")),
    )


def parse_srt_text(text: str) -> list[Subtitle]:
    lines = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    subtitles: list[Subtitle] = []
    cursor = 0
    while cursor < len(lines):
        while cursor < len(lines) and not lines[cursor].strip():
            cursor += 1
        if cursor >= len(lines):
            break

        index_line = lines[cursor].strip()
        cursor += 1
        if not index_line.isdigit():
            raise ValueError(f"Expected subtitle index, found {index_line!r}")
        index = int(index_line)

        if cursor >= len(lines):
            raise ValueError(f"Missing timing line after subtitle {index}")
        timing_line = lines[cursor].strip()
        cursor += 1
        if "-->" not in timing_line:
            raise ValueError(f"Missing timing separator at subtitle {index}")
        start_text, end_text = timing_line.split("-->", 1)
        start = parse_timestamp(start_text)
        end = parse_timestamp(end_text)

        content_lines: list[str] = []
        while cursor < len(lines) and lines[cursor].strip():
            content_lines.append(lines[cursor])
            cursor += 1
        subtitles.append(Subtitle(index=index, start=start, end=end, content="\n".join(content_lines)))

    return subtitles


def format_srt_timestamp(value: timedelta) -> str:
    total_ms = int(round(value.total_seconds() * 1000))
    hours, remainder = divmod(total_ms, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, milliseconds = divmod(remainder, 1_000)
    return f"{hours:02}:{minutes:02}:{seconds:02},{milliseconds:03}"


def compose_srt_text(subtitles: list[Subtitle]) -> str:
    blocks: list[str] = []
    for subtitle in subtitles:
        blocks.append(
            "\n".join(
                [
                    str(subtitle.index),
                    f"{format_srt_timestamp(subtitle.start)} --> {format_srt_timestamp(subtitle.end)}",
                    subtitle.content,
                ]
            )
        )
    return "\n\n".join(blocks) + ("\n" if blocks else "")

def checked_srt(path) -> list[Subtitle]:
    cues = parse_srt_text(path.read_text(encoding="utf-8-sig"))
    if not cues or any(c.index != i or c.end <= c.start or not c.content.strip() for i, c in enumerate(cues, 1)):
        raise ValueError(f"Empty or malformed subtitles: {path}")
    return cues

def vtt_time(value: timedelta) -> str:
    return format_srt_timestamp(value).replace(",", ".")


def compose_vtt(subtitles: list[Subtitle]) -> str:
    lines = ["WEBVTT", ""]
    for subtitle in subtitles:
        lines.append(f"{vtt_time(subtitle.start)} --> {vtt_time(subtitle.end)}")
        lines.extend(subtitle.content.splitlines())
        lines.append("")
    return "\n".join(lines)


def parse_vtt_text(text: str) -> list[Subtitle]:
    blocks = re.split(r"\n[ \t]*\n+", text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip())
    if not re.fullmatch(r"WEBVTT(?:[ \t][^\n]*)?", blocks[0]):
        raise ValueError("Invalid WEBVTT header")
    cues = []
    for block in blocks[1:]:
        lines = block.splitlines()
        if lines[0].split()[0] in {"NOTE", "STYLE", "REGION"}:
            continue
        if "-->" not in lines[0]:
            lines.pop(0)
        if len(lines) < 2 or "-->" not in lines[0]:
            raise ValueError("Malformed VTT cue")
        start, end = lines.pop(0).split("-->", 1)

        def timestamp(value):
            token = value.strip().split()[0]
            if not re.fullmatch(r"(?:\d{2}:)?\d{2}:\d{2}\.\d{3}", token):
                raise ValueError(f"Invalid VTT timing: {token}")
            return parse_timestamp("00:" + token if token.count(":") == 1 else token)

        cues.append(Subtitle(len(cues) + 1, timestamp(start), timestamp(end), "\n".join(lines)))
    if not cues:
        raise ValueError("WEBVTT has no cues")
    return cues


def read_subtitles(path) -> list[Subtitle]:
    if path.suffix.lower() == ".vtt":
        return parse_vtt_text(path.read_text(encoding="utf-8-sig"))
    return checked_srt(path)
