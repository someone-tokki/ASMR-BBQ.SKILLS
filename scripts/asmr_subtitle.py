#!/usr/bin/env python3
"""Run one workflow step or continue to a decision. Never infer human approval."""
from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
from pathlib import Path

import manage_project_config
import memory_commands
import prepare_run_profile
from media_inputs import is_audio
from qc_evidence import listening_report
from asr_resume import accept_asr
from workflow_planner import AudioDigests, directories, proof, status, track_plan
from workflow_policy import approval_for, check_reports, hashes, read_if
from check_preflight import canonical_asr, load_profile, REQUIRED_CONFIRMATION_ITEMS
from prepare_asr_audio_cache import prepare_file
from render_preflight_questionnaire import render
from resolve_learning_paths import build_report as learning_paths
from resolve_wav_only_asr_tracks import build_report as map_tracks
from scan_audio_scope import scan
from select_asr_audio_source import build_report as select
from validate_subtitles import check_final_dir
from workflow_io import digest, file_digest, read_json, visible_files, write_json, write_text_atomic, workflow_lock


def tool(name, *args, optional=False):
    command = [sys.executable, str(Path(__file__).with_name(name + ".py")), *map(str, args)]
    result = subprocess.run(command, stdout=subprocess.PIPE, encoding="utf-8",
                            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    if result.returncode and not optional:
        raise SystemExit(result.stdout.strip() or f"{name} failed ({result.returncode})")
    return result.stdout


def init(work):
    context = json.loads(tool("resolve_project_context", work, "--source-project-dir", work, "--mkdir", "--json"))
    root = Path(context["project_root"]).resolve()
    with workflow_lock(root):
        if not (root / "project_config.json").exists():
            options = ["init", root, "--work-id", context["work_id"], "--source-audio-dir", work,
                       "--asr-dir", root / "asr", "--zh-srt-dir", root / "srt_work",
                       "--final-dir", Path(context["final_subtitle_dir"]).resolve()]
            manage_project_config.create_config(manage_project_config.parse_args(list(map(str, options))))
        write_json(root / "learning_paths.json", learning_paths(root, create=False))
    return root


def discover(work, root):
    with workflow_lock(root):
        text = write_discovery(work, root)
    print(text)
    print("请填写 answers.template.json 的副本，确认后将 confirmed 设为 true 并用 run --interactive --answers 提交。")
    if sys.stdin.isatty():
        value = input("也可在此输入已填写的 JSON 文件路径，回车退出。 ").strip()
        if value:
            confirm(root, Path(value).expanduser(), single=work if work.is_file() else None)


def write_discovery(work, root):
    if (root / "run_profile.json").exists() and read_json(root / "run_profile.json").get("confirmed"):
        raise SystemExit("Existing confirmation preserved. Use status or resume. Reconfirm changes with prepare_run_profile.py.")
    inventory = scan(work)
    if work.is_file() and not inventory["audio_file_count"]:
        reason = inventory["skipped_videos"][0]["reason"]
        raise SystemExit(f"{work.name} 没有音轨" if reason == "no_audio_stream" else f"无法读取 {work.name} 的音轨")
    sources = select([work], inventory=inventory)
    write_json(root / "audio_scope_report.json", inventory)
    write_json(root / "audio_source_report.json", sources)
    env_path = root / "env_report.json"
    tool("check_environment", "--config", root, "--skip-api", "--json-out", env_path, optional=True)
    questions = root / "preflight_questionnaire.md"
    text = render(root, Path(inventory["source_root"]), inventory, sources, read_json(env_path))
    write_text_atomic(questions, text)
    template = {
        "confirmed": False, "questionnaire_sha256": file_digest(questions),
        "inventory_sha256": digest([inventory, sources]),
        "scope": "", "selected_audio_dirs": [], "selected_audio_files": [],
        "quality_mode": "", "output_format": "", "wav_only_strategy": "",
        "flash_reasoning": "off",
        "composite_asr": {"enabled": False, "backend": "", "model": "", "base_url": "", "max_seconds": 120},
        "stages": {name: {"backend": "", "model": "", "base_url": "", **({"tool": ""} if name != "asr" else {}), **({"tier": ""} if name == "qc" else {})}
                   for name in ("asr", "translate", "qc")},
    }
    write_json(root / "answers.template.json", template)
    return text


def confirm(root, path, *, single=None):
    with workflow_lock(root):
        if single:
            scope = read_json(root / "audio_scope_report.json")
            files = [item["path"] for folder in scope["folders"] for item in folder["files"]]
            if Path(scope["source_root"]) != single.parent or files != [single.name]:
                raise SystemExit("Run discovery for this file before confirming it.")
        if (root / "run_profile.json").exists():
            raise SystemExit("Run profile exists. Reconfirm changes with prepare_run_profile.py.")
        save_answers(root, path)


def save_answers(root, path):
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
    options.extend(["--flash-reasoning", answers.get("flash_reasoning", "off")])
    secondary = answers.get("composite_asr", {})
    if not isinstance(secondary, dict) or type(secondary.get("enabled", False)) is not bool:
        raise SystemExit("composite_asr.enabled must be a boolean")
    if secondary.get("enabled"):
        if (not isinstance(secondary.get("model"), str)
                or not isinstance(secondary.get("base_url", ""), str)
                or type(secondary.get("max_seconds", 120)) is not int):
            raise SystemExit("Secondary ASR requires a model, a string URL and an integer audio budget")
        options.extend(["--confirmed-item", "composite_asr",
                        "--secondary-asr-backend", secondary["backend"],
                        "--secondary-asr-model", secondary["model"],
                        "--secondary-asr-base-url", secondary.get("base_url", ""),
                        "--secondary-asr-max-seconds", secondary.get("max_seconds", 120)])
    for stage in ("asr", "translate", "qc"):
        entry = stages[stage]
        backend = entry["backend"]
        if stage == "qc":
            if backend in {"none", "off"} and any(entry.get(k) for k in ("model", "tool", "base_url")):
                raise SystemExit("Clear the QC model, URL and tool when explicitly disabling QC")
            if entry.get("tier"):
                options.extend(["--qc-tier", entry["tier"]])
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
    prepare_run_profile.save_profile(prepare_run_profile.parse_args(list(map(str, [root, *options]))))
    print("已保存确认记录。使用 resume 运行下一步。")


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
    inputs = []
    prepared = []
    for name in dict.fromkeys(t["asr_input"] for t in profile["tracks"]):
        audio = Path(profile["source_root"]) / name
        if (profile["asr_audio_preparation"]["wav_only_strategy"] == "mp3_cache"
                and audio.suffix.lower() in {".wav", ".wave"}):
            record = prepare_file(audio, root / "asr_prepared", normalize=True, output_format="mp3",
                                  segment_sec=900, overlap_sec=8, force=False)
            audio = Path(record["normalized_audio"])
            prepared.append((audio, record))
        inputs.append(audio)
    extra = [arg for path in inputs[1:] for arg in ("--additional-input", path)]
    tool(script, inputs[0], *extra, "--project-root", root, "--out-dir", out, *segment)
    for path, record in prepared:
        if (not path.is_symlink() and path.resolve().is_relative_to(root / "asr_prepared")
                and path.suffix == ".mp3" and file_digest(path) == record["normalized_sha256"]):
            path.unlink()


def run_checks(root, ja, zh, token):
    tool("validate_subtitles", "--asr-dir", ja, "--zh-dir", zh, "--json-out", root / "validate_report.json")
    for name, output in [("scan_subtitle_risks", "risk_report.json"), ("subtitle_readability", "readability_report.json")]:
        tool(name, *visible_files(zh, "*.zh.srt"), "--json-out", root / output)
    write_json(root / "listening_review.json", listening_report(root, visible_files(ja, "*.ja.asr.srt"), load_profile(root)))
    write_json(root / "checks.json", {"token": token, "reports": check_reports(root)})


def apply_review(root, state, profile, ja, zh, *, commit):
    review, report = root / "qc_review_items.json", root / "qc_report.json"
    closure = root / "qc_closure_report.json"
    common = [review, "--zh-dir", zh, "--closure-report", closure]
    preview, dry_run = closure.with_suffix(".preview.json"), root / "qc_dry_run.json"
    journal = root / ".qc_applying.json"
    confirmed = root / "qc_preview.json"
    ja_files, zh_files = visible_files(ja, "*.ja.asr.srt"), visible_files(zh, "*.zh.srt")

    def binding():
        return digest([proof(root), file_digest(preview), file_digest(dry_run),
                       profile["profile_sha256"], hashes(ja_files)])

    if not commit:
        if journal.exists():
            raise SystemExit("Interrupted QC write. Verify the preview and resume --apply.")
        tool("validate_qc_closure", report, review, "--asr-dir", ja, "--zh-dir", zh, "--json-out", closure)
        tool("apply_qc_decisions", *common, "--json-out", dry_run)
        write_json(confirmed, {"binding": binding(), "imported": state.get("imported", []),
                               "dependency": state["qc_key"]})
        if read_json(closure)["summary"]["ready_to_apply"]:
            print("请核对 qc_dry_run.json，确认后用 resume --apply 写入已批准的修改。")
            return
    else:
        plan = read_if(journal if journal.exists() else confirmed)
        if (not plan or not preview.exists() or not dry_run.exists() or plan.get("binding") != binding()
                or (not journal.exists() and plan.get("dependency") != state.get("qc_key"))):
            raise SystemExit("Missing or changed QC preview. Run resume without --apply and review the new diff.")
        if not journal.exists():
            if read_json(preview)["inputs"] != hashes(zh_files):
                raise SystemExit("Subtitles changed after preview")
            write_json(journal, plan)
        tool("apply_qc_decisions", *common, "--apply", "--json-out", root / "qc_apply_report.json")
    plan = read_json(journal if journal.exists() else confirmed)
    expected = read_json(preview)
    after = dict(expected["inputs"])
    after.update({name: record["after"] for name, record in expected["changes"].items()})
    if binding() != plan["binding"] or hashes(zh_files) != after:
        raise SystemExit("Unexpected changes during QC apply. Inspect the preview and backups.")
    if plan["imported"]:
        imported = [p for p in zh_files if p.name in plan["imported"]]
        write_json(root / "imported_translation.json", {"approval": approval_for(profile, ja_files, imported)})
    write_json(root / "qc_applied.json", {"inputs": hashes(ja_files + zh_files), "proof": proof(root),
                                         "dependency": plan["dependency"]})
    journal.unlink(missing_ok=True)


def archive_review(root):
    """Keep changed reviews and evidence even when regenerating the same report."""
    import tempfile
    from shutil import copy2
    parent = root / "qc_history"
    parent.mkdir(exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix="review_", dir=parent))
    feedback = root / "composite_asr/qc.json"
    if feedback.is_file():
        feedback.rename(folder / "qc_audio_feedback.json")
    for name in ("manifest.json", "plan.json"):
        source = root / "qc_report_chunks" / name
        if source.is_file():
            copy2(source, folder / name)
    for name in ("qc_review.md", "qc_review_items.json", "qc_report.json", "qc_report.json.status.json",
                 "qc_closure_report.json", "qc_closure_report.preview.json", "qc_manual_review.json",
                 "qc_manual_review.md", "qc_preview.json", "qc_dry_run.json", "qc_applied.json", "qc_apply_report.json"):
        path = root / name
        if path.is_file():
            path.rename(folder / name)


def resume(root, args, state=None):
    state = state or status(root, audio_digest=AudioDigests(root, fresh=args.finalize))
    action = state["next"]
    if state["scope"] != "confirmed":
        raise SystemExit(f"Preflight required. Next step is {action}")
    for flag, step in (("apply", "apply"), ("finalize", "export"), ("learning", "learning"),
                       ("accept_existing_translation", "confirm-translation"), ("accept_mcp_report", "qc"),
                       ("archive_review", "qc")):
        if getattr(args, flag, None) and action != step:
            raise SystemExit(f"This approval does not match the current step: {action}")
    profile = load_profile(root)
    ja, zh, final = directories(root)
    report, review = root / "qc_report.json", root / "qc_review_items.json"
    paired = ["--asr-dir", ja, "--zh-dir", zh]
    if action == "asr":
        run_asr(root, profile, ja, args)
    elif action in {"composite-asr", "translation-asr", "qc-asr"}:
        from composite_asr import run
        phase = {"composite-asr": "primary", "translation-asr": "translation", "qc-asr": "qc"}[action]
        run(root, profile, visible_files(ja, "*.ja.asr.srt"), phase=phase,
            expected=state.get("feedback_key"), switch_timeout=args.switch_timeout, manage=not args.no_omlx_switch)
    elif action == "confirm-translation":
        if not args.accept_existing_translation:
            raise SystemExit("Verify the source and contents of existing translations, then resume --accept-existing-translation")
        write_json(root / "imported_translation.json", {"approval": state["approval"]})
    elif action in {"translate", "qc"}:
        config = profile["stages"][action]
        if action == "qc" and review.exists():
            if not args.archive_review or args.accept_mcp_report:
                raise SystemExit("Review the prior QC round, then resume --archive-review to keep it under qc_history")
            archive_review(root)
            if config["backend"] == "mcp":
                return
        if args.accept_mcp_report and config["backend"] != "mcp":
            raise SystemExit("MCP was not selected")
        if config["backend"] == "mcp":
            if action == "qc" and args.accept_mcp_report:
                from review_qc_report import normalize_report
                normalize_report(read_json(report), asr_dir=ja, zh_dir=zh)
                write_json(root / "qc_report.json.status.json",
                           {"status": "complete", "sha256": file_digest(report), "tier": "mcp",
                            "profile_sha256": profile["profile_sha256"], "tool": config["tool"],
                            "manual_coverage_verified": True, "dependency": state["qc_key"],
                            "inputs": hashes(visible_files(ja, "*.ja.asr.srt") + visible_files(zh, "*.zh.srt"))})
                return
            raise SystemExit(f"Use the confirmed MCP tool {config['tool']} for {action}. "
                             "Supply paired subtitles or qc_report.json with --accept-mcp-report.")
        switch = ["--no-omlx-switch"] if args.no_omlx_switch else ["--switch-timeout", args.switch_timeout]
        tool("prepare_model_stage", root, action, "--require-non-thinking", *switch,
             "--probe-timeout", args.probe_timeout, "--json-out", root / f"{action}_stage.json")
        if action == "translate":
            for name in state["affected_tracks"]:
                tool("translate_srt_omlx", ja / (name + ".ja.asr.srt"), zh / (name + ".zh.srt"), "--project-root", root)
        else:
            tool("qc_srt_omlx", *paired, "--project-root", root, "--out", report)
    elif action == "validate":
        run_checks(root, ja, zh, state["checks_token"])
    elif action == "review":
        feedback = state.get("composite_asr", {}).get("qc_sha256")
        flags = ["--feedback-sha256", feedback] if feedback else []
        tool("review_qc_report", report, *paired, "--out", root / "qc_review.md", "--json-out", review, *flags)
    elif action == "apply":
        apply_review(root, state, profile, ja, zh, commit=args.apply)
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
        stages = {name: {k: stage.get(k, "") for k in ("backend", "model", "tier", "tool")}
                  for name, stage in profile["stages"].items()}
        write_json(root / "export_report.json", {
            "token": state["token"], "results": results, "output_format": profile["output_format"],
            "stages": stages, "deferred_count": state.get("deferred_count", 0),
            "checks": check_reports(root), "imported": state.get("imported", [])})
    elif action == "learning":
        if not args.learning:
            print("还有需要修正的地方吗？现在整理学习库吗？确认后使用 --learning agent-assisted、user-review 或 skip。")
            return
        tool("update_learning_library", root, "--append-work-record", "--out", root / "learning/update.md")
        tool("manage_shared_corpus_review", root, "--choice", args.learning, "--json-out", root / "learning_choice.json")
        choice = read_json(root / "learning_choice.json")
        write_json(root / "learning_choice.json", {**choice, "delivery": state["token"]})
        tool("manage_shared_corpus_review", "--list-queue", "--json-out", root / "learning/review_queue_status.json")
        count = read_json(root / "learning/review_queue_status.json")["pending_count"]
        if count:
            print(f"学习库中有 {count} 个待审包，可选择现在处理或继续保留。")
    elif action != "done":
        raise SystemExit(action)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    memory_commands.add_parser(commands)
    for action in ("init", "run", "status", "resume", "accept-asr"):
        sub = commands.add_parser(action)
        sub.add_argument("work_dir", type=Path, help="Work directory or a single media file in it")
        if action == "accept-asr":
            sub.add_argument("--track", required=True, help="Confirmed output stem without .ja.asr.srt")
            sub.add_argument("--reason", required=True, help="Why the revised ASR is accepted")
        if action == "status":
            sub.add_argument("--fast", action="store_true", help="Summary without hashing original audio")
            sub.add_argument("--plan", action="store_true", help="Include confirmed per-track inputs, outputs and stages")
        if action == "run":
            sub.add_argument("--interactive", action="store_true", required=True)
            sub.add_argument("--answers", type=Path)
        if action == "resume":
            sub.add_argument("--probe-timeout", type=float, default=180, help="Seconds for the initial chat warm-up")
            sub.add_argument("--switch-timeout", type=float, default=120, help="Time budget for local oMLX changes in seconds")
            sub.add_argument("--no-omlx-switch", action="store_true", help="Skip explicit oMLX model loading and unloading")
            sub.add_argument("--segment-sec", type=float, default=0)
            sub.add_argument("--overlap-sec", type=float)
            sub.add_argument("--archive-review", action="store_true", help="Preserve an obsolete QC round before rerunning")
            sub.add_argument("--until-review", action="store_true", help="Advance confirmed automatic steps until a decision is required")
            sub.add_argument("--apply", action="store_true")
            sub.add_argument("--accept-existing-translation", action="store_true")
            sub.add_argument("--accept-mcp-report", action="store_true")
            sub.add_argument("--finalize", action="store_true")
            sub.add_argument("--learning", choices=["agent-assisted", "user-review", "skip"])
    args = parser.parse_args()
    if args.action == "resume" and (not math.isfinite(args.probe_timeout) or args.probe_timeout <= 0):
        parser.error("--probe-timeout must be finite and positive")
    source = args.work_dir.expanduser().resolve()
    single = args.action != "memory" and is_audio(source)
    if not source.is_dir() and not single:
        parser.error("A work directory or supported audio/video file is required")
    work = source.parent if single else source
    root = work / "subtitle_project"
    try:
        def check_single_scope():
            if single and (root / "run_profile.json").exists():
                profile = load_profile(root)
                if (Path(profile.get("source_root", "")).resolve() != work
                        or [t.get("source") for t in profile.get("tracks", [])] != [source.name]):
                    raise SystemExit("Confirmed project scope differs from this file. Check the work directory.")

        if args.action == "status":
            check_single_scope()
        if args.action == "memory":
            print(json.dumps(memory_commands.execute(root, args), ensure_ascii=False, indent=2))
            return 0
        if args.action == "init":
            root = init(work)
            print(json.dumps({"source_project_dir": str(work), "project_root": str(root),
                              "final_subtitle_dir": str(directories(root)[2])}, ensure_ascii=False, indent=2))
            return 0
        if args.action == "run":
            if args.answers:
                confirm(root, args.answers, single=source if single else None)
            else:
                discover(source, init(work))
        if args.action in {"resume", "accept-asr"}:
            if not root.is_dir():
                raise SystemExit("Initialize the project before resuming")
            with workflow_lock(root):
                check_single_scope()
                audio_digest = AudioDigests(root, fresh=getattr(args, "finalize", False))
                if args.action == "accept-asr":
                    accept_asr(root, directories(root)[0], args.track, args.reason)
                elif args.until_review:
                    if any((args.apply, args.finalize, args.learning, args.accept_mcp_report, args.archive_review,
                            args.accept_existing_translation)):
                        raise SystemExit("Use a separate resume for explicit decisions")
                    seen = set()
                    while True:
                        current = status(root, audio_digest=audio_digest)
                        action = current["action"]
                        if current["requires_confirmation"] or action in seen or action == "done":
                            break
                        seen.add(action)
                        resume(root, args, current)
                else:
                    resume(root, args, status(root, audio_digest=audio_digest))
                state = status(root, audio_digest=audio_digest)
                audio_digest.save()
        else:
            state = status(root, fast=getattr(args, "fast", False))
        if args.action == "status" and args.plan:
            state["plan"] = track_plan(root, state)
        print(json.dumps(state, ensure_ascii=False, indent=2))
        return 0
    except (ValueError, KeyError, OSError, TypeError) as exc:
        raise SystemExit(f"Workflow stopped: {exc}") from exc


if __name__ == "__main__":
    raise SystemExit(main())
