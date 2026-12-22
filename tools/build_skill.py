#!/usr/bin/env python3
"""Build a reproducible local Skill archive. Never install, publish or read a live user library."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from check_environment import REQUIRED_SCRIPTS

NAME = "asmr-subtitle-translator"
DOCS = (
    "agent_start", "asmr_subtitle_workflow_no_script", "asmr_subtitle_workflow_with_script",
    "asmr_translation_corpus", "channel_recovery", "cli_design", "learning_library_guide",
    "platform_compatibility", "preflight_confirmation", "task_routing", "user_guide", "workflow_common", "flash",
)
SENSITIVE = re.compile(
    r"(?i)(?:/Users/|/home/|[A-Z]:[\\/]Users[\\/])[\w.-]+[/\\]|"
    r"[\w.+-]+@[\w.-]+\.\w+|sk-[a-z0-9_-]{16,}|-----BEGIN [\w ]*PRIVATE KEY-----"
)


def contents():
    files = ["SKILL.md", "agents/openai.yaml", "scripts/requirements.txt",
             "data/model_chunk_profiles.json", "data/subtitle_risk_patterns.json",
             "references/style.md", "references/terms.md", "references/risk-notes.md",
             *[f"docs/{name}.md" for name in DOCS], *[f"scripts/{name}" for name in REQUIRED_SCRIPTS]]
    blobs = {}
    for name in sorted(files):
        path = ROOT / name
        if path.resolve() != path:
            raise ValueError(f"Unexpected link in package: {name}")
        text = path.read_text(encoding="utf-8")
        if name.startswith("references/"):
            text = re.sub(r"(?m)^- 来源：.*\n?", "", text)
        if name.endswith(".md"):
            text = re.sub(r"RJ\d{5,}", "RJxxxx", text)
        if SENSITIVE.search(text):
            raise ValueError(f"Check personal data or credentials in {name}")
        blobs[name] = text.encode()
    blobs["references/pending.md"] = "# 待验证的内容请保存在作品记录或个人库中\n".encode()
    return blobs


def manifest(blobs):
    hashes = {name: hashlib.sha256(content).hexdigest() for name, content in blobs.items()}
    version = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()[:16]
    return {"schema_version": 1, "version": version, "sha256": hashes}


def verify(directory, report):
    changed = []
    for name, expected in report["sha256"].items():
        path = directory / name
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            changed.append(name)
    return changed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", type=Path, help="Compare a local Skill directory with the current release files")
    args = parser.parse_args()
    data = contents()
    report = manifest(data)
    if args.verify:
        changed = verify(args.verify, report)
        print(json.dumps({"version": report["version"], "missing_or_changed": changed}, indent=2))
        return int(bool(changed))
    data["manifest.json"] = (json.dumps(report, indent=2, sort_keys=True) + "\n").encode()
    target = ROOT / "dist" / f"{NAME}.zip"
    target.parent.mkdir(exist_ok=True)
    if target.is_symlink() or target.parent.is_symlink():
        raise ValueError("Unexpected package output location")
    with ZipFile(target, "w", compression=ZIP_DEFLATED) as zf:
        for name, content in sorted(data.items()):
            info = ZipInfo(NAME + "/" + name)
            info.external_attr = 0o100644 << 16
            zf.writestr(info, content, compress_type=ZIP_DEFLATED)
    with ZipFile(target) as zf:
        if zf.testzip() or any(zf.read(NAME + "/" + k) != v for k, v in data.items()):
            raise ValueError("Package verification failed")
    print(f"{target.name}  {report['version']}  {len(data)} files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
