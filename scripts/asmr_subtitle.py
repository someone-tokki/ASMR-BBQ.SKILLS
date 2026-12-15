#!/usr/bin/env python3
"""One safe workflow transition per resume. Never infer human decisions."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from asr_resume import srt_is_complete
from check_preflight import canonical_asr, load_profile, REQUIRED_CONFIRMATION_ITEMS, validate
from prepare_asr_audio_cache import prepare_file
from render_preflight_questionnaire import render
from resolve_learning_paths import build_report as learning_paths
from resolve_wav_only_asr_tracks import build_report as map_tracks
from scan_audio_scope import scan
from select_asr_audio_source import build_report as select
from track_scope import approved_stems, project_paths
from validate_subtitles import check_final_dir, check_pairs, check_srt_paths
from workflow_io import digest, file_digest, read_json, visible_files, write_json, write_text_atomic


def tool(name, *args, optional=False):
    command = [sys.executable, str(Path(__file__).with_name(name + ".py")), *map(str, args)]
    result = subprocess.run(command, stdout=subprocess.PIPE, text=True)
    if result.returncode and not optional:
        raise SystemExit(result.stdout.strip() or f"{name} failed ({result.returncode})")
    return result.stdout


def init(work):
    context = json.loads(tool("resolve_project_context", work, "--source-project-dir", work, "--mkdir", "--json"))
    root = Path(context["project_root"]).resolve()
    if not (root / "project_config.json").exists():
        tool("manage_project_config", "init", root, "--work-id", context["work_id"],
             "--source-audio-dir", work, "--asr-dir", root / "asr", "--zh-srt-dir", root / "srt_work",
             "--final-dir", Path(context["final_subtitle_dir"]).resolve())
    write_json(root / "learning_paths.json", learning_paths(root, create=False))
    return root


def discover(work, root):
    if (root / "run_profile.json").exists() and read_json(root / "run_profile.json").get("confirmed"):
        raise SystemExit("Existing confirmation preserved. Use status or resume. Reconfirm changes with prepare_run_profile.py.")
    inventory, sources = scan(work), select([work])
    write_json(root / "audio_scope_report.json", inventory)
    write_json(root / "audio_source_report.json", sources)
    env_path = root / "env_report.json"
    tool("check_environment", "--config", root, "--skip-api", "--json-out", env_path, optional=True)
    questions = root / "preflight_questionnaire.md"
    text = render(root, work, inventory, sources, read_json(env_path))
    write_text_atomic(questions, text)
    template = {
        "confirmed": False, "questionnaire_sha256": file_digest(questions),
        "inventory_sha256": digest([inventory, sources]),
        "scope": "", "selected_audio_dirs": [], "selected_audio_files": [],
        "quality_mode": "", "output_format": "", "wav_only_strategy": "",
        "stages": {name: {"backend": "", "model": "", "base_url": "", **({"tool": ""} if name != "asr" else {})}
                   for name in ("asr", "translate", "qc")},
    }
    write_json(root / "answers.template.json", template)
    print(text)
    print("请填写 answers.template.json 的副本，确认后将 confirmed 设为 true 并用 run --interactive --answers 提交。")
    if sys.stdin.isatty():
        value = input("也可在此输入已填写的 JSON 文件路径，回车退出。 ").strip()
        if value:
            confirm(root, Path(value).expanduser())


def confirm(root, path):
    answers = read_json(path)
    questions = root / "preflight_questionnaire.md"
    scope_path = root / "audio_scope_report.json"
    scope = read_json(scope_path)
    source = read_json(root / "audio_source_report.json")
    if (answers.get("confirmed") is not True or answers.get("questionnaire_sha256") != file_digest(questions)
            or answers.get("inventory_sha256") != digest([scope, source])):
        raise SystemExit("Missing confirmation or changed discovery results. Check the questionnaire.")
    if not all(answers.get(key) for key in ("scope", "quality_mode", "output_format")):
        raise SystemExit("Scope, quality mode and output format must be explicit")
    stages = answers["stages"]
    reuse = stages["asr"]["backend"] == "reuse_existing"
    options = ["--confirmed", "--confirmation-source", "explicit_user", "--preflight-questions-presented",
               "--preflight-questionnaire", questions, "--scope", answers["scope"], "--quality-mode",
               answers["quality_mode"], "--output-format", answers["output_format"]]
    for name in sorted(REQUIRED_CONFIRMATION_ITEMS):
        options.extend(["--confirmed-item", name])
    for stage in ("asr", "translate", "qc"):
        entry = stages[stage]
        backend = entry["backend"]
        if not backend:
            raise SystemExit(f"Missing backend for {stage}")
        options.extend([f"--{stage}-backend", backend, f"--{stage}-model", entry.get("model", ""),
                        f"--{stage}-base-url", entry.get("base_url", "")])
        if backend == "mcp":
            options.extend([f"--{stage}-tool", entry["tool"]])
        if stage == "asr" and backend in {"local-asr-api", "local-platform-asr-api", "openai-audio"} and not entry.get("base_url"):
            raise SystemExit("Confirm the audio API address")
    if reuse:
        options.append("--reuse-existing-asr")
    if reuse and not scope["audio_file_count"]:
        options.extend(["--audio-scope-summary", "existing ASR files"])
    else:
        dirs, files = answers.get("selected_audio_dirs", []), answers.get("selected_audio_files", [])
        if not isinstance(dirs, list) or not isinstance(files, list):
            raise SystemExit("Selected folders and files must be arrays")
        mapping = map_tracks(scope, source, scope=answers["scope"], selected_dirs=dirs, selected_files=files)
        options.extend(["--audio-scope-report", scope_path])
        for value in dirs:
            options.extend(["--selected-audio-dir", value])
        for value in files:
            options.extend(["--selected-audio-file", value])
        if mapping["wav_only_tracks"] and not reuse:
            wav_path = root / "wav_only_asr_tracks.json"
            write_json(wav_path, mapping)
            options.extend(["--wav-only-asr-report", wav_path, "--wav-only-asr-required", "--wav-only-asr-strategy",
                            answers["wav_only_strategy"], "--confirmed-item", "wav_only_asr_strategy"])
    tool("prepare_run_profile", root, *options)
    print("已保存确认记录。使用 resume 运行下一步。")


def read_if(path):
    return read_json(path) if path.is_file() else {}


def directories(root):
    cfg = project_paths(root)
    return (Path(cfg.get("asr_dir") or root / "asr"), Path(cfg.get("zh_srt_dir") or root / "srt_work"),
            Path(cfg.get("final_dir") or root.parent / "subtitles"))


def hashes(files):
    return {p.name: file_digest(p) for p in files}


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
        rows.append(row)
    return {"stages": stages, "tracks": rows}


def status(root):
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
    if not reuse:
        entries = read_if(ja / "asr_manifest.json").get("entries", {})
        for track in profile["tracks"]:
            path = ja / (track["stem"] + ".ja.asr.srt")
            entry = entries.get(str(path.resolve()), {})
            source = Path(profile["source_root"]) / track["asr_input"]
            if entry.get("srt_sha256") != file_digest(path):
                state.update(asr="edited", next="Review edited ASR and explicitly confirm reuse_existing")
                return state
            if (not source.is_file() or entry.get("model") != asr.get("model")
                    or (entry.get("base_url") or "") != (asr.get("base_url") or "").rstrip("/")
                    or (asr["backend"] != "auto" and entry.get("backend") != canonical_asr(asr["backend"]))
                    or entry.get("source_sha256") != file_digest(source)):
                state.update(asr="stale", next="asr")
                return state
    unverified = []
    for p in zh_files:
        manifest = read_if(Path(str(p) + ".translate_manifest.json"))
        src = ja / (p.name.removesuffix(".zh.srt") + ".ja.asr.srt")
        target = profile["stages"]["translate"]
        if not manifest and p.stat().st_size:
            unverified.append(p)
        if manifest and (manifest.get("settings", {}).get("input_sha256") != file_digest(src)
                         or manifest["settings"].get("model") != target.get("model")
                         or manifest["settings"].get("base_url") != target.get("base_url", "").rstrip("/")):
            state.update(translation="stale", next="Review source/model changes and rerun translate_srt_omlx.py")
            return state
    if unverified:
        approval = digest([profile["profile_sha256"], hashes(ja_files), hashes(unverified)])
        if read_if(root / "imported_translation.json").get("approval") != approval:
            state.update(translation="unverified", next="confirm-translation", approval=approval,
                         files=[p.name for p in unverified])
            return state
    if state["translation"] != "complete":
        state["next"] = "translate"
        return state
    issues = check_pairs(ja, zh)
    if any(i.level == "error" for i in issues):
        state.update(validation="errors", next="Repair JA/ZH alignment")
        return state
    inputs = hashes(ja_files + zh_files)
    token = digest([profile["profile_sha256"], inputs])
    state["token"] = token
    if read_if(root / "checks.json").get("token") != token or not all(
            (root / name).is_file() for name in ("validate_report.json", "risk_report.json", "readability_report.json")):
        state["next"] = "validate"
        return state
    state["validation"] = "warnings" if issues or any(read_if(root / name) for name in (
        "risk_report.json", "readability_report.json")) else "clean"
    qc = profile["stages"]["qc"]
    report_path = root / "qc_report.json"
    review = root / "qc_review_items.json"
    receipt = read_if(root / "qc_applied.json")
    if qc.get("tier") == "off" or qc.get("backend") in {"off", "none"}:
        state["qc"] = "disabled"
    elif qc.get("tier") == "deep":
        state["next"] = "A deep-only pass covers selected risks. Confirm a full QC tier before delivery"
        return state
    elif (receipt.get("token") == token and review.is_file() and receipt.get("review") == file_digest(review)
          and report_path.is_file() and receipt.get("report") == file_digest(report_path)):
        state["qc"] = "complete"
    else:
        marker = read_if(root / "qc_report.json.status.json")
        if (not report_path.is_file() or marker.get("inputs") != inputs or marker.get("status") != "complete"
                or marker.get("sha256") != file_digest(report_path) or marker.get("tier") == "deep"
                or marker.get("profile_sha256") != profile["profile_sha256"]):
            state["next"] = "qc"
            return state
        state["qc"] = "review"
        if not review.is_file():
            state["next"] = "review"
        elif any(item.get("decision") not in {"accept", "defer", "reject"} for item in read_json(review)):
            state["next"] = "Review qc_review_items.json before resuming"
        else:
            state["next"] = "apply"
        return state
    delivery = read_if(root / "export_report.json")
    if delivery.get("token") != token or check_final_dir(
            final, expected={p.name.removesuffix(".zh.srt"): p for p in zh_files}, output_format=profile["output_format"]):
        state["next"] = "export"
    else:
        state["export"] = "complete"
        state["next"] = "learning" if state["learning"] in {"missing", "project-only"} else "done"
    return state


def run_asr(root, profile, out, args):
    config = profile["stages"]["asr"]
    backend = config["backend"]
    if backend == "auto" and config.get("base_url"):
        from media_inputs import local_url
        if not local_url(config["base_url"]):
            raise SystemExit("Remote ASR requires an explicit backend")
        backend = "local-asr-api"
    if backend == "auto":
        from resolve_asr_route import python_whisper_available
        if not python_whisper_available():
            raise SystemExit("Confirm the audio API address or set up Python Whisper before resuming")
        backend = "python-whisper"
    script = {"python-whisper": "transcribe_whisper", "mlx_whisper": "transcribe_mlx",
              "local-asr-api": "transcribe_openai_audio"}.get(canonical_asr(backend))
    if not script:
        raise SystemExit("Supply external ASR and confirm reuse_existing")
    segment = []
    if args.segment_sec:
        segment += ["--segment-sec", args.segment_sec]
    if args.overlap_sec is not None:
        segment += ["--overlap-sec", args.overlap_sec]
    for name in dict.fromkeys(t["asr_input"] for t in profile["tracks"]):
        audio = Path(profile["source_root"]) / name
        if (profile["asr_audio_preparation"]["wav_only_strategy"] == "mp3_cache"
                and audio.suffix.lower() in {".wav", ".wave"}):
            record = prepare_file(audio, root / "asr_prepared", normalize=True, output_format="mp3",
                                  segment_sec=900, overlap_sec=8, force=False)
            audio = Path(record["normalized_audio"])
        tool(script, audio, "--project-root", root, "--out-dir", out, *segment)


def run_checks(root, ja, zh, token):
    tool("validate_subtitles", "--asr-dir", ja, "--zh-dir", zh, "--json-out", root / "validate_report.json")
    for name, output in [("scan_subtitle_risks", "risk_report.json"), ("subtitle_readability", "readability_report.json")]:
        tool(name, *visible_files(zh, "*.zh.srt"), "--json-out", root / output)
    write_json(root / "checks.json", {"token": token})


def resume(root, args):
    state = status(root)
    action = state["next"]
    if state["scope"] != "confirmed":
        raise SystemExit(f"Preflight required. Next step is {action}")
    profile = load_profile(root)
    ja, zh, final = directories(root)
    report, review = root / "qc_report.json", root / "qc_review_items.json"
    paired = ["--asr-dir", ja, "--zh-dir", zh]
    if action == "asr":
        run_asr(root, profile, ja, args)
    elif action == "confirm-translation":
        if not args.accept_existing_translation:
            raise SystemExit("Verify the source and contents of existing translations, then resume --accept-existing-translation")
        write_json(root / "imported_translation.json", {"approval": state["approval"]})
    elif action in {"translate", "qc"}:
        config = profile["stages"][action]
        if config["backend"] == "mcp":
            if action == "qc" and args.accept_mcp_report:
                from review_qc_report import normalize_report
                normalize_report(read_json(report), asr_dir=ja, zh_dir=zh)
                write_json(root / "qc_report.json.status.json",
                           {"status": "complete", "sha256": file_digest(report), "tier": "mcp",
                            "profile_sha256": profile["profile_sha256"],
                            "inputs": hashes(visible_files(ja, "*.ja.asr.srt") + visible_files(zh, "*.zh.srt"))})
                return
            raise SystemExit(f"Use the confirmed MCP tool {config['tool']} for {action}. "
                             "Supply paired subtitles or qc_report.json with --accept-mcp-report.")
        if action == "qc" and review.exists():
            raise SystemExit("Archive prior QC review items before starting a new round")
        tool("prepare_model_stage", root, action, "--require-non-thinking", "--json-out", root / f"{action}_stage.json")
        if action == "translate":
            for name in sorted(approved_stems(profile)):
                target = zh / (name + ".zh.srt")
                if not srt_is_complete(target):
                    tool("translate_srt_omlx", ja / (name + ".ja.asr.srt"), target, "--project-root", root)
        else:
            tool("qc_srt_omlx", *paired, "--project-root", root, "--out", report)
    elif action == "validate":
        run_checks(root, ja, zh, state["token"])
    elif action == "review":
        tool("review_qc_report", report, *paired, "--out", root / "qc_review.md", "--json-out", review)
    elif action == "apply":
        closure = root / "qc_closure_report.json"
        tool("validate_qc_closure", report, review, *paired, "--json-out", closure)
        common = [review, "--zh-dir", zh, "--closure-report", closure]
        tool("apply_qc_decisions", *common, "--json-out", root / "qc_dry_run.json")
        if read_json(closure)["summary"]["ready_to_apply"]:
            if not args.apply:
                print("请核对 qc_dry_run.json，确认后用 resume --apply 写入已批准的修改。")
                return
            tool("apply_qc_decisions", *common, "--apply", "--json-out", root / "qc_apply_report.json")
        inputs = hashes(visible_files(ja, "*.ja.asr.srt") + visible_files(zh, "*.zh.srt"))
        write_json(root / "qc_applied.json", {"token": digest([profile["profile_sha256"], inputs]),
                                             "review": file_digest(review), "report": file_digest(report)})
    elif action == "export":
        if not args.finalize:
            print("请核对风险、可读性、人工复听队列和台本。确认交付后使用 resume --finalize。")
            return
        expected = {p.name.removesuffix(".zh.srt"): p for p in visible_files(zh, "*.zh.srt")}
        from export_final_subtitles import export_files
        results = export_files(list(expected.values()), zh, final, profile["output_format"], True)
        issues = check_final_dir(final, expected=expected, output_format=profile["output_format"])
        if issues:
            raise SystemExit(f"Delivery validation failed: {issues}")
        write_json(root / "export_report.json", {"token": state["token"], "results": results})
    elif action == "learning":
        if not args.learning:
            print("还有需要修正的地方吗？现在整理学习库吗？确认后使用 --learning agent-assisted、user-review 或 skip。")
            return
        tool("update_learning_library", root, "--append-work-record", "--out", root / "learning/update.md")
        tool("manage_shared_corpus_review", root, "--choice", args.learning, "--json-out", root / "learning_choice.json")
        tool("manage_shared_corpus_review", "--list-queue", "--json-out", root / "learning/review_queue_status.json")
        count = read_json(root / "learning/review_queue_status.json")["pending_count"]
        if count:
            print(f"学习库中有 {count} 个待审包，可选择现在处理或继续保留。")
    elif action != "done":
        raise SystemExit(action)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("init", "run", "status", "resume"):
        sub = commands.add_parser(action)
        sub.add_argument("work_dir", type=Path)
        if action == "status":
            sub.add_argument("--plan", action="store_true", help="Include confirmed per-track inputs, outputs and stages")
        if action == "run":
            sub.add_argument("--interactive", action="store_true", required=True)
            sub.add_argument("--answers", type=Path)
        if action == "resume":
            sub.add_argument("--segment-sec", type=float, default=0)
            sub.add_argument("--overlap-sec", type=float)
            sub.add_argument("--apply", action="store_true")
            sub.add_argument("--accept-existing-translation", action="store_true")
            sub.add_argument("--accept-mcp-report", action="store_true")
            sub.add_argument("--finalize", action="store_true")
            sub.add_argument("--learning", choices=["agent-assisted", "user-review", "skip"])
    args = parser.parse_args()
    work = args.work_dir.expanduser().resolve()
    if not work.is_dir():
        parser.error("A work directory is required")
    root = work / "subtitle_project"
    try:
        if args.action == "init":
            root = init(work)
            print(json.dumps({"source_project_dir": str(work), "project_root": str(root),
                              "final_subtitle_dir": str(directories(root)[2])}, ensure_ascii=False, indent=2))
            return 0
        if args.action == "run":
            if args.answers:
                confirm(root, args.answers)
            else:
                discover(work, init(work))
        if args.action == "resume":
            resume(root, args)
        state = status(root)
        if args.action == "status" and args.plan:
            state["plan"] = track_plan(root, state)
        print(json.dumps(state, ensure_ascii=False, indent=2))
        return 0
    except (ValueError, KeyError, OSError, TypeError) as exc:
        raise SystemExit(f"Workflow stopped: {exc}") from exc


if __name__ == "__main__":
    raise SystemExit(main())
