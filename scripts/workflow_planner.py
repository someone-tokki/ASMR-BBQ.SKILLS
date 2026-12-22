"""Read-only workflow inspection shared by status, plan and resume."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from asr_resume import current_srt_hash, source_matches, srt_is_complete
from check_preflight import load_profile, validate
from export_final_subtitles import preview_delivery
from media_inputs import is_video, VIDEO_AUDIO_STREAM
from qc_evidence import listening_report, window_key
from subtitle_io import checked_srt
from subtitle_memory import memory_for
from track_scope import approved_stems, project_paths
from subtitle_prompts import TRANSLATE_PROMPT, TRANSLATE_VERSION
from validate_subtitles import check_final_dir, check_pairs, check_srt_paths
from workflow_io import digest, file_digest, read_json, visible_files, write_json
from workflow_policy import (approval_for, check_reports, checks_key, full_qc_report,
                             hashes, qc_dependencies, read_if, translation_key)


def audio_stamp(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def verified_audio_hash(path, stamp):
    value = file_digest(path)
    if audio_stamp(path) != stamp:
        raise ValueError(f"Source changed during verification: {path.name}")
    return value


cached_audio_hash = lru_cache(maxsize=512)(verified_audio_hash)


class AudioDigests:
    """Read-only on status. Only a locked resume persists verified metadata."""
    def __init__(self, root, *, fresh=False):
        self.path = root / ".audio_hashes.json"
        self.fresh = fresh
        self.records = {}
        if not fresh and self.path.is_file() and not self.path.is_symlink():
            try:
                data = read_json(self.path)
                if isinstance(data, dict):
                    self.records = data
            except ValueError:
                pass  # A damaged optimization must not bypass or block a real read.
        self.used = {}

    def __call__(self, source):
        path = source.resolve()
        key = str(path)
        stamp = audio_stamp(path)
        record = self.used.get(key, self.records.get(key))
        if not (isinstance(record, dict) and record.get("stamp") == list(stamp)
                and isinstance(record.get("sha256"), str)):
            read = verified_audio_hash if self.fresh else cached_audio_hash
            record = {"stamp": list(stamp), "sha256": read(path, stamp)}
        self.used[key] = record
        return record["sha256"]

    def save(self):
        if self.used and self.used != self.records:
            write_json(self.path, self.used)


def directories(root):
    cfg = project_paths(root)
    return (Path(cfg.get("asr_dir") or root / "asr"), Path(cfg.get("zh_srt_dir") or root / "srt_work"),
            Path(cfg.get("final_dir") or root.parent / "subtitles"))


def complete(files, expected, suffix):
    if not files:
        return "missing"
    if {p.name.removesuffix(suffix) for p in files} != expected or not all(map(srt_is_complete, files)):
        return "partial"
    return "complete"


def track_plan(root, state):
    """Compute display rows on demand. No writes, discovery or model probes."""
    if state["scope"] != "confirmed":
        return {}
    profile = load_profile(root)
    ja, zh, final = directories(root)
    stages = profile["stages"]
    reuse = stages["asr"].get("reuse_existing") or stages["asr"]["backend"] == "reuse_existing"
    formats = ("vtt", "srt") if profile["output_format"] == "both" else [profile["output_format"]]
    rows = []
    for track in profile["tracks"]:
        stem = track["stem"]
        src = ja / f"{stem}.ja.asr.srt"
        target = zh / f"{stem}.zh.srt"
        outputs = [final / f"{stem}.zh.{ext}" for ext in formats]
        row = {"stem": stem, "source": track.get("source", src.name),
               "asr_input": str(src) if reuse else track["asr_input"],
               "reason": "reuse_existing" if reuse else track["source_reason"],
               "asr": str(src), "translation": str(target), "outputs": list(map(str, outputs)),
               "missing": [p.name for p in [src, target, *outputs] if not p.is_file() or not p.stat().st_size]}
        if not reuse and track["extension"] in {".wav", ".wave"}:
            row["wav_strategy"] = profile["asr_audio_preparation"]["wav_only_strategy"]
        if not reuse and is_video(Path(track["asr_input"])):
            row["video_stream"] = VIDEO_AUDIO_STREAM
        rows.append(row)
    plan = {"stages": stages, "tracks": rows}
    if profile.get("composite_asr"):
        plan["composite_asr"] = profile["composite_asr"]
    return plan


def inspect_project(root, *, fast=False, audio_digest=None):
    state = {"project": root.parent.name, "scope": "missing", "asr": "missing", "translation": "missing",
             "validation": "missing", "qc": "missing", "export": "missing", "learning": "missing",
             "next": "init" if not (root / "project_config.json").exists() else "run --interactive"}
    if not (root / "run_profile.json").is_file():
        return state
    profile = load_profile(root)
    errors = validate(profile, "all")
    if errors or not profile.get("tracks"):
        state.update(scope="invalid", errors=errors or ["Reconfirm the track inventory"], next="prepare_run_profile.py")
        return state
    state["scope"] = "confirmed"
    ja, zh, final = directories(root)
    ja_files, zh_files = visible_files(ja, "*.ja.asr.srt"), visible_files(zh, "*.zh.srt")
    stems = approved_stems(profile)
    state["asr"] = complete(ja_files, stems, ".ja.asr.srt")
    if ja_files and check_srt_paths(ja_files):
        state.update(validation="errors", next="Inspect ASR timing with repair_asr_timestamps.py")
        return state
    state["translation"] = complete(zh_files, stems, ".zh.srt")
    state["learning"] = read_if(root / "learning_choice.json").get("choice", "missing")
    if state["learning"] == "missing" and (root / "learning/work_record.md").is_file():
        state["learning"] = "project-only"
    if any(p.name.removesuffix(".ja.asr.srt") not in stems for p in ja_files) or any(
            p.name.removesuffix(".zh.srt") not in stems for p in zh_files):
        state["next"] = "Separate out-of-scope files from the working directories"
        return state
    asr = profile["stages"]["asr"]
    reuse = asr.get("reuse_existing") or asr["backend"] == "reuse_existing"
    if state["asr"] != "complete":
        state["next"] = "Supply missing confirmed ASR files" if reuse else "asr"
        return state
    if not fast and audio_digest is None:
        audio_digest = AudioDigests(root)
    if not reuse:
        entries = read_if(ja / "asr_manifest.json").get("entries", {})
        state["join_review"] = []
        for track in profile["tracks"]:
            path = ja / (track["stem"] + ".ja.asr.srt")
            entry = entries.get(str(path.resolve()), {})
            source = Path(profile["source_root"]) / track["asr_input"]
            for cue in entry.get("join_review", []):
                state["join_review"].append({"track": track["stem"], "start": cue["start"], "end": cue["end"]})
            if current_srt_hash(entry) != file_digest(path):
                state.update(asr="edited", affected_tracks=[track["stem"]],
                             next="Review edited ASR with accept-asr --track <stem> --reason <reason>"
                                  if entry.get("srt_sha256") else "Review unverified ASR and confirm reuse_existing")
                return state
            if not source_matches(entry, source, asr, None if fast else audio_digest):
                state.update(asr="stale", next="asr")
                return state
    journal = root / ".qc_applying.json"
    if journal.exists():
        state.update(next="apply", reason="interrupted_apply", qc="recovering")
        return state
    listening = None
    if profile.get("composite_asr"):
        listening = listening_report(root, ja_files, profile, fast=fast, audio_digest=audio_digest)
        state["composite_asr"] = listening["composite_asr"]
        if state["composite_asr"]["status"] != "complete":
            state["next"] = "composite-asr"
            return state
    unverified, outdated = [], []
    target = profile["stages"]["translate"]
    memory = memory_for(root, target)
    for p in zh_files:
        manifest = read_if(Path(str(p) + ".translate_manifest.json"))
        stem = p.name.removesuffix(".zh.srt")
        src = ja / (stem + ".ja.asr.srt")
        if not manifest:
            if p.stat().st_size:
                unverified.append(p)
            continue
        settings = manifest.get("settings", {})
        stale = (settings.get("input_sha256") != file_digest(src)
                 or settings.get("model") != target.get("model")
                 or settings.get("base_url") != target.get("base_url", "").rstrip("/")
                 or manifest.get("backend") != target["backend"]
                 or manifest.get("preset") != profile.get("chunk_preset")
                 or manifest.get("prompt_version") != TRANSLATE_VERSION
                 or settings.get("prompt") != digest(TRANSLATE_PROMPT)
                 or settings.get("flash") != target.get("flash")
                 or manifest.get("memory") != memory.signature("\n".join(c.content for c in checked_srt(src)), stem))
        if stale:
            if file_digest(p) != manifest.get("output_sha256"):
                unverified.append(p)
            else:
                outdated.append(stem)
    if unverified:
        approval = approval_for(profile, ja_files, unverified, memory)
        if read_if(root / "imported_translation.json").get("approval") != approval:
            state.update(translation="unverified", next="confirm-translation", approval=approval,
                         files=[p.name for p in unverified])
            return state
        state["imported"] = [p.name for p in unverified]
    if outdated or state["translation"] != "complete":
        if outdated:
            state.update(translation="stale", reason="translation_inputs_changed")
        state["affected_tracks"] = sorted(set(outdated) | {
            name for name in stems if not srt_is_complete(zh / (name + ".zh.srt"))})
        state["next"] = "translate"
        if target["backend"] == "mcp":
            state["manual_tool"] = target["tool"]
        return state
    issues = check_pairs(ja, zh)
    if any(i.level == "error" for i in issues):
        state.update(validation="errors", next="Repair JA/ZH alignment")
        return state
    pending = state.get("composite_asr", {}).get("translation_pending")
    if pending:
        state.update(next="translation-asr", feedback_key=pending)
        return state
    inputs = hashes(ja_files + zh_files)
    listening = listening or listening_report(root, ja_files)
    state.update(listening_count=listening["count"], stale_evidence=listening["stale"])
    token = checks_key(inputs, listening)
    state["checks_token"] = token
    checks = read_if(root / "checks.json")
    reports = check_reports(root)
    if checks.get("token") != token or not reports or checks.get("reports") != reports:
        state.update(next="validate", reason="checks_missing_or_changed")
        return state
    state["validation"] = "warnings" if issues or listening["count"] or listening["stale"] or any(read_if(root / name) for name in (
        "risk_report.json", "readability_report.json")) else "clean"
    stage = profile["stages"]["qc"]
    disabled = stage.get("tier") == "off" or stage.get("backend") in {"off", "none"}
    dependency = (digest(["qc-disabled", stage]) if disabled else
                  qc_dependencies(root, profile, ja_files, zh_files, listening=listening))
    state["qc_key"] = dependency
    if disabled:
        state["qc"] = "disabled"
    elif stage.get("tier") == "deep":
        state["next"] = "A deep-only pass covers selected risks. Confirm a full QC tier before delivery"
        return state
    else:
        action = qc_action(root, stage, inputs, dependency)
        state.update(action)
        if profile.get("composite_asr") and action.get("next") != "qc":
            # QC output can request evidence for review. Never feed that output
            # into the checks or QC dependency that produced the same report.
            from asr_feedback import feedback_plan, verified_feedback
            summary = dict(state["composite_asr"])
            plan = feedback_plan(root, "qc", ja_files, summary, summary.get("translation_sha256"))
            feedback = verified_feedback(root, plan)
            if plan and not feedback:
                state.update(next="qc-asr", feedback_key=digest(plan))
                return state
            if feedback:
                tracks = feedback["tracks"].values()
                queued = {(stem, window_key(item)) for stem, track in listening["tracks"].items()
                          for item in track["items"] if item["reason"] == "composite_asr"}
                count = sum((stem, window_key(w)) not in queued for stem, track in feedback["tracks"].items()
                            for w in track["windows"])
                summary.update(qc_report="composite_asr/qc.json", qc_sha256=feedback["sha256"],
                               review_windows=summary["review_windows"] + count,
                               secondary_seconds=round(summary["secondary_seconds"] + sum(t["seconds"] for t in tracks), 3))
                state.update(composite_asr=summary, listening_count=state["listening_count"] + count)
        if action.get("next") == "qc" and stage["backend"] == "mcp":
            state["manual_tool"] = stage["tool"]
        if state["qc"] != "complete":
            return state
    delivery = read_if(root / "export_report.json")
    state["token"] = digest([token, dependency, profile["output_format"], state.get("receipt"),
                             translation_key(profile), str(final.resolve())])
    if delivery.get("token") != state["token"] or check_final_dir(
            final, expected={p.name.removesuffix(".zh.srt"): p for p in zh_files}, output_format=profile["output_format"]):
        try:
            state["delivery_plan"] = preview_delivery(zh_files, zh, final, profile["output_format"])
            state["next"] = "export"
        except ValueError as exc:
            state.update(next=str(exc), reason="delivery_conflict", export="conflict")
    else:
        state["export"] = "complete"
        choice = read_if(root / "learning_choice.json")
        if choice.get("delivery") != state["token"] or not (root / "learning/work_record.md").is_file():
            state.update(learning="missing", next="learning")
        else:
            state["next"] = "done"
    return state


def qc_action(root, stage, inputs, dependency):
    report = root / "qc_report.json"
    review = root / "qc_review_items.json"
    marker = read_if(root / "qc_report.json.status.json")
    receipt = read_if(root / "qc_applied.json")
    if (receipt.get("proof") and receipt.get("inputs") == inputs and receipt.get("dependency") == dependency
            and receipt.get("proof") == proof(root) and marker.get("status") == "complete"):
        manual = read_json(root / "qc_manual_review.json")
        return dict(qc="complete", receipt=digest(receipt), deferred_count=len(manual),
                    manual_review="qc_manual_review.json" if manual else None)
    if not full_qc_report(root, stage, marker, report, inputs, dependency):
        return dict(next="qc", reason="qc_missing_or_changed", prior_review=review.is_file())
    if not review.exists():
        return dict(next="review", qc="review")
    decisions = read_json(review)
    if any(item.get("decision") not in {"accept", "defer", "reject"} for item in decisions):
        return dict(next="Review qc_review_items.json before resuming", qc="review")
    return dict(next="apply", qc="review", candidates=len(decisions))


def proof(root):
    paths = [root / name for name in ("qc_report.json", "qc_report.json.status.json",
                                      "qc_review_items.json", "qc_closure_report.json", "qc_manual_review.json")]
    if read_if(root / "qc_report.json.status.json").get("tier") != "mcp":
        paths.append(root / "qc_report_chunks/manifest.json")
    if (root / "qc_review_items.json").is_file() and any(
            row.get("asr_feedback_sha256") for row in read_json(root / "qc_review_items.json")):
        paths.append(root / "composite_asr/qc.json")
    return hashes(paths) if all(p.is_file() for p in paths) else {}


def status(root, *, fast=False, audio_digest=None):
    state = inspect_project(root, fast=fast, audio_digest=audio_digest)
    next_step = state["next"]
    known = {"init", "asr", "composite-asr", "translation-asr", "qc-asr", "translate", "validate", "confirm-translation", "qc", "review",
             "apply", "export", "learning", "done"}
    action = next_step if next_step in known else "blocked"
    state.update(action=action, requires_confirmation=action in {
        "init", "blocked", "confirm-translation", "export", "learning"} or bool(state.get("prior_review"))
                 or bool(state.get("manual_tool"))
                 or (action == "apply" and state.get("candidates") != 0))
    state.setdefault("reason", next_step if action == "blocked" else action)
    if fast:
        state["audio_verification"] = "skipped_summary_only"
    return state
