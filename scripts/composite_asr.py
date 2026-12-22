"""Opt-in, local secondary recognition. Never edit the main ASR or mark a new line as accepted."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unicodedata
import urllib.request
import wave
from pathlib import Path
from struct import iter_unpack, pack

import detect_channel_activity as activity
from chat_provider import NoRedirect
from media_inputs import local_url, run_ffmpeg_pcm
from omlx_switch import remember
from subtitle_io import checked_srt
from track_scope import check_subtitles
from workflow_io import digest, file_digest, read_json, write_json

VERSION = 1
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
    if not fast:
        values["audio"] = {t["stem"]: audio_digest(source_path(profile, t)) for t in tracks}
    return values


def verified(root, profile, files, evidence, *, fast=False, audio_digest=file_digest):
    path = root / "composite_asr" / "report.json"
    if not path.is_file():
        return None
    data = read_json(path)
    key = identity(profile, files, evidence, fast=fast, audio_digest=audio_digest)
    if data.get("sha256") != digest([data.get("inputs"), data.get("tracks")]):
        return None
    if all(data["inputs"].get(k) == v for k, v in key.items()):
        return data
    return None


def text_key(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def windows(frames, intervals, evidence, duration):
    classified, _ = activity.classify_frames(frames, intervals=intervals, threshold_db=None,
                                             diff_db=6, noise_margin_db=10)
    reasons = []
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
    merged = []
    for start, end, tags, strong in sorted(reasons, key=lambda item: item[:2]):
        start, end = max(0., start), min(duration, end)
        if end <= start:
            continue
        if merged and start <= merged[-1]["end"]:
            last = merged[-1]
            last["end"] = max(last["end"], end)
            last["tags"].update(tags)
            last["strong"] |= strong
        else:
            merged.append(dict(start=start, end=end, tags=tags, strong=strong))
    result = []
    for group in merged:
        start, tags = group["start"], group["tags"]
        while start < group["end"]:
            end = min(start+20, group["end"])
            # Loudness by itself never certifies speech. Only spend audio budget on corroborated signals.
            priority = 0 if tags & {"script_mismatch", "unmatched_overlap", "repeat"} else 1
            side = tags & {"left_dominant", "right_dominant"}
            check = priority == 0 or (group["strong"] and bool(tags & {"main_asr_gap", "weak_main_asr_coverage"}))
            result.append(dict(start=start, end=end, clip_start=max(0., start-.25), clip_end=min(duration, end+.25),
                               reasons=sorted(tags), priority=priority,
                               channels=["left", "right"] if side else ["mix"],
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
    opener = urllib.request.build_opener(NoRedirect(), urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=90) as response:
        return json.load(response)["text"]


class Recognizer:
    """Lazy optional imports keep all existing platforms and default installs independent."""
    def __init__(self, cfg):
        self.cfg = cfg
        self.loaded = None
        self.used_api = False

    def __call__(self, path):
        backend, model = self.cfg["backend"], self.cfg["model"]
        if backend == "local-asr-api":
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
    key = digest([VERSION, model.cfg, source_hash, begin, end, channel, file_digest(clip)])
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


def analyze(folder, work, pcm, ja, evidence, model, source_hash):
    frames, duration = activity.read_pcm_frames(pcm, frame_seconds=.5)
    intervals = activity.asr_intervals(ja)
    candidates = windows(frames, intervals, evidence, duration)
    cues = checked_srt(ja)
    spent = 0
    for item in candidates:
        start, end = item["start"], item["end"]
        subset = [c for c in cues if c.start.total_seconds() < end and c.end.total_seconds() > start]
        item.update(indexes=[c.index for c in subset], primary=" ".join(c.content for c in subset))
        if item["decision"] == "listen_only":
            continue
        cost = (item["clip_end"]-item["clip_start"]) * len(item["channels"])
        if cost + spent > model.cfg["max_seconds"]:
            item["decision"] = "over_budget"
            continue
        item["secondary"] = {side: secondary_text(folder, work, pcm, item, side, model, source_hash)
                             for side in item["channels"]}
        spent += cost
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
    return {"seconds": round(spent, 3), "windows": sorted(candidates, key=lambda row: row["start"])}


def run(root, profile, files):
    from check_preflight import validate
    from qc_evidence import listening_report
    from prepare_asr_audio_cache import normalize_audio
    errors = validate(profile, "all")
    if errors:
        raise ValueError(", ".join(errors))
    folder = root / "composite_asr"
    if folder.is_symlink() or (folder / "cache").is_symlink():
        raise ValueError("Unsafe composite ASR output directory")
    evidence = listening_report(root, files)
    inputs = identity(profile, files, evidence)
    model = Recognizer(profile["composite_asr"])
    results = {}
    for track in profile["tracks"]:
        stem = track["stem"]
        audio = source_path(profile, track)
        ja = next(f for f in files if f.name == stem + ".ja.asr.srt")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                if (profile["asr_audio_preparation"]["wav_only_choice_required"]
                        and track["extension"] in {".wav", ".wave"} and inputs["preparation"] == "mp3_cache"):
                    compressed = work / "source.mp3"
                    if normalize_audio(audio, compressed, force=True, output_format="mp3") != "created":
                        raise RuntimeError("ffmpeg unavailable")
                    audio = compressed
                pcm = work / "stereo.wav"
                run_ffmpeg_pcm(audio, pcm)
                rows = evidence["tracks"].get(stem, {}).get("items", [])
                results[stem] = analyze(folder, work, pcm, ja, rows, model, inputs["audio"][stem])
        except (ImportError, RuntimeError, subprocess.SubprocessError, OSError, KeyError) as exc:
            raise ValueError(f"Composite ASR failed for {stem}. Check ffmpeg and {model.cfg['backend']}: {exc}") from exc
    if identity(profile, files, listening_report(root, files)) != inputs:
        raise ValueError("Composite ASR inputs changed during recognition")
    if model.used_api:
        remember(root, profile, "composite_asr")
    write_json(folder / "report.json", {"inputs": inputs, "tracks": results, "sha256": digest([inputs, results])})
