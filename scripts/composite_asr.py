"""Opt-in, local secondary recognition. Never edit the main ASR or mark a new line as accepted."""
from __future__ import annotations

import json
import math
import urllib.error
import os
import subprocess
import tempfile
import unicodedata
import urllib.request
import wave
from pathlib import Path
from struct import iter_unpack, pack

import detect_channel_activity as activity
from asr_feedback import feedback_plan, primary_diagnostics, verified_feedback
from chat_provider import open_request
from media_inputs import local_url, run_ffmpeg_pcm
import omlx_switch
from subtitle_io import checked_srt
from track_scope import check_subtitles
from workflow_io import digest, file_digest, read_json, write_json

VERSION = 2
CLIP_VERSION = 1
BACKENDS = ("local-asr-api", "python-whisper", "mlx_whisper", "faster-whisper")


def validate_config(profile):
    cfg = profile["composite_asr"]
    if not isinstance(cfg, dict) or cfg.get("backend") not in BACKENDS:
        raise ValueError("Choose a supported secondary ASR backend")
    model, url, seconds = cfg.get("model"), cfg.get("base_url"), cfg.get("max_seconds")
    if not isinstance(model, str) or not model.strip() or type(seconds) is not int or not 1 <= seconds <= 3600:
        raise ValueError("Secondary ASR requires a model and 1–3600 seconds per track")
    if not isinstance(url, str) or (not local_url(url) if cfg["backend"] == "local-asr-api" else bool(url)):
        raise ValueError("Secondary audio API must be loopback. Native backends take no URL.")
    primary = profile["stages"]["asr"]
    if (primary.get("backend") != "reuse_existing" and not primary.get("reuse_existing")
            and model.casefold() == str(primary.get("model", "")).casefold()):
        raise ValueError("Choose a different secondary ASR model")
    if not profile.get("source_root") or any(not t.get("asr_input") for t in profile.get("tracks", [])):
        raise ValueError("Composite ASR needs a confirmed audio inventory even when reusing subtitles")


def source_path(profile, track):
    source = Path(profile["source_root"]).resolve()
    path = (source / track["asr_input"]).resolve()
    if not path.is_relative_to(source) or not path.is_file():
        raise ValueError("Missing or out-of-scope composite ASR input")
    return path


def identity(profile, files, evidence, *, fast=False, audio_digest=file_digest):
    tracks = profile["tracks"]
    check_subtitles(profile, files)
    if {f.name for f in files} != {t["stem"] + ".ja.asr.srt" for t in tracks}:
        raise ValueError("Composite ASR requires all confirmed tracks")
    values = {"version": VERSION, "config": profile["composite_asr"],
              "tracks": tracks, "primary": profile["stages"]["asr"],
              "preparation": profile["asr_audio_preparation"]["wav_only_strategy"],
              "ja": {f.name: file_digest(f) for f in files}, "evidence": digest(evidence)}
    values["confidence"] = primary_diagnostics(files, values["ja"], profile)
    if not fast:
        values["audio"] = {t["stem"]: audio_digest(source_path(profile, t)) for t in tracks}
    return values


def verified(root, profile, files, evidence, *, fast=False, audio_digest=file_digest):
    key = identity(profile, files, evidence, fast=fast, audio_digest=audio_digest)
    return verified_primary(root, key)


def verified_primary(root, key):
    path = root / "composite_asr" / "report.json"
    if not path.is_file():
        return None
    data = read_json(path)
    if data.get("sha256") != digest([data.get("inputs"), data.get("tracks")]):
        return None
    if all(data["inputs"].get(k) == v for k, v in key.items()):
        return data
    return None


def text_key(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def subtle_activity(frames, stats, correlations):
    """Collect sustained low-level gaps and simultaneous independent stereo signals."""
    floor = max(-66, stats["noise_floor_db"] + 10)
    start = None
    tag = None
    for i, frame in enumerate(frames):
        current = None
        if frame.max_db >= floor and not frame.active and frame.asr_state != "strong":
            current = "quiet_gap"
        elif (frame.asr_state == "strong" and correlations is not None and frame.active
              and min(frame.left_db, frame.right_db) >= floor and correlations[i] <= .6):
            current = "stereo_overlap"
        if current != tag:
            if tag and frames[i-1].end - start >= 1:
                yield start, frames[i-1].end, {tag}, True
            tag, start = current, frame.start
    if tag and frames[-1].end - start >= 1:
        yield start, frames[-1].end, {tag}, True


def windows(frames, intervals, evidence, duration, correlations=None):
    classified, stats = activity.classify_frames(frames, intervals=intervals, threshold_db=None,
                                                diff_db=6, noise_margin_db=10)
    reasons = list(subtle_activity(classified, stats, correlations))
    for c in activity.merge_active_frames(classified, merge_gap=.75, min_duration=1):
        if c["confidence"] == "low":
            continue
        tags = set(c["reasons"]) & {"main_asr_gap", "weak_main_asr_coverage", "left_dominant", "right_dominant"}
        reasons.append((c["start_seconds"], c["end_seconds"], tags, c["confidence"] == "high"))
    for row in evidence:
        reasons.append((row["start"], row["end"], {row["reason"]}, row["reason"] != "channel_activity_only"))
    for i in range(2, len(intervals)):
        seq = intervals[i-2:i+1]
        key = text_key(seq[0]["text"])
        if len(key) >= 4 and all(text_key(x["text"]) == key for x in seq) and seq[-1]["end"]-seq[0]["start"] <= 20:
            reasons.append((seq[0]["start"], seq[-1]["end"], {"repeat"}, True))
    return merge_candidates(reasons, duration)


def merge_candidates(reasons, duration):
    merged = []
    for start, end, tags, strong in sorted(reasons, key=lambda item: item[:2]):
        start, end = max(0., start), min(duration, end)
        if end <= start:
            continue
        # A long background signal must not inherit a short, high-priority cue's
        # priority and use up the budget before reaching the cue itself.
        if (merged and start < merged[-1]["end"] and merged[-1]["strong"] == strong
                and (merged[-1]["tags"] == tags or max(merged[-1]["end"], end) - merged[-1]["start"] <= 20)):
            last = merged[-1]
            last["end"] = max(last["end"], end)
            last["tags"].update(tags)
        else:
            merged.append(dict(start=start, end=end, tags=tags, strong=strong))
    result = []
    for group in merged:
        start, tags = group["start"], group["tags"]
        while start < group["end"]:
            end = min(start+20, group["end"])
            priority = (0 if tags & {"script_mismatch", "unmatched_overlap", "repeat", "asr_confidence"}
                        or any(tag.startswith(("translation_", "qc_")) for tag in tags)
                        else 2 if tags & {"quiet_gap", "stereo_overlap"} else 1)
            split = tags & {"left_dominant", "right_dominant", "stereo_overlap", "translation_speaker_ambiguous"}
            check = priority == 0 or (group["strong"] and bool(tags & {
                "main_asr_gap", "weak_main_asr_coverage", "quiet_gap", "stereo_overlap"}))
            result.append(dict(start=start, end=end, clip_start=max(0., start-.25), clip_end=min(duration, end+.25),
                               reasons=sorted(tags), priority=priority,
                               channels=["left", "right"] if split else ["mix"],
                               decision="pending" if check else "listen_only"))
            start = end
    return sorted(result, key=lambda w: (w["priority"], w["start"]))


def recognize_api(path, cfg):
    from transcribe_openai_audio import multipart_body
    body, boundary = multipart_body({"language": "ja", "model": cfg["model"], "response_format": "json"},
                                    "file", path)
    headers = {"Content-Type": "multipart/form-data; boundary=" + boundary}
    key = os.getenv("SECONDARY_ASR_API_KEY")
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(cfg["base_url"] + "/audio/transcriptions", data=body, headers=headers)
    try:
        with open_request(req, 180) as response:
            data = json.load(response)
    except urllib.error.HTTPError as exc:
        exc.close()
        raise RuntimeError(f"Secondary ASR API returned HTTP {exc.code}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("text"), str):
        raise ValueError("Expected text from secondary ASR")
    return data["text"]


class Recognizer:
    """Lazy optional imports keep all existing platforms and default installs independent."""
    def __init__(self, cfg, prepare=None):
        self.cfg = cfg
        self.prepare = prepare
        self.loaded = None
        self.used_api = False

    def __call__(self, path):
        backend, model = self.cfg["backend"], self.cfg["model"]
        if backend == "local-asr-api":
            if not self.used_api and self.prepare:
                self.prepare()
            self.used_api = True
            return recognize_api(path, self.cfg)
        if backend == "mlx_whisper":
            import mlx_whisper
            return mlx_whisper.transcribe(str(path), path_or_hf_repo=model, language="ja",
                                          condition_on_previous_text=False, verbose=False)["text"]
        if backend == "faster-whisper":
            if self.loaded is None:
                from faster_whisper import WhisperModel
                self.loaded = WhisperModel(model, device="auto")
            segments, _ = self.loaded.transcribe(str(path), language="ja", condition_on_previous_text=False)
            return "".join(row.text for row in segments)
        if self.loaded is None:
            import whisper
            from shared_asr_env import shared_asr_root
            self.loaded = whisper.load_model(model, download_root=str(shared_asr_root() / "whisper-cache"))
        return self.loaded.transcribe(str(path), language="ja", condition_on_previous_text=False, verbose=False)["text"]


def secondary_text(folder, work, pcm, window, channel, model, source_hash):
    with wave.open(str(pcm), "rb") as audio:
        rate = audio.getframerate()
        begin, end = (round(rate * window[k]) for k in ("clip_start", "clip_end"))
        audio.setpos(begin)
        raw = audio.readframes(end-begin)
    if channel == "mix":
        mono = b"".join(pack("<h", (a+b)//2) for a,b in iter_unpack("<hh", raw))
    else:
        pos = 0 if channel == "left" else 1
        mono = b"".join(pack("<h", frame[pos]) for frame in iter_unpack("<hh", raw))
    clip = work / "candidate.wav"
    with wave.open(str(clip), "wb") as out:
        out.setparams((1, 2, rate, 0, "NONE", ""))
        out.writeframes(mono)
    key = digest([CLIP_VERSION, model.cfg, source_hash, begin, end, channel, file_digest(clip)])
    path = folder / "cache" / (key + ".json")
    if path.is_file():
        saved = read_json(path)
        if saved.get("sha256") == digest([key, saved.get("text")]) and isinstance(saved.get("text"), str):
            return saved["text"]
    text = model(clip)
    if not isinstance(text, str):
        raise ValueError("Expected text from secondary ASR")
    text = text.strip()
    write_json(path, {"text": text, "sha256": digest([key, text])})
    return text


def previous_result(prior, item):
    """An already recognized interval can answer a new question without a model switch."""
    for old in prior:
        if (old.get("secondary") and old["start"] <= item["start"] and old["end"] >= item["end"]
                and (old["channels"] == item["channels"] or len(old["channels"]) == 2)):
            return old
    return None


def analyze(folder, work, pcm, ja, evidence, model, source_hash, *, targets=None, prior=(), spent=0,
            duration=None, decode=None):
    if targets is None:
        correlations = []
        frames, duration = activity.read_pcm_frames(pcm, frame_seconds=.5, correlations=correlations)
        candidates = windows(frames, activity.asr_intervals(ja), evidence, duration, correlations)
    else:
        if duration is None:
            with wave.open(str(pcm), "rb") as audio:
                duration = audio.getnframes() / audio.getframerate()
        candidates = merge_candidates([(t["start"], t["end"], set(t["reasons"]), True)
                                       for t in targets], duration)
        for row in targets:
            if row["start"] >= duration:
                candidates.append(dict(start=row["start"], end=row["end"], reasons=row["reasons"],
                                       channels=[], decision="listen_only"))
    cues = checked_srt(ja)
    used = 0
    for item in candidates:
        start, end = item["start"], item["end"]
        subset = [c for c in cues if c.start.total_seconds() < end and c.end.total_seconds() > start]
        item.update(indexes=[c.index for c in subset], primary=" ".join(c.content for c in subset))
        metrics = {str(r["index"]): r["metrics"] for r in evidence
                   if "metrics" in r and r["index"] in item["indexes"]}
        if metrics:
            item["metrics"] = metrics
        if item["decision"] == "listen_only":
            continue
        old = previous_result(prior, item)
        if old:
            item.update(secondary=old["secondary"], channels=old["channels"],
                        decision="unclear" if old["decision"] == "unclear" else "review",
                        reused_interval=[old["start"], old["end"]])
            continue
        cost = (item["clip_end"]-item["clip_start"]) * len(item["channels"])
        if round(cost + used + spent, 6) > model.cfg["max_seconds"]:
            item["decision"] = "over_budget"
            continue
        if decode and not pcm.exists():
            decode()
        item["secondary"] = {side: secondary_text(folder, work, pcm, item, side, model, source_hash)
                             for side in item["channels"]}
        used += cost
        outputs = {text_key(v) for v in item["secondary"].values()} - {""}
        original = text_key(item["primary"])
        if not outputs:
            item["decision"] = "unclear"
        elif not original:
            item["decision"] = "possible_omission"
        elif outputs == {original} and item["priority"] == 1 and len(item["channels"]) == 1:
            item["decision"] = "agreement"
        else:
            item["decision"] = "review"
    return {"duration": duration, "seconds": round(used, 6),
            "windows": sorted(candidates, key=lambda row: row["start"])}


def decode_track(profile, track, audio, pcm):
    from prepare_asr_audio_cache import normalize_audio
    preparation = profile["asr_audio_preparation"]
    if (preparation["wav_only_choice_required"] and track["extension"] in {".wav", ".wave"}
            and preparation["wav_only_strategy"] == "mp3_cache"):
        compressed = pcm.with_name("source.mp3")
        if normalize_audio(audio, compressed, force=True, output_format="mp3") != "created":
            raise RuntimeError("ffmpeg unavailable")
        audio = compressed
    run_ffmpeg_pcm(audio, pcm)


def prepare_secondary(root, profile, timeout):
    """Only manage a known previous model on the same confirmed loopback oMLX service."""
    from prepare_model_stage import request_json
    target = profile["composite_asr"]
    previous = omlx_switch.last_stage(root, profile, target["base_url"])
    if not previous or previous == "composite_asr":
        return
    old = omlx_switch.stage_config(profile, previous)
    base = target["base_url"].rstrip("/")
    if old.get("base_url", "").rstrip("/") != base or not base.endswith("/v1"):
        return
    key = os.getenv("SECONDARY_ASR_API_KEY", "")
    try:
        listing = request_json(base + "/models", api_key=key, timeout=min(timeout, 20))
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 405):
            exc.close()
            return
        raise
    if omlx_switch.supported(target, listing):
        events = []
        omlx_switch.prepare(request_json, target, old, key, timeout, events)
        if "ready" in events:
            omlx_switch.remember(root, profile, "composite_asr")


def run(root, profile, files, *, phase="primary", expected=None, switch_timeout=120, manage=True):
    from check_preflight import validate
    from qc_evidence import listening_report
    from workflow_planner import AudioDigests
    errors = validate(profile, "all")
    if errors or not profile.get("composite_asr"):
        raise ValueError(", ".join(errors) or "Composite ASR was not confirmed")
    if not math.isfinite(switch_timeout) or switch_timeout <= 0:
        raise ValueError("Invalid model switch timeout")
    folder = root / "composite_asr"
    if folder.is_symlink() or (folder / "cache").is_symlink():
        raise ValueError("Unsafe composite ASR output directory")
    evidence = listening_report(root, files)
    audio_digest = AudioDigests(root)
    inputs = identity(profile, files, evidence, audio_digest=audio_digest)
    key, output, history = inputs, "report.json", []
    if phase != "primary":
        base = verified_primary(root, inputs)
        if not base:
            raise ValueError("Primary listening evidence changed. Refresh status.")
        history.append(base)
        translation_plan = feedback_plan(root, "translation", files, base)
        key = translation_plan
        if phase == "qc":
            prior = verified_feedback(root, translation_plan)
            if translation_plan and not prior:
                raise ValueError("Translation feedback is incomplete")
            if prior:
                history.append(prior)
            translation_sha = prior["sha256"] if prior else None
            key = feedback_plan(root, phase, files, base, translation_sha)
        if phase not in ("translation", "qc") or not key or digest(key) != expected:
            raise ValueError("ASR feedback changed. Refresh status.")
        output = phase + ".json"
    prepare = (lambda: prepare_secondary(root, profile, switch_timeout)) if manage else None
    model = Recognizer(profile["composite_asr"], prepare)
    results = {}
    for track in profile["tracks"]:
        stem = track["stem"]
        if history and stem not in key["targets"]:
            continue
        audio = source_path(profile, track)
        ja = next(f for f in files if f.name == stem + ".ja.asr.srt")
        prior_tracks = [data["tracks"][stem] for data in history if stem in data["tracks"]]
        try:
            with tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                pcm = work / "stereo.wav"
                if not history:
                    decode_track(profile, track, audio, pcm)
                rows = evidence["tracks"].get(stem, {}).get("items", []) + inputs["confidence"].get(stem, [])
                results[stem] = analyze(folder, work, pcm, ja, rows, model, inputs["audio"][stem],
                                        targets=key["targets"][stem] if history else None,
                                        duration=prior_tracks[0]["duration"] if history else None,
                                        decode=lambda: decode_track(profile, track, audio, pcm),
                                        prior=[w for t in prior_tracks for w in t["windows"]],
                                        spent=sum(t["seconds"] for t in prior_tracks))
        except (ImportError, RuntimeError, subprocess.SubprocessError, OSError, KeyError) as exc:
            raise ValueError(f"Composite ASR failed for {stem}. Check ffmpeg and {model.cfg['backend']}: {exc}") from exc
    if identity(profile, files, listening_report(root, files), audio_digest=audio_digest) != inputs:
        raise ValueError("Composite ASR inputs changed during recognition")
    if history and (feedback_plan(root, "translation", files, base) != translation_plan
                    or (phase == "qc" and feedback_plan(root, phase, files, base, translation_sha) != key)):
        raise ValueError("Feedback changed during recognition")
    if model.used_api:
        omlx_switch.remember(root, profile, "composite_asr")
    write_json(folder / output, {"inputs": key, "tracks": results, "sha256": digest([key, results])})
