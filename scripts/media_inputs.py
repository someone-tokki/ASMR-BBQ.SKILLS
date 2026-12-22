"""Single inventory contract for discovery, preparation and transcription."""
from __future__ import annotations

import json
import math
import subprocess
import tempfile
import wave
from contextlib import contextmanager
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit


AUDIO_EXTENSIONS = {".wav", ".wave", ".flac", ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wma"}
# WebM can carry video even when distributed alongside audio-only tracks.
VIDEO_EXTENSIONS = {".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".wmv", ".flv",
                    ".mpg", ".mpeg", ".ts", ".mts", ".m2ts", ".3gp", ".ogv", ".vob"}
VIDEO_AUDIO_STREAM = "0:a:0"
GENERATED = {"subtitle_project", "subtitles", "channel_recovery", "asr_prepared", ".git", "__MACOSX"}


def is_video(path: Path) -> bool:
    return path.suffix.lower() in VIDEO_EXTENSIONS


def is_audio(path: Path) -> bool:
    return (path.is_file() and not path.name.startswith("._")
            and (path.suffix.lower() in AUDIO_EXTENSIONS or is_video(path)))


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


def probe_video(path: Path) -> tuple[int | None, float | None]:
    """Return audio stream count and playback duration. Missing ffprobe leaves both unknown."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-select_streams", "a",
             "-show_entries", "stream=index:format=duration", "-of", "json", str(path.resolve())],
            check=True, capture_output=True, timeout=30,
        )
        data = json.loads(result.stdout)
        count = len(data["streams"])
    except FileNotFoundError:
        return None, None
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"Cannot inspect video: {path}") from exc
    try:
        duration = float(data["format"]["duration"])
        return count, duration if math.isfinite(duration) and duration > 0 else None
    except (ValueError, KeyError, TypeError):
        return count, None


def run_ffmpeg_pcm(audio_path: Path, output: Path) -> None:
    """Decode the same stereo signal for transcription and channel analysis."""
    command = ["ffmpeg", "-nostdin", "-v", "error"]
    if is_video(audio_path):
        command += ["-xerror", "-protocol_whitelist", "file"]
    command += ["-i", str(audio_path.resolve()), "-vn"]
    if is_video(audio_path):
        # Keep initial silence and gaps relative to the container's playback origin.
        command += ["-map", VIDEO_AUDIO_STREAM, "-map_metadata", "-1", "-map_chapters", "-1",
                    "-af", "aresample=16000:async=1:first_pts=0"]
    command += ["-ac", "2", "-ar", "16000", "-c:a", "pcm_s16le", "-y", str(output)]
    try:
        subprocess.run(command, check=True, capture_output=True)
    except FileNotFoundError as exc:
        raise RuntimeError(f"ffmpeg is required to extract audio from {audio_path.name}") from exc
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode(errors="replace").strip()[-500:]
        raise RuntimeError(f"Cannot decode audio from {audio_path.name}. Check the audio stream. {detail}") from exc
    if not wav_duration(output):
        raise RuntimeError(f"Empty audio stream in {audio_path.name}")


@contextmanager
def asr_audio(source: Path, project_root: Path):
    """Only materialize a video soundtrack for the duration of an authorized job."""
    if not is_video(source):
        yield source
        return
    with tempfile.TemporaryDirectory(dir=project_root, prefix="video-") as temp:
        wav = Path(temp) / "audio.wav"
        try:
            run_ffmpeg_pcm(source, wav)
        except RuntimeError as exc:
            raise SystemExit(str(exc)) from exc
        yield wav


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
