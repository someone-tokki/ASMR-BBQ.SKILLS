"""File operations shared by workflow commands. Never partially publish a document."""
from __future__ import annotations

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
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as handle:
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
