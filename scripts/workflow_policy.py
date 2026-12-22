"""Stage dependencies exclude unrelated timestamps, output formats and run IDs."""
from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

from qc_evidence import listening_report
from scan_subtitle_risks import DEFAULT_RULES_PATH, compile_patterns, load_risk_patterns
from subtitle_io import checked_srt
from subtitle_prompts import QC_PROMPT, QC_VERSION, TRANSLATE_PROMPT, TRANSLATE_VERSION
from subtitle_readability import THRESHOLDS
from subtitle_memory import memory_for, norm
from workflow_io import digest, file_digest, read_json


def resolve_qc_tier(mode, backend, requested=""):
    if requested not in ("", "off", "light", "standard", "deep", "two-pass"):
        raise ValueError("Unknown QC tier")
    disabled = backend in {"off", "none"}
    if disabled:
        if mode != "draft" or requested not in ("", "off"):
            raise ValueError("Only an explicitly disabled draft can omit QC")
        return "off"
    if requested == "off":
        raise ValueError("QC backend and tier disagree. Select off explicitly for a draft.")
    return requested or "two-pass"


def read_if(path):
    return read_json(path) if path.is_file() else {}


def hashes(files):
    return {p.name: file_digest(p) for p in files}


def rules_for_scan():
    return compile_patterns(load_risk_patterns(DEFAULT_RULES_PATH, explicit=False))


def risk_indexes(pairs, patterns):
    return [p["i"] for p in pairs if any(regex.search(p["zh"]) for _, regex in patterns)]


def qc_risk_indexes(pairs, patterns, memory, track, listening):
    targets = set(risk_indexes(pairs, patterns))
    targets.update(listening.get("tracks", {}).get(track, {}).get("indexes", []))
    keys = {norm(rule.key) for rule in memory.rules
            if rule.kind == "risk" and (not rule.track or rule.track == track)}
    for pair in pairs:
        text = norm(pair["ja"] + "\n" + pair["zh"])
        if any(key in text for key in keys):
            targets.add(pair["i"])
    return sorted(targets)


def checks_key(inputs, listening):
    return digest(["checks-v3", inputs, listening, THRESHOLDS, [asdict(rule) for rule, _ in rules_for_scan()]])


def translation_key(profile):
    return digest([profile["tracks"], profile["stages"]["translate"], profile["chunk_preset"]])


def approval_for(profile, ja_files, imported, memory=None):
    # An imported document can also be an edited machine draft. Bind the
    # approval to the effective translation policy and the relevant rules.
    root = Path(profile["_preflight_profile_root"])
    memory = memory or memory_for(root, profile["stages"]["translate"])
    stems = {p.name.removesuffix(".zh.srt") for p in imported}
    sources = {p.name.removesuffix(".ja.asr.srt"): p for p in ja_files}
    keys = {name: memory.signature("\n".join(c.content for c in checked_srt(sources[name])), name)
            for name in stems}
    return digest([translation_key(profile), {name: file_digest(sources[name]) for name in stems},
                   hashes(imported), TRANSLATE_VERSION, TRANSLATE_PROMPT, keys])


def qc_dependencies(root, profile, ja_files, zh_files, *, memory=None, flags_dir=None, patterns=None, listening=None):
    """Only the matching evidence changes QC. The actual text is verified separately."""
    stage = profile["stages"]["qc"]
    memory = memory or memory_for(root, stage)
    patterns = rules_for_scan() if patterns is None else patterns
    listening = listening or listening_report(root, ja_files, profile)
    secondary = listening.get("composite_asr", {})
    if secondary.get("status") == "pending" or secondary.get("translation_pending"):
        raise ValueError("Run composite ASR before QC")
    evidence = {}
    ja_map = {p.name.removesuffix(".ja.asr.srt"): p for p in ja_files}
    for path in zh_files:
        stem = path.name.removesuffix(".zh.srt")
        flags = (flags_dir or path.parent) / (path.name + ".flags.json")
        if not flags.exists():
            flags = path.with_name(path.name + ".flags.json")
        zh = checked_srt(path)
        ja = checked_srt(ja_map[stem])
        pairs = [{"i": c.index, "ja": source.content, "zh": c.content} for c, source in zip(zh, ja)]
        risk = qc_risk_indexes(pairs, patterns, memory, stem, listening)
        matches = memory.signature("\n".join(c.content for c in ja + zh), stem)
        evidence[stem] = [read_if(flags), risk, matches]
    return digest([QC_VERSION, QC_PROMPT, stage, profile["tracks"], evidence, listening])


def check_reports(root):
    reports = [root / name for name in ("validate_report.json", "risk_report.json", "readability_report.json", "listening_review.json")]
    return hashes(reports) if all(p.is_file() for p in reports) else {}


def full_qc_report(root, stage, marker, report, inputs, dependency):
    if (not report.is_file() or marker.get("status") != "complete"
            or marker.get("inputs") != inputs or marker.get("dependency") != dependency
            or marker.get("sha256") != file_digest(report)):
        return False
    if stage["backend"] == "mcp":
        return (marker.get("tier") == "mcp" and marker.get("tool") == stage["tool"]
                and marker.get("manual_coverage_verified") is True)
    if marker.get("tier") != stage.get("tier", "two-pass"):
        return False
    path = root / "qc_report_chunks/manifest.json"
    if not path.is_file() or file_digest(path) != marker.get("manifest_sha256"):
        return False
    manifest = read_json(path)
    expected = {name for name in inputs if name.endswith(".ja.asr.srt")}
    if (manifest.get("status") != "complete" or set(manifest.get("files", {})) != expected
            or set(read_json(report)) != expected
            or manifest.get("settings", {}).get("qc_tier") != marker["tier"]):
        return False
    for name, record in manifest["files"].items():
        if (record["ja_sha256"] != inputs[name] or
                record["zh_sha256"] != inputs[name.removesuffix(".ja.asr.srt") + ".zh.srt"]):
            return False
        chunks = record["chunks"]
        phase = "standard" if marker["tier"] == "standard" else "light"
        indexes = [i for c in chunks if c["pass"] == phase for i in c["target_indexes"]]
        deep = [i for c in chunks if c["pass"] == "deep" for i in c["target_indexes"]]
        if (indexes != list(range(1, record["count"] + 1)) or deep != record.get("deep_indexes")
                or (deep and marker["tier"] != "two-pass")
                or any(c["status"] not in {"ok", "cached"} for c in chunks)):
            return False
    return True
