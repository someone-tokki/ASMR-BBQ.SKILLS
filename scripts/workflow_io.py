"""File operations shared by workflow commands. Never partially publish a document."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def now_utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_text_atomic(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", newline="", delete=False) as handle:
            tmp = Path(handle.name)
            handle.write(value)
        tmp.replace(path)
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)


def write_json(path: Path, data: Any) -> None:
    write_text_atomic(path, json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def digest(value: Any) -> str:
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(data.encode()).hexdigest()


def file_digest(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


def api_key(stage: str, value: str | None, profile: dict | None = None) -> str:
    explicit = value or os.getenv(stage.upper() + "_API_KEY")
    if explicit:
        return explicit
    stages = (profile or {}).get("stages", {})
    url = stages.get(stage, {}).get("base_url", "").rstrip("/")
    if stage == "qc" and url and url == stages.get("translate", {}).get("base_url", "").rstrip("/"):
        return os.getenv("TRANSLATE_API_KEY") or "local-placeholder"
    return "local-placeholder"


def visible_files(directory: Path, pattern: str) -> list[Path]:
    return sorted(p for p in directory.glob(pattern) if p.is_file() and not p.name.startswith("._"))



@contextmanager
def writer_lock(path: Path, timeout: float = 15.0):
    """An OS-owned advisory lock survives file replacement and releases on exit."""
    import time
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError("Unsafe lock path")
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            def acquire():
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            def acquire():
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        end = time.monotonic() + timeout
        while True:
            try:
                acquire()
                break
            except OSError as exc:
                if time.monotonic() >= end:
                    owner = ""
                    if path.name == ".workflow.lock":
                        try:
                            handle.seek(1)
                            pid = handle.read(20).strip()
                            if pid.isdigit():
                                owner = f" (PID {int(pid)})"
                        except OSError:
                            pass
                    raise TimeoutError(f"Another writer is active: {path.name}{owner}") from exc
                time.sleep(0.05)
        if path.name == ".workflow.lock":
            # Keep byte zero reserved for msvcrt. Only the lock holder publishes its PID.
            if os.fstat(handle.fileno()).st_nlink != 1:
                raise ValueError("Unsafe workflow lock")
            handle.truncate(1)
            handle.write(str(os.getpid()).encode("ascii"))
            handle.flush()
        yield


def workflow_lock(root: Path):
    return writer_lock(root / ".workflow.lock", timeout=1)


def text_digest(value: str):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()
