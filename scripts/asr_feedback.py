"""Bind ASR diagnostics and downstream requests to confirmed, current subtitle cues."""
from __future__ import annotations

import math
import re
from pathlib import Path

from subtitle_io import checked_srt
from track_scope import project_paths
from workflow_io import digest, file_digest, read_json


def metric(row, name, low, high):
    value = row.get(name)
    if type(value) in (int, float) and low <= value <= high and math.isfinite(value):
        return value
    return None


def confidence_reasons(row):
    """These are warning thresholds, not calibrated probabilities of a transcription error."""
    logp = metric(row, "avg_logprob", -1000, 0)
    silence = metric(row, "no_speech_prob", 0, 1)
    ratio = metric(row, "compression_ratio", 0, 1000)
    confidence = metric(row, "confidence", 0, 1)
    flags = {}
    if logp is not None and logp <= -1:
        flags["avg_logprob"] = logp
    if confidence is not None and confidence <= .5:
        flags["confidence"] = confidence
    if ratio is not None and ratio >= 2.4:
        flags["compression_ratio"] = ratio
    if silence is not None and (silence >= .85 or (silence >= .6 and logp is not None and logp <= -.5)):
        flags["no_speech_prob"] = silence
    return flags


def primary_diagnostics(files, ja_hashes, profile):
    """Only read the sibling raw result bound to the unedited transcript by the ASR manifest."""
    primary = profile["stages"]["asr"]
    if primary.get("reuse_existing") or primary["backend"] == "reuse_existing":
        return {}
    manifests = {}
    result = {}
    for path in files:
        manifest = path.parent / "asr_manifest.json"
        if manifest not in manifests:
            manifests[manifest] = read_json(manifest)["entries"] if manifest.is_file() else {}
        record = manifests[manifest].get(str(path.resolve()), {})
        raw = path.with_suffix(".json")
        if (record.get("status") != "success" or record.get("srt_sha256") != ja_hashes[path.name]
                or raw.is_symlink() or not raw.is_file() or record.get("json_sha256") != file_digest(raw)):
            continue
        from asr_resume import checked_segments
        try:
            segments = checked_segments(read_json(raw))
        except (ValueError, TypeError, KeyError):
            continue
        cues = checked_srt(path)
        if len(segments) != len(cues):
            continue
        risks = []
        for cue, row in zip(cues, segments):
            metrics = confidence_reasons(row)
            if metrics and cue.content == row["text"] and all(
                    abs(getattr(cue, key).total_seconds() - row[key]) <= .001 for key in ("start", "end")):
                risks.append({"index": cue.index, "start": cue.start.total_seconds(),
                              "end": cue.end.total_seconds(), "metrics": metrics, "reason": "asr_confidence"})
        if risks:
            result[path.name.removesuffix(".ja.asr.srt")] = risks
    return result


def legacy_flags_match(path, data, rows):
    """Older manifests lack a flags checksum. Verify against the signed local chunk outputs."""
    from translate_srt_omlx import chunk_cache_path, load_cached_chunk
    folder = path.parent / (path.stem + ".translate_chunks")
    if folder.is_symlink() or not folder.is_dir():
        return False
    recovered = {}
    for number, chunk in enumerate(data.get("chunks", []), 1):
        indexes = chunk.get("target_indexes")
        if (chunk.get("status") not in ("ok", "cached") or not isinstance(indexes, list) or not indexes
                or not all(type(i) is int for i in indexes) or not chunk.get("signature")):
            return False
        cache = chunk_cache_path(folder, chunk_no=number, start_i=indexes[0], end_i=indexes[-1])
        cached = None if cache.is_symlink() else load_cached_chunk(cache, chunk["signature"], indexes)
        if not cached:
            return False
        recovered.update({str(i): tags for i, tags in cached[1].items()})
    return recovered == rows


def translation_flags(path, ja_hash):
    manifest = path.with_name(path.name + ".translate_manifest.json")
    flags = path.with_name(path.name + ".flags.json")
    if not all(p.is_file() and not p.is_symlink() for p in (path, manifest, flags)):
        return {}
    data = read_json(manifest)
    if data.get("status") != "complete" or data.get("settings", {}).get("input_sha256") != ja_hash:
        return {}
    # The flags refer to the source cue. A later approved Chinese QC correction cannot
    # invalidate its audio evidence or recursively trigger another translation.
    if "flags_sha256" in data and data["flags_sha256"] != file_digest(flags):
        return {}
    try:
        rows = read_json(flags)
        if not isinstance(rows, dict) or not any(rows.values()):
            return {}
        if "flags_sha256" not in data and not legacy_flags_match(path, data, rows):
            return {}
        return rows
    except (ValueError, TypeError, AttributeError):
        return {}


ASR_PROBLEM = re.compile(
    r"(?:ASR|转写|识别|听写|日文原文)[^，。；,、\n]{0,8}(?:错误|有误|漏|幻觉|可疑|存疑|不确定|不清|异常|混淆)"
    r"|(?:误识别|漏识别|错听|误听|漏听|漏转写|疑似幻听|需复听|需要复听)"
    r"|(?:misheard|mistranscri\w*|ASR (?:error|uncertain|hallucination))", re.I)
ASR_NEGATED = re.compile(
    r"(?:不是|并非|没有|排除|无)\s*(?:ASR|误听|误识别)|(?:ASR|转写|识别)\s*(?:无误|正确|没问题)"
    r"|(?:无须|无需|不需|不用)要?复听", re.I)


def qc_request(issue):
    if "asr_uncertain" in issue:
        return issue["asr_uncertain"] is True
    problem = issue.get("problem", "")
    return bool(ASR_PROBLEM.search(problem) and not ASR_NEGATED.search(problem))


def feedback_plan(root, phase, files, base, translation_sha=None):
    """Only the planner's verified full QC report may initiate a post-QC pass."""
    if phase not in ("translation", "qc"):
        raise ValueError("Unknown ASR feedback stage")
    key = {"phase": phase, "primary": base["sha256"], "targets": {}}
    if phase == "qc":
        path = root / "qc_report.json"
        marker = read_json(root / "qc_report.json.status.json")
        if marker.get("status") != "complete" or marker.get("sha256") != file_digest(path):
            raise ValueError("QC changed before secondary recognition")
        key.update(qc=marker["sha256"], translation=translation_sha)
        report = read_json(path)
    else:
        zh = Path(project_paths(root).get("zh_srt_dir") or root / "srt_work")
    for file in files:
        stem = file.name.removesuffix(".ja.asr.srt")
        if phase == "translation":
            flags = translation_flags(zh / (stem + ".zh.srt"), base["inputs"]["ja"][file.name])
            if not flags:
                continue
        else:
            indexes = {row["i"] for row in report[file.name] if type(row.get("i")) is int and qc_request(row)}
            if not indexes:
                continue
        for cue in checked_srt(file):
            if phase == "translation":
                tags = flags.get(str(cue.index), [])
                if not isinstance(tags, list):
                    continue
                reasons = sorted("translation_" + tag for tag in ("asr_uncertain", "possible_noise", "speaker_ambiguous")
                                 if tag in tags)
            else:
                reasons = ["qc_asr_uncertain"] if cue.index in indexes else []
            if reasons:
                key["targets"].setdefault(stem, []).append({
                    "index": cue.index, "start": cue.start.total_seconds(),
                    "end": cue.end.total_seconds(), "reasons": reasons})
    return key if key["targets"] else None


def verified_feedback(root, plan):
    if not plan:
        return None
    path = root / "composite_asr" / (plan["phase"] + ".json")
    if not path.is_file() or path.is_symlink():
        return None
    try:
        data = read_json(path)
        if (data["inputs"] == plan and set(data["tracks"]) == set(plan["targets"])
                and data["sha256"] == digest([plan, data["tracks"]])):
            return data
    except (KeyError, TypeError, ValueError):
        pass
    return None
