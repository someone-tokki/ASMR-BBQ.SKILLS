"""Single inventory contract for discovery, preparation and transcription."""
from __future__ import annotations

import math
import subprocess
import wave
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit


AUDIO_EXTENSIONS = {".wav", ".wave", ".flac", ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".webm", ".wma"}
GENERATED = {"subtitle_project", "subtitles", "channel_recovery", "asr_prepared", ".git", "__MACOSX"}


def is_audio(path: Path) -> bool:
    return path.is_file() and not path.name.startswith("._") and path.suffix.lower() in AUDIO_EXTENSIONS


def collect_audio(input_path: Path, pattern: str = "*", recursive: bool = False) -> list[Path]:
    if input_path.is_file():
        return [input_path] if is_audio(input_path) else []
    files = input_path.rglob(pattern) if recursive else input_path.glob(pattern)
    return sorted(p for p in files if is_audio(p)
                  and not GENERATED.intersection(p.relative_to(input_path).parts[:-1])
                  and p.resolve().is_relative_to(input_path.resolve()))


def wav_duration(path: Path) -> float | None:
    if path.suffix.lower() not in {".wav", ".wave"}:
        return None
    try:
        with wave.open(str(path), "rb") as handle:
            return handle.getnframes() / handle.getframerate()
    except (OSError, EOFError, wave.Error, ZeroDivisionError):
        return None


def audio_duration(path: Path) -> float | None:
    duration = wav_duration(path)
    if duration:
        return duration
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nk=1:nw=1", str(path)],
            capture_output=True, check=True, text=True, timeout=30,
        )
        value = float(result.stdout.strip())
        return value if math.isfinite(value) and value > 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def duration_error(left, right) -> float | None:
    try:
        a, b = float(left), float(right)
    except (ValueError, TypeError):
        return None
    if not (math.isfinite(a) and math.isfinite(b)) or min(a,b) <= 0:
        return None
    return abs(a - b) / max(a, b)


def local_url(value: str) -> bool:
    try:
        parsed = urlsplit(value)
        return (parsed.scheme in {"http", "https"} and not (parsed.username or parsed.password or parsed.query or parsed.fragment)
                and (parsed.hostname == "localhost" or ip_address(parsed.hostname or "").is_loopback))
    except ValueError:
        return False
