"""Regression cases from the architecture review. No live endpoints or user data."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
import os
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import test_pipeline as t
from test_pipeline import JA, ZH, invoke, read_json, reply, translator, write_json
import asmr_subtitle as cli
from asr_segments import merge_windows
import export_final_subtitles as export
import manage_shared_corpus_review as queue
from prepare_asr_audio_cache import build_segments
import qc_srt_omlx as qc
from subtitle_io import Subtitle, compose_srt_text
from subtitle_memory import Memory, memory_for, index_path
import transcribe_whisper
import translate_srt_omlx as tr
import update_learning_library as records
from workflow_io import file_digest
import workflow_planner as planner


class Upgrades(unittest.TestCase):
    setUp = t.Workflow.setUp
    pair = t.Workflow.pair
    confirm = t.Workflow.confirm

    def resume(self, *args):
        invoke(cli, "resume", self.work, *args)
        return cli.status(self.root)["next"]

    def memory(self, op, *args):
        return json.loads(invoke(cli, "memory", op, self.work, *args))

    def imported(self, *args):
        self.pair()
        profile = self.confirm("--reuse-existing-asr", *args)
        self.assertEqual(self.resume("--accept-existing-translation"), "validate")
        self.assertEqual(self.resume(), "qc")
        return profile

    def test_three_layers_memory_reaches_both_models_and_invalidates_cache(self):
        self.confirm("--reuse-existing-asr")
        self.ja_file.write_text(JA)
        packet = self.root / "learning/packet.json"
        write_json(packet, {"work": {"work_id": "example"}, "candidates": [
            dict(id="1", target="terms", proposed_entry="はい → 个人译法",
                 evidence_level="confirmed", decision="approve"),
            dict(id="2", target="style", proposed_entry="句子要短些",
                 evidence_level="confirmed", decision="approve"),
            dict(id="3", target="terms", proposed_entry="はい → 待审内容",
                 evidence_level="confirmed", decision="pending")]})
        queue.apply_approved(packet)
        (self.user / "references/pending.md").write_text("はい → 未通过")
        (self.root / "learning/work_record.md").write_text("はい → 一整份作品笔记")
        rules = [dict(kind="term", key="はい", value="本作译法", status="confirmed", track="a"),
                 dict(kind="term", key="はい", value="未通过", status="pending"),
                 dict(kind="style", value="联系人 name@example.org", status="confirmed")]
        local = self.root / "learning/memory.json"
        write_json(local, {"version": 1, "rules": rules})
        self.assertEqual(self.memory("search", "--track", "b", "--query", "はい")["hits"][0]["value"], "个人译法")
        self.assertTrue(any(r.key == "売り子" for r in Memory(self.root).select("売り子")))
        self.assertEqual(self.memory("rebuild-index")["indexed_user_rules"], 2)
        self.assertTrue(self.memory("status")["user_index_used"])
        self.assertNotIn("本作译法".encode(), index_path().read_bytes())
        for backend, url in [("mcp", "http://localhost:8888"), ("openai", "https://remote.invalid/v1")]:
            self.assertEqual({r.layer for r in memory_for(self.root, dict(backend=backend, base_url=url)).rules},
                             {"builtin"})
        with patch.object(tr, "post_json", side_effect=translator) as tm, \
                patch.object(qc, "post_json", return_value=reply([])) as qm:
            invoke(tr, *self.translation)
            invoke(qc, *self.quality)
            for model in (tm, qm):
                prompt = model.call_args.args[2]["messages"][0]["content"]
                self.assertIn("本作译法", prompt)
                self.assertIn("句子要短些", prompt)
                for forbidden in ("未通过", "个人译法", "待审内容", "作品笔记", "example.org"):
                    self.assertNotIn(forbidden, prompt)
                model.reset_mock()
            for file in [self.root / "qc_report_chunks/plan.json", Path(str(self.zh_file) + ".translate_plan.json")]:
                self.assertIn("memory_ids", file.read_text())
                self.assertNotIn("本作译法", file.read_text())
            with (self.user / "references/terms.md").open("a") as out:
                out.write("\nコーヒー → 咖啡\n")
            self.assertFalse(self.memory("status")["user_index_used"])
            invoke(tr, *self.translation)
            invoke(qc, *self.quality)
            tm.assert_not_called()
            qm.assert_not_called()
            rules[0]["value"] = "新的本作译法"
            write_json(local, {"version": 1, "rules": rules})
            self.assertEqual(cli.status(self.root)["next"], "translate")
            invoke(tr, *self.translation)
            invoke(qc, *self.quality)
            self.assertGreater(tm.call_count, 0)
            self.assertGreater(qm.call_count, 0)

    def test_remote_requests_do_not_contain_private_rules(self):
        self.confirm("--reuse-existing-asr", "--translate-base-url", "https://remote.invalid/v1",
                     "--qc-base-url", "https://remote.invalid/v1")
        self.ja_file.write_text(JA.replace("はい", "売り子", 1))
        for directory, text in [(self.root / "learning", "本作记忆"), (self.user, "个人提示")]:
            write_json(directory / "memory.json", {"version": 1, "rules": [
                dict(kind="style", value=text, status="confirmed")]})
        with patch.object(tr, "post_json", side_effect=translator) as translate, \
                patch.object(qc, "post_json", return_value=reply([])) as quality:
            invoke(tr, *self.translation)
            invoke(qc, *self.quality)
            for model in (translate, quality):
                self.assertIn("看摊", str(model.call_args_list))
                self.assertNotIn("本作记忆", str(model.call_args_list))
                self.assertNotIn("个人提示", str(model.call_args_list))

    def test_pending_sections_and_midrun_updates(self):
        self.confirm("--reuse-existing-asr")
        self.ja_file.write_text(JA)
        terms = self.user / "references/terms.md"
        terms.parent.mkdir(parents=True)
        terms.write_text("# 待审核\n## はい\n推荐译法：未批准\n# 已批准\nはい → 用户习惯\n")
        self.assertEqual(self.memory("status")["rules"]["user"], 1)
        def changing(*args):
            terms.write_text("はい → 修改后的用词\n")
            return translator(*args)
        with patch.object(tr, "post_json", side_effect=changing), self.assertRaisesRegex(SystemExit, "Memory changed"):
            invoke(tr, *self.translation)
        self.assertFalse(self.zh_file.exists())
        self.assertEqual(self.memory("search", "--query", "はい")["hits"][0]["value"], "修改后的用词")

    def test_memory_exchange_is_scoped_and_import_needs_review(self):
        self.assertFalse(self.memory("status")["user_index_used"])
        self.assertFalse(self.user.exists())
        data = {"version": 1, "rules": [
            dict(kind="term", key="はい", value="好啊", status="confirmed"),
            dict(kind="term", key="はい", value="本轨", status="confirmed", track="a"),
            dict(kind="style", value="未通过", status="pending")]}
        write_json(self.user / "memory.json", data)
        path = self.work / "exchange.json"
        self.assertEqual(self.memory("export", "--file", path)["exported_user_rules"], 1)
        with self.assertRaises(SystemExit):
            self.memory("export", "--file", path)
        with patch.dict(os.environ, ASMR_SUBTITLE_LEARNING_DIR=str(self.work / "other")):
            staged = self.memory("import", "--file", path)
            self.memory("import", "--file", path)
            self.assertEqual(self.memory("review")["pending_count"], 1)
            self.assertEqual(self.memory("status")["rules"]["user"], 0)
            packet = Path(staged["packet"])
            review = read_json(packet)
            review["candidates"][0].update(evidence_level="confirmed", decision="approve")
            write_json(packet, review)
            queue.apply_approved(packet)
            self.assertEqual(self.memory("status")["rules"]["user"], 1)
            self.assertEqual(self.memory("review")["pending_count"], 0)
            write_json(path, {"version": 1, "rules": [{"kind": "style", "key": "", "value": "ok\nhidden"}]})
            with self.assertRaises(SystemExit):
                self.memory("import", "--file", path)
            self.memory("rebuild-index")
            index_path().write_bytes(b"invalid")
            self.assertEqual(self.memory("status")["rules"]["user"], 1)

    def test_draft_tier_and_risk_dependencies(self):
        profile = self.imported("--quality-mode", "draft", "--output-format", "both")
        self.assertEqual(profile["stages"]["qc"]["tier"], "two-pass")
        self.assertEqual(records.read_config(self.root)["settings"]["output_format"], "both")
        with patch.object(qc, "post_json") as model, self.assertRaises(SystemExit):
            invoke(qc, *self.quality, "--qc-tier", "light")
        model.assert_not_called()
        rule = dict(name="demo", pattern="你好", problem="p", suggestion="s")
        write_json(self.user / "data/subtitle_risk_patterns.local.json", {"version": 1, "patterns": [rule]})
        self.assertEqual(cli.status(self.root)["next"], "validate")
        self.assertEqual(self.resume(), "qc")
        self.assertEqual(len(read_json(self.root / "risk_report.json")), 3)
        invoke(qc, *self.quality, "--plan-only")
        chunks = read_json(self.root / "qc_report_chunks/plan.json")["files"][self.ja_file.name]["chunks"]
        self.assertTrue(any(c["pass"] == "deep" for c in chunks))

    def test_preview_is_bound_and_partial_apply_recovers(self):
        self.imported()
        issues = [{"i": 1, "problem": "错译", "suggest": "好的"}]
        with patch.object(qc, "post_json", return_value=reply(issues)):
            invoke(qc, *self.quality[:-4])
        self.resume()
        review = self.root / "qc_review_items.json"
        rows = read_json(review)
        rows[0].update(decision="accept", replacement="好的", decision_reason="调整语义",
                       evidence_level="ja_context_confirmed", evidence_summary="日文はい表示肯定")
        write_json(review, rows)
        self.assertEqual(self.resume(), "apply")
        rows[0]["replacement"] = "是的"
        write_json(review, rows)
        with self.assertRaises(SystemExit):
            self.resume("--apply")
        self.assertEqual(self.zh_file.read_text(), ZH)
        self.resume()
        def interrupted(path, data):
            if path.name == "qc_applied.json":
                raise InterruptedError("simulated")
            write_json(path, data)
        with patch.object(cli, "write_json", side_effect=interrupted), self.assertRaises(SystemExit):
            self.resume("--apply")
        self.assertEqual(self.zh_file.read_text().splitlines()[2], "是的")
        self.assertEqual(cli.status(self.root)["reason"], "interrupted_apply")
        self.assertEqual(self.resume("--apply"), "validate")
        self.assertEqual(self.resume(), "export")

    def test_quality_format_and_flags_have_separate_dependencies(self):
        self.ja_file.write_text(JA)
        self.confirm("--reuse-existing-asr")
        original = cli.tool
        def offline(name, *args, **kwargs):
            if name == "prepare_model_stage":
                return ""
            if name in ("translate_srt_omlx", "qc_srt_omlx"):
                return invoke(tr if name.startswith("translate") else qc, *args)
            return original(name, *args, **kwargs)
        with patch.object(cli, "tool", side_effect=offline), patch.object(tr, "post_json", side_effect=translator), \
                patch.object(qc, "post_json", return_value=reply([])):
            self.assertEqual(self.resume("--until-review"), "export")
        self.assertEqual(self.resume("--finalize"), "learning")
        self.assertEqual(self.resume("--learning", "skip"), "done")
        self.confirm("--reuse-existing-asr", "--output-format", "both")
        self.assertEqual(cli.status(self.root)["next"], "export")
        self.assertEqual(self.resume("--finalize"), "learning")
        self.assertEqual(self.resume("--learning", "skip"), "done")
        log = (self.root / "learning/work_record.md").read_text()
        self.assertIn("输出格式：both", log)
        self.assertEqual(log.count("输出格式"), 2)
        write_json(Path(str(self.zh_file) + ".flags.json"), {"1": ["asr_uncertain"]})
        self.assertEqual(cli.status(self.root)["next"], "qc")
        with self.assertRaises(SystemExit):
            self.resume()
        self.assertTrue((self.root / "qc_review_items.json").is_file())
        with patch.object(cli, "tool", side_effect=offline), patch.object(qc, "post_json", return_value=reply([])):
            self.assertEqual(self.resume("--archive-review"), "review")
        self.assertEqual(len(list((self.root / "qc_history").glob("*/manifest.json"))), 1)

    def test_fixed_chunks_only_rerun_changed_context(self):
        self.confirm("--reuse-existing-asr")
        calls = []
        with patch.object(tr, "post_json", side_effect=translator) as model:
            for change in (False, False, True):
                cues = [Subtitle(i, timedelta(seconds=i-1), timedelta(seconds=i),
                                 "いいえ" if change and i == 25 else "はい") for i in range(1, 51)]
                self.ja_file.write_text(compose_srt_text(cues), encoding="utf-8")
                model.reset_mock()
                invoke(tr, *self.translation)
                calls.append(model.call_count)
        self.assertEqual(calls, [50, 0, 5])
        self.confirm("--reuse-existing-asr", "--quality-mode", "premium")
        self.assertEqual(cli.status(self.root)["next"], "translate")
        self.zh_file.write_text(self.zh_file.read_text().replace("你好", "手改", 1))
        self.assertEqual(cli.status(self.root)["next"], "confirm-translation")

    def test_window_overlap_keeps_single_sided_and_true_repetition(self):
        a, b = build_segments(18, segment_sec=10, overlap_sec=2)
        left = [dict(start=0, end=1, text="A"), dict(start=8.8, end=9.4, text="B")]
        right = [dict(start=0.6, end=1.2, text="B"), dict(start=4, end=5, text="C")]
        def merge(rows):
            return merge_windows([(a, left), (b, rows)], 18)
        self.assertEqual(merge(right)["text"], "ABC")
        self.assertEqual(merge(right[1:])["text"], "ABC")
        self.assertTrue(merge(right[1:])["join_review"])
        right.insert(1, dict(start=1.5, end=1.9, text="B"))
        self.assertEqual(merge(right)["text"], "ABBC")

    def test_concurrent_queue_and_retry(self):
        target = self.user / "review_queue/index.json"
        barrier = threading.Barrier(2)
        def enqueue(i):
            root = self.work / f"work{i}"
            barrier.wait(timeout=5)
            for _ in range(2):
                queue.append_queue_json(target, dict(work_id=str(i), project_root=str(root)),
                                        root / "packet.md", root / "packet.json", "user-review")
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(enqueue, [1, 2]))
        self.assertEqual(sorted(r["work_id"] for r in read_json(target)), ["1", "2"])
        self.assertEqual(target.with_suffix(".md").read_text().count("pending_review"), 2)

    def test_delivery_plan_is_readonly_and_catches_narrowing(self):
        self.pair()
        out = self.work / "subtitles"
        args = ([self.zh_file], self.zh, out)
        preview = export.preview_delivery(*args, "both")
        self.assertEqual(preview["targets"], {"a.zh.srt": "create", "a.zh.vtt": "create"})
        self.assertFalse(out.exists())
        self.assertFalse(list(self.work.glob(".subtitles.*")))
        export.export_files(*args, "both", True)
        with self.assertRaisesRegex(ValueError, "outside the new scope"):
            export.preview_delivery(*args, "srt")
        self.assertEqual(set(export.preview_delivery(*args, "both")["targets"].values()), {"keep"})

    def test_changed_endpoint_drops_inherited_model_class(self):
        from manage_model_profile import merge_run_profile
        old = {"stages": {"translate": {"model": "same", "base_url": "http://localhost:1",
                                        "model_class": "non_reasoning_instruct"}}}
        new = {"stages": {"translate": {"model": "same", "base_url": "http://localhost:2"}}}
        merged = merge_run_profile(old, new)
        self.assertEqual(merged["stages"]["translate"]["model_class"], "unknown")
        self.assertTrue(merged["stages"]["translate"]["behavior_probe_required"])

    def test_export_journal_resumes_without_overwriting_edits(self):
        self.pair()
        out = self.work / "subtitles"
        write = export.write_text_atomic
        def interrupt(path, data):
            if path.suffix == ".vtt":
                raise InterruptedError("stop after first output")
            write(path, data)
        args = ([self.zh_file], self.zh, out, "both", True)
        with patch.object(export, "write_text_atomic", side_effect=interrupt), self.assertRaises(InterruptedError):
            export.export_files(*args)
        target = out / "a.zh.srt"
        before = target.read_bytes()
        target.write_text("edited")
        with self.assertRaises(ValueError):
            export.export_files(*args)
        self.assertEqual(target.read_text(), "edited")
        target.write_bytes(before)
        export.export_files(*args)
        self.assertTrue((out / "a.zh.vtt").is_file())
        self.assertFalse((self.work / ".subtitles.subtitle_exports.pending.json").exists())

    def test_script_channel_and_join_evidence_only_trigger_review(self):
        import compare_asr_to_script as compare
        from qc_evidence import listening_report
        self.confirm("--reuse-existing-asr")
        self.ja_file.write_text(JA.replace("はい", "まったくちがう", 1))
        self.zh_file.write_text(ZH)
        self.resume("--accept-existing-translation")
        self.assertEqual(self.resume(), "qc")
        source = self.work / "script.html"
        source.write_text("<head><title>hidden</title></head><p>林の中の小さな家</p><script>hidden</script>")
        self.assertNotIn("hidden", str(compare.script_blocks(source)))
        report = self.root / "asr_vs_script_report.md"
        invoke(compare, "--script", source, "--asr-dir", self.asr, "--out", report)
        data = read_json(report.with_suffix(".json"))
        self.assertEqual(data["tracks"]["a"]["candidates"][0]["index"], 1)
        self.assertNotIn("林の中", str(data))
        sha = file_digest(self.ja_file)
        channel = self.root / "channel_recovery/a/channel_activity_candidates.json"
        write_json(channel, {"main_asr_sha256": sha, "candidates": [
            dict(start_seconds=2, end_seconds=2.5, side_hint="left", confidence="high"),
            dict(start_seconds=4, end_seconds=5, side_hint="right", confidence="medium")]})
        write_json(self.asr / "asr_manifest.json", {"entries": {str(self.ja_file): {
            "srt_sha256": sha, "join_review": [dict(start=1.1, end=1.9)]}}})
        self.assertEqual(cli.status(self.root)["next"], "validate")
        self.assertEqual(self.resume(), "qc")
        focus = read_json(self.root / "listening_review.json")["tracks"]["a"]
        self.assertEqual(focus["indexes"], [1, 2, 3])
        self.assertEqual(focus["items"][-1]["indexes"], [])
        self.assertEqual(focus["items"][-1]["side"], "right")
        with patch.object(qc, "post_json", return_value=reply([])) as model:
            invoke(qc, *self.quality)
            self.assertTrue(any("深 QC" in str(c) for c in model.call_args_list))
            self.assertNotIn("林の中", str(model.call_args_list))
        self.assertEqual(self.zh_file.read_text(), ZH)
        self.ja_file.write_text(JA)
        result = listening_report(self.root, [self.ja_file])
        self.assertEqual(result["count"], 0)
        self.assertEqual(len(result["stale"]), 3)
        source = self.work / "script.txt"
        source.write_text("はい")
        invoke(compare, "--script", source, "--asr-dir", self.asr, "--out", report, "--skip-track", "a")
        self.assertEqual(read_json(report.with_suffix(".json"))["tracks"]["a"]["status"], "not_applicable")

    def test_three_tracks_one_load_and_fast_status(self):
        for name in ("b.wav", "c.wav"):
            t.wav(self.work / name)
        profile = self.confirm("--asr-backend", "python-whisper", "--asr-base-url", "", "--asr-model", "mock")
        fake = MagicMock()
        fake.load_model.return_value.transcribe.return_value = t.TRANSCRIPT
        def dispatch(name, *args):
            self.assertEqual(name, "transcribe_whisper")
            return invoke(transcribe_whisper, *args)
        with patch.dict(sys.modules, whisper=fake), patch.object(cli, "tool", side_effect=dispatch) as worker:
            cli.run_asr(self.root, profile, self.asr, SimpleNamespace(segment_sec=0, overlap_sec=None))
        self.assertEqual((worker.call_count, fake.load_model.call_count), (1, 1))
        with patch.object(planner, "file_digest", wraps=file_digest) as reader:
            self.assertEqual(cli.status(self.root, fast=True)["next"], "translate")
            self.assertFalse(any(c.args[0].suffix == ".wav" for c in reader.call_args_list))
            cli.status(self.root)
            self.assertEqual(sum(c.args[0].suffix == ".wav" for c in reader.call_args_list), 3)
