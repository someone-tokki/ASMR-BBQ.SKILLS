"""Offline observations for the workflow review at 0930aa4, not a pass/fail suite.

Run from a development checkout with the dependencies used by tests/test_pipeline.py.
Only temporary works and synthetic subtitles are used. There is no model server.
"""
from __future__ import annotations

import json
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

import asmr_subtitle as cli
import export_final_subtitles as export
import manage_shared_corpus_review as queue
import qc_srt_omlx as qc
import scan_subtitle_risks as risk
import transcribe_whisper
import translate_srt_omlx as tr
import update_learning_library as learning
from asr_segments import merge_windows
from prepare_asr_audio_cache import build_segments
from subtitle_io import Subtitle, compose_srt_text
from test_pipeline import JA, TRANSCRIPT, Workflow, invoke, reply, translator, wav
from workflow_io import file_digest, read_json, write_json


@contextmanager
def work():
    fixture = Workflow()
    fixture.setUp()  # Redirects ASMR_SUBTITLE_LEARNING_DIR to this temporary work.
    try:
        with patch.dict(os.environ, ASMR_SUBTITLE_ASR_DIR=str(fixture.work / "mock_asr")):
            yield fixture
    finally:
        fixture.doCleanups()


def import_pair(w, mode="standard"):
    w.pair()
    with patch.object(sys.stdin, "isatty", return_value=False):
        invoke(cli, "run", w.work, "--interactive")
    answers = read_json(w.root / "answers.template.json")
    answers.update(confirmed=True, scope="all", quality_mode=mode, output_format="both")
    answers["stages"]["asr"]["backend"] = "reuse_existing"
    for name in ("translate", "qc"):
        answers["stages"][name].update(backend="openai-compatible", model=f"mock-{name}",
                                       base_url="http://localhost:8000/v1")
    path = w.root / "answers.json"
    write_json(path, answers)
    invoke(cli, "run", w.work, "--interactive", "--answers", path)
    invoke(cli, "resume", w.work, "--accept-existing-translation")
    invoke(cli, "resume", w.work)
    return read_json(w.root / "run_profile.json")


def policy():
    with work() as w:
        profile = import_pair(w, "draft")
        state = cli.status(w.root)
        entry = learning.build_work_record_entry(learning.read_config(w.root), today="test")
        return {"qc_model": profile["stages"]["qc"]["model"], "qc": state["qc"], "next": state["next"],
                "confirmed_format": profile["output_format"],
                "record_format": next(s for s in entry.splitlines() if "输出格式" in s)}


def checks():
    with work() as w:
        import_pair(w)
        before = cli.status(w.root)
        rule = dict(name="demo", pattern="你好", problem="p", suggestion="s")
        write_json(w.user / "data/subtitle_risk_patterns.local.json", {"version": 1, "patterns": [rule]})
        after = cli.status(w.root)
        invoke(risk, w.zh_file, "--json-out", w.root / "rescan.json")
        invoke(qc, *w.quality, "--plan-only")
        plan = read_json(w.root / "qc_report_chunks/plan.json")
        return {"same_token": before.get("checks_token", before.get("token")) == after.get("checks_token", after.get("token")), "next": after["next"],
                "stored_findings": len(read_json(w.root / "risk_report.json")),
                "rescanned_findings": len(read_json(w.root / "rescan.json")),
                "passes": [c["pass"] for c in plan["files"][w.ja_file.name]["chunks"]]}


def qc_review():
    with work() as w:
        profile = import_pair(w)
        issues = [{"i": 1, "problem": "错译", "suggest": "好的"}]
        with patch.object(qc, "post_json", return_value=reply(issues)):
            args = ["--asr-dir", w.asr, "--zh-dir", w.zh, "--out", w.out, *w.gate]
            blocked = False
            try:
                invoke(qc, *args, "--qc-tier", "light")
            except SystemExit as exc:
                if "confirmed full tier" not in str(exc):
                    raise
                blocked = True
                invoke(qc, *args)
        state = cli.status(w.root)
        result = {"blocked_light": blocked, "planned": profile["stages"]["qc"]["tier"],
                  "reported": read_json(w.root / "qc_report.json.status.json")["tier"], "next": state["next"]}
        if state["next"] != "review":
            return result
        invoke(cli, "resume", w.work)
        review = w.root / "qc_review_items.json"
        rows = read_json(review)
        rows[0].update(decision="accept", replacement="好的", decision_reason="调整语义",
                       evidence_level="ja_context_confirmed", evidence_summary="日文はい表示肯定")
        write_json(review, rows)
        invoke(cli, "resume", w.work)
        result["preview"] = rows[0]["replacement"]
        rows[0]["replacement"] = "是的"
        write_json(review, rows)
        result["blocked_changed_preview"] = False
        try:
            invoke(cli, "resume", w.work, "--apply")
        except SystemExit as exc:
            if "changed QC preview" not in str(exc):
                raise
            result["blocked_changed_preview"] = True
            result["before_new_preview"] = w.zh_file.read_text(encoding="utf-8").splitlines()[2]
            invoke(cli, "resume", w.work)
            invoke(cli, "resume", w.work, "--apply")
        result.update(written=w.zh_file.read_text(encoding="utf-8").splitlines()[2],
                      after_apply=cli.status(w.root)["next"])
        return result


def windows():
    a, b = build_segments(18, segment_sec=10, overlap_sec=2)
    first = [dict(start=0, end=1, text="A"), dict(start=8.8, end=9.4, text="B")]
    second = [dict(start=0.6, end=1.2, text="B"), dict(start=4, end=5, text="C")]
    merged = merge_windows([(a, first), (b, second)], 18)
    return {"expected": "ABC", "actual": merged["text"]}


def translation_cache():
    with work() as w, patch.object(tr, "post_json", side_effect=translator) as model:
        w.confirm("--reuse-existing-asr")
        counts = []
        for change in (False, False, True):
            cues = [Subtitle(i, timedelta(seconds=i-1), timedelta(seconds=i),
                             "いいえ" if change and i == 25 else "はい") for i in range(1, 51)]
            w.ja_file.write_text(compose_srt_text(cues), encoding="utf-8")
            model.reset_mock()
            invoke(tr, *w.translation)
            counts.append(model.call_count)
        w.confirm("--reuse-existing-asr", "--quality-mode", "premium")
        return {"calls_first_same_edit": counts, "after_premium": cli.status(w.root)["next"]}


def recheck_inputs():
    with work() as w:
        w.ja_file.write_text(JA, encoding="utf-8")
        w.confirm("--reuse-existing-asr")
        with patch.object(tr, "post_json", side_effect=translator):
            invoke(tr, *w.translation)
        invoke(cli, "resume", w.work)
        with patch.object(qc, "post_json", return_value=reply([])):
            invoke(qc, *w.quality)
        invoke(cli, "resume", w.work)
        invoke(cli, "resume", w.work)
        result = {"initial": cli.status(w.root)["next"]}
        flags = Path(str(w.zh_file) + ".flags.json")
        saved = flags.read_bytes()
        write_json(flags, {"1": ["asr_uncertain"]})
        result["changed_flags"] = cli.status(w.root)["next"]
        invoke(qc, *w.quality, "--plan-only")
        plan = read_json(w.root / "qc_report_chunks/plan.json")
        result["new_deep_chunks"] = sum(c["pass"] == "deep" for c in plan["files"][w.ja_file.name]["chunks"])
        flags.write_bytes(saved)
        w.confirm("--reuse-existing-asr", "--output-format", "both")
        result["changed_format"] = cli.status(w.root)["next"]
        if result["changed_format"] == "validate":
            invoke(cli, "resume", w.work)
            result["after_validation"] = cli.status(w.root)["next"]
        return result


def asr_dispatch():
    with work() as w:
        for name in ("b.wav", "c.wav"):
            wav(w.work / name)
        profile = w.confirm("--asr-backend", "python-whisper", "--asr-base-url", "", "--asr-model", "mock")
        fake = MagicMock()
        fake.load_model.return_value.transcribe.return_value = TRANSCRIPT

        def dispatch(name, *args):
            if name != "transcribe_whisper":
                raise ValueError(name)
            return invoke(transcribe_whisper, *args)

        with patch.dict(sys.modules, whisper=fake), patch.object(cli, "tool", side_effect=dispatch) as worker:
            cli.run_asr(w.root, profile, w.asr, SimpleNamespace(segment_sec=0, overlap_sec=None))
        with patch.object(sys.modules[cli.status.__module__], "file_digest", wraps=file_digest) as reader:
            cli.status(w.root)
        return {"tracks": 3, "worker_calls": worker.call_count, "load_model": fake.load_model.call_count,
                "wav_hashes_per_status": sum(c.args[0].suffix == ".wav" for c in reader.call_args_list)}


def interrupted_export():
    with work() as w:
        w.pair()
        out = w.work / "subtitles"
        write = export.write_text_atomic

        def interrupt(path, data):
            if out.is_dir() and any(out.iterdir()):
                raise InterruptedError("stop after first output")
            write(path, data)

        args = ([w.zh_file], w.zh, out, "both", True)
        with patch.object(export, "write_text_atomic", side_effect=interrupt):
            try:
                export.export_files(*args)
            except InterruptedError:
                pass
        result = {"remaining": sorted(p.name for p in out.glob("*.zh.*")),
                  "ledger": (w.work / ".subtitles.subtitle_exports.json").is_file()}
        try:
            export.export_files(*args)
            result["retry"] = "ok"
        except ValueError as exc:
            result["retry"] = str(exc).split(":")[0]
        return result


def concurrent_queue():
    with work() as w:
        target = w.user / "review_queue/index.json"
        read = queue.read_json_if_exists
        barrier = threading.Barrier(2)

        def same_snapshot(path, default):
            entries = read(path, default)
            if not hasattr(queue, "writer_lock"):
                barrier.wait(timeout=5)
            return entries

        def put(i):
            if hasattr(queue, "writer_lock"):
                barrier.wait(timeout=5)
            root = w.work / f"work{i}"
            summary = dict(work_id=str(i), project_root=str(root))
            queue.append_queue_json(target, summary, root / "packet.md", root / "packet.json", "user-review")

        with patch.object(queue, "read_json_if_exists", side_effect=same_snapshot), ThreadPoolExecutor(2) as pool:
            list(pool.map(put, [1, 2]))
        return {"submitted": 2, "recorded": len(read_json(target))}


if __name__ == "__main__":
    # Keep all production endpoints out of this snapshot, even if an input changes.
    offline = {"resolve_project_context", "manage_project_config", "check_environment", "prepare_run_profile",
               "validate_subtitles", "scan_subtitle_risks", "subtitle_readability", "review_qc_report",
               "validate_qc_closure", "apply_qc_decisions"}
    original_tool = cli.tool

    def offline_only(name, *args, **kwargs):
        if name not in offline or (name == "check_environment" and "--skip-api" not in args):
            raise RuntimeError(f"Unexpected CLI step in offline review: {name}")
        return original_tool(name, *args, **kwargs)

    cases = [policy, checks, qc_review, windows, translation_cache, recheck_inputs, asr_dispatch,
             interrupted_export, concurrent_queue]
    with patch.object(cli, "tool", side_effect=offline_only), patch("urllib.request.urlopen", side_effect=AssertionError):
        print(json.dumps({case.__name__: case() for case in cases}, indent=2, ensure_ascii=False))
