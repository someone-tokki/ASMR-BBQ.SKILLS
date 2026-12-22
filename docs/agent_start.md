# Starting a subtitle project

For a new work:

1. Resolve project context before creating any output files:

```bash
python scripts/resolve_project_context.py "/path/to/source_or_audio_root" --mkdir --json
```

Use the returned `work_id`, `project_root`, `source_project_dir`, and `final_subtitle_dir` as `WORK_ID`, `PROJECT_ROOT`, `SOURCE_PROJECT_DIR`, and `FINAL_SUBTITLE_DIR`. This script scans file paths and parent folder names for `RJxxxx`; a source folder named `RJxxxx` is enough to identify the work. By default, `PROJECT_ROOT` is `$SOURCE_PROJECT_DIR/subtitle_project/` and `FINAL_SUBTITLE_DIR` is `$SOURCE_PROJECT_DIR/subtitles/`. If no RJ exists, use the script's fallback work ID or ask the user.

2. Identify audio directories, script availability, existing `.ja.asr.srt`, existing `.zh.srt`/`.zh.vtt`, promo/trial/DLC/EX/bonus audio, desired output format, and the route from `docs/task_routing.md`.
   - Run `scripts/scan_audio_scope.py "$SOURCE_PROJECT_DIR" --json-out "$PROJECT_ROOT/audio_scope_report.json"`, but do not ask for scope yet. Keep the folder list for the single consolidated preflight questionnaire after all read-only scans finish. Translation scope is not confirmed until it is written to `$PROJECT_ROOT/run_profile.json`.
   - If `WORK_ID` contains an RJ ID and network access is available/approved, fetch DLsite metadata with `scripts/fetch_dlsite_work_info.py` and save it as `$PROJECT_ROOT/dlsite_work_info.json`.
   - Treat DLsite title, circle, tags, and description as low-strength context, not as a transcript or proof against ASR/script evidence.
   - Before new ASR, scan audio variants with `scripts/select_asr_audio_source.py`. Translation scope and ASR input are separate decisions: selecting a WAV folder for subtitle coverage does not select WAV as the ASR source. User-selected ASR audio always wins. Otherwise, use a no-SE track by default only when its normalized track name and duration both match regular audio within the report's 2% tolerance and `requires_review=false`. For every remaining selected WAV track, `scripts/resolve_wav_only_asr_tracks.py` must first look across all work directories for a same-track, duration-matched, non-preview native MP3. If `ffprobe` is unavailable, it may use an exact normalized track-name match only when the MP3 is neither preview-like nor suspiciously small, and must label that fallback in the report. Use the selected MP3 automatically and keep final subtitle names mapped to the selected work track. Ask about WAV conversion only when no such safe native MP3 exists; never ask merely because the selected delivery folder is WAV.
3. Default translation and QC model calls to an existing local OpenAI-compatible service port:
   - oMLX/common local server: `http://127.0.0.1:8000/v1`
   - LM Studio: `http://127.0.0.1:1234/v1`
   - Ollama: `http://127.0.0.1:11434/v1`
   For bulk translation, prefer a non-reasoning instruct/chat model such as `Qwen2.5-32B-Instruct-GGUF-Q4_K_M` or another verified fast Japanese/Chinese model. Qwen3.x reasoning models may spend hidden thinking tokens even when visible `<think>` output is absent; use them for bulk translation only after behavior probing confirms low latency, stable JSON, and no blank responses.
   - If any registered MCP exposes an appropriate subtitle translation/QC tool and the user selects it, use that tool instead of exposing a cloud key or reproducing its prompts in the agent. This is an explicit invocation route, not a replacement for preflight or for recording the selected provider/model.
4. Create or update `$PROJECT_ROOT/project_config.json` with `scripts/manage_project_config.py`, then create or update `$PROJECT_ROOT/model_profile.json` with `scripts/manage_model_profile.py` when the user wants per-stage model choices.
5. Use `--asr-backend auto` unless the user explicitly chooses `local-asr-api`, `python-whisper`, `mlx_whisper`, `external`, or another ASR backend. In auto mode, new ASR probes local platform API ports for `/audio/transcriptions` first, then configured `local-asr-api`, then the packaged Python Whisper route, then the controlled Python Whisper setup route.
6. Use `--translate-backend auto` unless the user explicitly chooses `ollama`, `omlx`, `lmstudio`, `mcp`, or another backend. Offer `mcp` only when a suitable tool is actually available to the current agent.
7. Run environment detection before ASR, translation, or QC. This is part of the read-only discovery phase and must finish before asking the user any preflight question:

```bash
python scripts/check_environment.py \
  --config "$PROJECT_ROOT/project_config.json" \
  --json-out "$PROJECT_ROOT/env_report.json"
```

If lightweight Python packages are missing, preview the install plan with:

```bash
python scripts/check_environment.py --dry-run-install --skip-api
```

When the user allows dependency changes, install missing Python packages into the active interpreter with:

```bash
python scripts/check_environment.py --install-missing-python --skip-api
```

Resolve `FAIL` items before production runs. `WARN` items may be acceptable if the chosen route has a fallback. If `*.ja.asr.srt` files already exist, missing local ASR backends such as `mlx_whisper` should not block translation, QC, or validation. Use `--require-asr` only when this run must create new ASR.

Before running new ASR, resolve the ASR route:

```bash
python scripts/resolve_asr_route.py \
  --config "$PROJECT_ROOT/project_config.json" \
  --require-new-asr \
  --json-out "$PROJECT_ROOT/asr_route_report.json"
```

If this command reports `setup_python_whisper_required`, use the packaged setup script after user approval:

```bash
python scripts/setup_whisper_backend.py \
  --install-package \
  --download-model \
  --model "$ASR_MODEL" \
  --json-out "$PROJECT_ROOT/whisper_setup_report.json"
```

`setup_whisper_backend.py` uses a shared user ASR environment by default: `${ASMR_SUBTITLE_ASR_DIR:-~/ASMR-Subtitle-Translator/asr}/openai-whisper-venv`. Do not install openai-whisper into each agent's active Python interpreter unless the user explicitly passes `--no-shared`. Different Codex/Claude/agent installations on the same machine should reuse this shared venv and shared Whisper model cache.

If the route decision is `run_local_platform_asr_api` or `run_local_asr_api`, run `scripts/transcribe_openai_audio.py` against the reported `ASR_BASE_URL`. If the route decision is `run_python_whisper`, run `scripts/transcribe_whisper.py`.

ASR dependency rule: `--install-missing-python` is only for lightweight workflow packages listed in `scripts/requirements.txt` (currently `tqdm>=4.66,<5`). Use `setup_whisper_backend.py` for Python Whisper package/model setup. The default target is the shared user ASR venv, not the current agent interpreter. Do not use ad hoc pip/model-download commands for ASR backends outside the packaged setup route.

ASR resume checks the input signature and the subtitle hash in `asr_manifest.json`. Review a repaired track with the user before recording the new hash with `accept-asr`. Keep the edit reason and original ASR evidence. Replacing a human edit requires explicit approval and `--overwrite-edited` to create a backup.

ASR optimization rule: improve ASR cautiously and only when the selected backend/tool supports the option. Prefer user-selected audio first; otherwise prefer no-SE audio only when normalized track name and duration mapping are clear. If no-SE MP3 and WAV versions are both available for the same matched track, use MP3 first for speed, but fall back to WAV or ask for review when the MP3 looks cropped, preview-only, unusually tiny, or otherwise suspicious. After the user’s consolidated preflight reply confirms scope and WAV preference, and only when new ASR is needed, run `scripts/resolve_wav_only_asr_tracks.py`. Its report is authoritative: if a safe native MP3 exists for a track, temporary WAV-to-MP3 conversion is prohibited. `mp3_cache` is permitted only when `wav_only_choice_required=true`; call `scripts/prepare_asr_audio_cache.py --normalize --normalize-format mp3 --wav-only-report "$PROJECT_ROOT/wav_only_asr_report.json"` so the script rejects every non-approved input. Ask again only when the user did not provide a WAV preference or their answer conflicts with the resolved scope. Record the choice and tracks in `run_profile.json`. With `mp3_cache`, cache output must preserve two channels. After ASR completes, run `--cleanup-mp3` to delete generated MP3 intermediates while retaining plans and reports. VAD may skip long silence or pure ambience only when supported and explicitly chosen, but it must not remove low-volume whispers, breaths, important pauses, or quiet dialogue. When splitting long audio, use overlap/stride to avoid boundary truncation, pass the previous segment transcript as prompt/context when supported, and record segment-level progress so interrupted runs can resume without discarding completed segments. Keep audio-file-level resume regardless. For ASMR breaths, ear-licking, kissing, and repeated sound effects, it is acceptable for final subtitles to simplify repeated noise; do not encourage ASR or later translation to generate meaningless repeated text walls.

ASR timestamp repair rule: Whisper-style small timeline overlaps belong to the ASR repair stage, not the translation or QC stages. Use `scripts/repair_asr_timestamps.py` after ASR and before translation when `validate_subtitles.py` reports `time_overlap`. This tool may auto-fix only small overlaps by clipping the previous subtitle end to the current subtitle start while preserving index order and subtitle text. Large overlaps, invalid ranges, or overlaps that would make a subtitle too short must remain review-only. When matching `.zh.srt` files already exist, do not silently fix `.ja.asr.srt` alone because that would break JA/ZH pair timeline alignment; report the issue or rerun the downstream translation/QC chain after the repair.
