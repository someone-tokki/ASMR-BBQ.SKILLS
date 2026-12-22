"""Offline workflow regressions. Inputs, model replies and all outputs are temporary."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import batch_transcribe_mlx
import batch_translate_srt_omlx as batch
import check_environment as env
import check_preflight
import export_final_subtitles as export
import manage_model_profile as models
import manage_shared_corpus_review as learning
import prepare_asr_audio_cache as cache
import prepare_model_stage
import prepare_run_profile as prepare
import qc_srt_omlx as qc
import render_preflight_questionnaire as questionnaire
import resolve_asr_route as route
import resolve_wav_only_asr_tracks as resolver
import scan_audio_scope
import scan_subtitle_risks as risk
import select_asr_audio_source as selector
import transcribe_mlx
import transcribe_openai_audio as audio_api
import translate_srt_omlx as tr
import validate_subtitles as validation
from subtitle_io import parse_srt_text
from workflow_io import read_json, write_json

JA = "1\n00:00:00,000 --> 00:00:01,000\nはい\n\n2\n00:00:01,000 --> 00:00:02,000\nはい\n\n3\n00:00:02,000 --> 00:00:03,000\nはい\n"
ZH = JA.replace("はい", "你好")
TRANSCRIPT = {"segments": [{"start": i, "end": i+1, "text": "はい"} for i in range(3)]}


def invoke(module, *args, expect=0):
    stream = io.StringIO()
    with patch.object(sys, "argv", [module.__name__, *map(str, args)]), contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
        status = module.main()
    if status != expect:
        raise AssertionError((status, stream.getvalue()))
    return stream.getvalue()


def wav(path, seconds=3):
    path.parent.mkdir(exist_ok=True, parents=True)
    with wave.open(str(path), "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", ""))
        audio.writeframes(bytes(int(seconds * 32000)))
    return path


def reply(obj):
    return {"choices": [{"message": {"content": json.dumps(obj, ensure_ascii=False)}}]}


def translator(url, key, payload, timeout):
    content = payload["messages"][1]["content"]
    data = json.loads(content[content.index('{\n  "context_before"'):])
    return reply([{"i": row["i"], "zh": "你好"} for row in data["target_items"]])


class Workflow(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()
        self.root = self.work / "subtitle_project"
        self.asr = self.root / "asr"
        self.zh = self.root / "srt_work"
        for directory in (self.asr, self.zh):
            directory.mkdir(parents=True)
        self.user = self.work / "user"
        env_patch = patch.dict(os.environ, ASMR_SUBTITLE_LEARNING_DIR=str(self.user))
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.audio = wav(self.work / "a.wav")
        self.ja_file = self.asr / "a.ja.asr.srt"
        self.zh_file = self.zh / "a.zh.srt"
        self.out = self.root / "qc_report.json"
        self.gate = ["--project-root", self.root]
        self.translation = [self.ja_file, self.zh_file, *self.gate, "--chunk-mode", "fixed", "--chunk-size", 1]
        self.quality = ["--asr-dir", self.asr, "--zh-dir", self.zh, "--out", self.out, *self.gate,
                        "--chunk-mode", "fixed", "--chunk-size", 1]
        self.asr_args = [self.audio, "--out-dir", self.asr, *self.gate]

    def confirm(self, *options, scope="all", selected=()):
        inventory = scan_audio_scope.scan(self.work)
        sources = selector.build_report([self.work])
        mapping = resolver.build_report(inventory, sources, scope=scope, selected_files=list(selected), selected_dirs=[])
        write_json(self.root / "audio_scope_report.json", inventory)
        write_json(self.root / "audio_source_report.json", sources)
        write_json(self.root / "wav.json", mapping)
        questions = self.root / "preflight_questionnaire.md"
        questions.write_text(questionnaire.render(self.root, self.work, inventory, sources, {}))
        invoke(prepare, self.root, "--confirmed", "--confirmation-source", "explicit_user",
               "--preflight-questions-presented", "--preflight-questionnaire", questions,
               "--scope", scope, "--audio-scope-report", self.root / "audio_scope_report.json",
               "--asr-backend", "local-asr-api", "--asr-base-url", "http://localhost:8090/v1",
               "--asr-model", "asr", "--translate-model", "translation", "--qc-model", "quality",
               "--wav-only-asr-report", self.root / "wav.json", "--wav-only-asr-strategy", "original_wav",
               *[arg for name in selected for arg in ["--selected-audio-file", name]],
               *[arg for name in questionnaire.REQUIRED_ITEMS for arg in ["--confirmed-item", name]],
               "--overwrite", *options)
        profile = check_preflight.load_profile(self.root)
        self.assertFalse(check_preflight.validate(profile, "all"))
        return profile

    def pair(self):
        self.ja_file.write_text(JA)
        self.zh_file.write_text(ZH)

    def test_gates_before_calls(self):
        wav(self.work / "b.wav")
        self.confirm(scope="selected_files", selected=["a.wav"])
        with patch.object(audio_api, "transcribe") as model:
            for change in (["--model", "other"], ["--base-url", "http://other.invalid"]):
                with self.assertRaises(SystemExit):
                    invoke(audio_api, *self.asr_args, *change)
            with self.assertRaises(SystemExit):
                invoke(audio_api, self.work, *self.asr_args[1:])
            self.confirm("--reuse-existing-asr")
            with self.assertRaises(SystemExit):
                invoke(audio_api, *self.asr_args)
            model.assert_not_called()
        for module, args in ((transcribe_mlx, [self.audio]), (batch_transcribe_mlx, ["--audio-dir", self.work])):
            with self.assertRaises(SystemExit):
                invoke(module, *args, "--out-dir", self.asr)

    def test_draft_and_mcp(self):
        self.pair()
        profile = self.confirm("--quality-mode", "draft", "--qc-backend", "off",
                               "--translate-backend", "mcp", "--translate-tool", "local.translate")
        self.assertEqual(profile["stages"]["translate"]["base_url"], "")
        with patch.object(qc, "post_json") as model, self.assertRaises(SystemExit):
            invoke(qc, *self.quality)
        model.assert_not_called()
        with self.assertRaises(SystemExit):
            invoke(tr, *self.translation)

    def test_profile_override_and_integrity(self):
        self.confirm()
        write_json(self.root / "project_config.json", {"models": {"qc_model": "old"}})
        actual = models.resolve_stage(models.load_effective_profile(self.root), "qc")
        self.assertEqual(actual["model"], "quality")
        path = self.root / "run_profile.json"
        data = read_json(path)
        data["stages"]["asr"]["model"] = "replacement"
        write_json(path, data)
        self.assertTrue(check_preflight.validate(check_preflight.load_profile(self.root), "asr"))

    def test_duplicate_stems_and_media_change(self):
        wav(self.work / "bonus/a.wav")
        wav(self.work / "._hidden.wav")
        profile = self.confirm()
        self.assertEqual(len({t["stem"] for t in profile["tracks"]}), 2)
        with patch.object(audio_api, "transcribe", return_value=TRANSCRIPT) as model:
            for _ in range(2):
                invoke(audio_api, self.work, *self.asr_args[1:], "--recursive")
            self.assertEqual(model.call_count, 2)
            self.assertEqual(len(list(self.asr.glob("*.srt"))), 2)
            wav(self.audio, 4)
            invoke(audio_api, *self.asr_args)
            self.assertEqual(model.call_count, 3)

    def test_empty_asr_and_bad_segment_lengths(self):
        self.confirm()
        for response in ({"text": "hello"}, {}, {"segments": []}):
            with patch.object(audio_api, "transcribe", return_value=response), self.assertRaises(ValueError):
                invoke(audio_api, *self.asr_args)
        self.assertFalse(self.ja_file.exists())
        self.ja_file.write_text("")
        self.assertFalse(route.existing_asr_files([self.asr]))
        for length, overlap in [(8, 8), (4, 5), (0, 0), (8, -1), (float("nan"), 0)]:
            with self.assertRaises(ValueError):
                cache.build_segments(20, segment_sec=length, overlap_sec=overlap)

    def test_translation_cache_and_edits(self):
        self.confirm()
        self.ja_file.write_text(JA)
        write_json(Path(str(self.zh_file) + ".partial.json"), {"1": "旧稿"})
        with patch.object(tr, "post_json", side_effect=[reply([{"i": 1, "zh": "你好"}]), RuntimeError("interrupt")]):
            with self.assertRaises(RuntimeError):
                invoke(tr, *self.translation)
        self.assertFalse(self.zh_file.exists())
        with patch.object(tr, "post_json", side_effect=translator) as model:
            invoke(tr, *self.translation, "--plan-only")
            self.assertEqual(len(read_json(Path(str(self.zh_file)+".translate_plan.json"))["chunks"]), 3)
            for args, n in [([], 2), ([], 2), (["--force"], 5), (["--no-resume"], 8)]:
                invoke(tr, *self.translation, *args)
                self.assertEqual(model.call_count, n)
                self.assertEqual(self.zh_file.read_text(), ZH)
            self.zh_file.write_text(ZH.replace("你好", "手工"))
            with self.assertRaises(SystemExit):
                invoke(tr, *self.translation)
            self.assertIn("手工", self.zh_file.read_text())

    def test_strict_outputs(self):
        for rows in ([{"i": 1, "zh": None}], [{"i": 2, "zh": "x"}], [{"i": 1, "zh": "x"}]*2):
            with self.assertRaises(ValueError):
                tr.validated_translation(rows, [1])
        self.confirm()
        self.pair()
        with patch.object(qc, "post_json", return_value=reply({"error": []})), patch.object(tr.time, "sleep"):
            with self.assertRaises(ValueError):
                invoke(qc, *self.quality)
        self.assertFalse(self.out.exists())

    def test_resume_qc_and_isolated_plan(self):
        self.confirm()
        self.pair()
        write_json(self.out, {"old": []})
        with patch.object(qc, "post_json", side_effect=[reply([]), RuntimeError("interrupt")]):
            with self.assertRaises(RuntimeError):
                invoke(qc, *self.quality)
        invoke(qc, *self.quality, "--plan-only")
        self.assertEqual(read_json(self.out), {"old": []})
        with patch.object(qc, "post_json", return_value=reply([])) as model:
            invoke(qc, *self.quality)
            self.assertEqual(model.call_count, 2)
            invoke(qc, *self.quality, "--force")
            self.assertEqual(model.call_count, 5)
        manifest = read_json(qc.default_chunk_dir(self.out) / "manifest.json")
        self.assertEqual([i for c in manifest["files"][self.ja_file.name]["chunks"]
                          for i in c["target_indexes"]], [1,2,3])

    def test_validate_export_and_conflicts(self):
        final = self.work / "subtitles"
        self.pair()
        invoke(export, self.zh, final, "--format", "both")
        self.assertFalse(validation.check_final_dir(final, expected={"a": self.zh_file}, output_format="both"))
        extra = self.work / "other"
        extra.mkdir()
        (extra / self.zh_file.name).write_text(JA)
        with self.assertRaises(ValueError):
            invoke(export, extra, final, "--overwrite")
        (final / "a.zh.vtt").write_text("WEBVTT\n")
        self.assertTrue(validation.check_final_dir(final))
        self.ja_file.write_text("")
        self.zh_file.write_text("")
        self.assertTrue(validation.check_pairs(self.asr, self.zh))

    def test_queue_and_risk_rules(self):
        packet = self.root / "review.json"
        candidate = {"id":"1","decision":"approve","target":"terms","evidence_level":"confirmed","proposed_entry":"例子"}
        write_json(packet, {"work":{"work_id":"a"}, "candidates":[candidate, {"id":"2","decision":"pending"}]})
        for _ in range(2):
            report = learning.apply_approved(packet, user_learning_dir=self.user)
            self.assertEqual(report["status"], "pending_review")
            self.assertEqual(len(report["applied"]), 1)
        path = self.user / "data/subtitle_risk_patterns.local.json"
        write_json(path, [])
        rule = {"name":"sample", "pattern":"abc", "suggestion":"改", "problem":"例"}
        learning.append_risk_pattern_once(path, {"proposed_json":rule})
        self.assertEqual(risk.load_patterns_from_file(path)[0].name, "sample")
        with self.assertRaises(ValueError):
            learning.append_risk_pattern_once(path, {"proposed_json":dict(rule, name="bad",pattern="[")})
        self.assertEqual(len(risk.load_patterns_from_file(path)), 1)

    def test_skip_api_and_secret(self):
        with patch.object(env, "probe_audio_transcriptions") as probe, patch.object(env, "check_dependency_install_plan", return_value=[]):
            invoke(env, "--skip-api")
            probe.assert_not_called()
        self.confirm()
        self.ja_file.write_text(JA)
        self.zh_file.write_text("")
        with patch.object(batch.subprocess, "run") as runner:
            invoke(batch, "--input-dir", self.asr, "--output-dir", self.zh, "--api-key", "test-secret", *self.gate)
        self.assertNotIn("test-secret", runner.call_args.args[0])
        self.assertEqual(runner.call_args.kwargs["env"]["TRANSLATE_API_KEY"], "test-secret")


    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg unavailable")
    def test_segment_restart(self):
        wav(self.audio, 5)
        self.confirm()
        options = [*self.asr_args, "--segment-sec", 3, "--overlap-sec", 1]
        with patch.object(audio_api, "transcribe", side_effect=[TRANSCRIPT, RuntimeError("interrupt")]):
            with self.assertRaises(RuntimeError):
                invoke(audio_api, *options)
        self.assertFalse(self.ja_file.exists())
        with patch.object(audio_api, "transcribe", return_value=TRANSCRIPT) as model:
            invoke(audio_api, *options)
            self.assertEqual(model.call_count, 1)
        cues = parse_srt_text(self.ja_file.read_text())
        self.assertEqual([c.start.total_seconds() for c in cues], [0,1,2,3,4])

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg unavailable")
    def test_cleanup_only_generated(self):
        self.confirm("--wav-only-asr-strategy", "mp3_cache")
        prepared = self.root / "asr_prepared"
        record = cache.prepare_file(self.audio, prepared, segment_sec=20, overlap_sec=1,
                                    normalize=True, output_format="mp3", force=False)
        path = Path(record["normalized_audio"])
        self.assertEqual(record["normalized_audio"], path.resolve().as_posix())
        cached = cache.prepare_file(self.audio, prepared, segment_sec=20, overlap_sec=1,
                                    normalize=True, output_format="mp3", force=False)
        self.assertEqual(cached["normalize_status"], "cached")
        unknown = path.parent / "normalized_16k_original.mp3"
        unknown.write_bytes(path.read_bytes())
        with patch.object(audio_api, "transcribe", return_value=TRANSCRIPT) as model:
            with self.assertRaisesRegex(SystemExit, "Unverified ASR cache"):
                invoke(audio_api, unknown, *self.asr_args[1:])
            model.assert_not_called()
            invoke(audio_api, path, *self.asr_args[1:])
        self.assertTrue(self.ja_file.is_file())
        invoke(cache, self.work, "--cache-dir", prepared, "--cleanup-mp3")
        self.assertTrue(unknown.is_file())
        self.assertFalse(path.exists())

    def test_checks_and_json_probe(self):
        import probe_chat_model_behavior as behavior
        bad = {"status":"ok", "response":{}, "style":"json", "raw_preview":"{bad}", "elapsed_sec":1}
        self.assertNotEqual(behavior.classify([bad], max_reasonable_sec=2)[0], "ok_for_translation")
        self.confirm()
        with patch.object(prepare_model_stage, "request_json", return_value={"data":[{"id":"translation"}]}) as req, \
             patch.object(prepare_model_stage, "behavior_probe_check") as probe:
            invoke(prepare_model_stage, self.root, "translate", "--skip-chat-probe")
            self.assertEqual(req.call_count, 1)
            req.side_effect = [{"data":[{"id":"translation"}]}, {}]
            invoke(prepare_model_stage, self.root, "translate", expect=1)
            probe.assert_not_called()
        self.assertFalse(route.local_url("https://other.invalid/v1"))
        self.assertNotIn(401, route.ASR_ENDPOINT_EXISTS_CODES)

    def test_cli_workflow(self):
        import asmr_subtitle as cli
        invoke(cli, "init", self.work)
        with patch.object(sys.stdin, "isatty", return_value=False):
            invoke(cli, "run", self.work, "--interactive")
        answers = read_json(self.root / "answers.template.json")
        answers.update(confirmed=True, scope="all", output_format="both", quality_mode="standard",
                       wav_only_strategy="original_wav")
        for key, settings in answers["stages"].items():
            settings.update(backend="local-asr-api" if key=="asr" else "openai-compatible",
                            model=key, base_url="http://localhost:8000/v1")
        path = self.root / "answers.json"
        write_json(path, answers)
        invoke(cli, "run", self.work, "--interactive", "--answers", path)
        self.assertEqual(cli.status(self.root)["next"], "asr")
        original = cli.tool

        def offline(name, *args, **kwargs):
            if name == "prepare_model_stage":
                return ""
            if name == "transcribe_openai_audio":
                return invoke(audio_api, *args)
            if name == "translate_srt_omlx":
                return invoke(tr, *args)
            if name == "qc_srt_omlx":
                return invoke(qc, *args)
            return original(name, *args, **kwargs)

        with patch.object(cli, "tool", side_effect=offline), \
                patch.object(audio_api, "transcribe", return_value=TRANSCRIPT), \
                patch.object(tr, "post_json", side_effect=translator), patch.object(qc,"post_json",return_value=reply([])):
            for step in ("translate", "validate", "qc", "review", "apply", "export"):
                invoke(cli, "resume", self.work)
                self.assertEqual(cli.status(self.root)["next"], step)
            invoke(cli, "resume", self.work, "--finalize")
            self.assertEqual(cli.status(self.root)["next"], "learning")
            invoke(cli, "resume", self.work, "--learning", "skip")
            self.assertEqual(cli.status(self.root)["next"], "done")
            self.assertTrue((self.work/"subtitles/a.zh.vtt").exists())
            self.assertFalse(self.user.exists())
            self.zh_file.write_text(ZH.replace("你好","修改"))
            self.assertEqual(cli.status(self.root)["next"], "validate")
            invoke(cli, "resume", self.work)
            self.assertEqual(cli.status(self.root)["next"], "qc")


    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools unavailable")
    def test_real_audio_preview_and_equivalent_mapping(self):
        wav(self.audio, 15)
        preview = self.work / "preview/a.mp3"
        good = self.work / "mp3/a.mp3"
        for path, duration in ((preview, 1), (good, 15)):
            path.parent.mkdir()
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(self.audio), "-t", str(duration),
                            "-ar", "44100", "-b:a", "192k", str(path)], check=True)
            inventory = scan_audio_scope.scan(self.work)
            source = selector.build_report([self.work])
            mapped = resolver.build_report(inventory, source, scope="all", selected_dirs=[], selected_files=[])
            if duration == 1:
                self.assertEqual([t["source"] for t in mapped["wav_only_tracks"]], ["a.wav"])
                self.assertEqual([t["source"] for t in mapped["native_mp3_tracks"]], ["preview/a.mp3"])
            else:
                self.assertFalse(mapped["wav_only_tracks"])
                self.assertEqual(mapped["native_mp3_tracks"][0]["asr_input"], "mp3/a.mp3")
        for pin in (True, False):
            if not pin:
                good.write_bytes(b"invalid" * 50000)
            mapped = resolver.build_report(inventory, selector.build_report([self.work]), scope="selected_dirs",
                                           selected_dirs=["."], selected_files=[], asr_source_explicit=pin)
            self.assertEqual(mapped["selected_file_count"], 1)
            self.assertEqual(mapped["wav_only_tracks"][0]["asr_input"], "a.wav")

    def test_time_gap_and_deep_budgets(self):
        from subtitle_chunking import chunk_summary, time_gap
        self.assertEqual(time_gap({"end":"00:00:03,100"}, {"start":"00:00:08,100"}), 5.0)
        pairs = [{"i":i, "ja":"a"*100, "zh":"b"*100} for i in (1, 2, 3)]
        args = argparse.Namespace(chunk_mode="dynamic", chunk_size=18, min_chunk_size=8, max_chunk_size=32,
                                  context_halo=2, deep_neighbor_window=1, reuse_chunk_boundaries=True,
                                  hard_chars=300, target_chars=200)
        plan = qc.build_qc_plan(pairs, qc_tier="two-pass", flags={}, previous_manifest={}, file_name="a", args=args)
        self.assertEqual([name for name, _ in plan], ["light","deep"])
        for _, chunks in plan:
            self.assertEqual([chunk_summary(c)["chars"] for c in chunks], [201]*3)
            self.assertEqual(chunks[1].context_after[0]["i"], 3)

    def test_queue_scope_and_evidence(self):
        for number, level in enumerate(["confirmed", "project-only", "confirmed"]):
            packet = self.root / f"packet{number}.json"
            row = {"id":"1", "target":"terms", "proposed_entry":f"term{number}", "decision":"approve", "evidence_level":level}
            write_json(packet, {"work":{"work_id":str(number)}, "candidates":[row]})
            learning.apply_approved(packet, user_learning_dir=self.user)
        terms = (self.user / "references/terms.md").read_text()
        self.assertIn("term0", terms)
        self.assertIn("term2", terms)
        self.assertNotIn("term1", terms)

    def test_repair_guard_and_learning_record(self):
        import repair_asr_timestamps as repair
        import update_learning_library as update
        self.pair()
        self.ja_file.write_text(JA.replace("00:00:01,000\nはい", "00:00:01,050\nはい"))
        original = self.ja_file.read_bytes()
        invoke(repair, self.asr, "--mode", "fix", "--backup-dir", self.root/"backup", expect=1)
        self.assertEqual(self.ja_file.read_bytes(), original)
        cfg = self.root / "project_config.json"
        write_json(cfg, {"work_id":"demo","paths":{"project_root":str(self.root)}})
        for flag in ("true", "false"):
            output = invoke(update, cfg, "--append-work-record")
            self.assertIn("work_record_appended="+flag, output)

    def test_channel_gaps_and_dominance(self):
        from detect_channel_activity import Frame, merge_active_frames
        def frame(t, active, side):
            return Frame(t, t+0.5, 0, 0, -30, -36, -30, 6, True, "strong", "a", active, side, 1.0, [])
        rows = [frame(0, True, "left"), frame(.5, False, "balanced"), frame(1, True, "left")]
        self.assertEqual(len(merge_active_frames(rows, merge_gap=.75, min_duration=1.0)), 1)
        self.assertEqual(merge_active_frames([frame(0, True, "balanced")], merge_gap=.75, min_duration=.25), [])

    def test_manifest_write_count(self):
        self.confirm()
        self.pair()
        with patch.object(qc, "post_json", return_value=reply([])), patch.object(qc, "write_json", wraps=write_json) as writer:
            invoke(qc, *self.quality)
        names = [call.args[0].name for call in writer.call_args_list]
        self.assertEqual(names.count("manifest.json"), 1)
        self.assertEqual(names.count("plan.json"), 1)

    def test_chunk_profile_uses_current_stage_only(self):
        import resolve_chunk_profile as chunks
        self.confirm()
        self.ja_file.write_text(JA)
        stage = self.root / "translate_stage.json"
        profile = self.root / "chunk_profile_translate.json"
        invoke(prepare_model_stage, self.root, "translate", "--skip-api", "--json-out", stage)
        invoke(chunks, self.root, "translate", "--model-stage-report", stage, "--json-out", profile)
        invoke(tr, *self.translation, "--chunk-profile", profile, "--plan-only")
        with self.assertRaises(SystemExit):
            invoke(chunks, self.root, "qc", "--model-stage-report", stage)
        data = read_json(profile)
        data["target"]["model"] = "other"
        write_json(profile, data)
        with self.assertRaises(SystemExit):
            invoke(tr, *self.translation, "--chunk-profile", profile)

    def test_environment_probes_once_and_no_remote_auto(self):
        write_json(self.root / "project_config.json", {"models":{"translate_base_url":"https://other.invalid/v1"}})
        probed = []
        def probe(url):
            probed.append(url)
            return {"ok":False,"base_url":url}
        with patch.object(env, "probe_audio_transcriptions", side_effect=probe), patch.object(env, "check_api", return_value=[]):
            invoke(env)
            self.assertEqual(len(probed), len(set(probed)))
            self.assertEqual(len(probed), 3)
            self.assertTrue(all(route.local_url(url) for url in probed))
        self.assertNotIn("https://other.invalid/v1", env.platform_asr_candidates(read_json(self.root/"project_config.json")))

    def test_qc_cache_and_local_error_do_not_retry_http(self):
        self.confirm()
        self.pair()
        def write(path, data):
            if path.name.startswith("light_file"):
                raise OSError("disk full")
            write_json(path, data)
        with patch.object(qc, "post_json", return_value=reply([])) as model, patch.object(qc, "write_json", side_effect=write):
            with self.assertRaises(OSError):
                invoke(qc, *self.quality)
            self.assertEqual(model.call_count, 1)
        self.assertFalse(self.out.exists())

    def test_readonly_plan_and_existing_subtitles(self):
        import asmr_subtitle as cli
        self.pair()
        self.confirm("--reuse-existing-asr")
        before = {p:p.stat().st_mtime_ns for p in self.root.rglob("*") if p.is_file()}
        result = json.loads(invoke(cli, "status", self.work, "--plan"))
        self.assertEqual(result["next"], "confirm-translation")
        self.assertEqual(result["plan"]["tracks"][0]["reason"], "reuse_existing")
        self.assertEqual(before, {p:p.stat().st_mtime_ns for p in self.root.rglob("*") if p.is_file()})
        invoke(cli, "resume", self.work, "--accept-existing-translation")
        self.assertEqual(cli.status(self.root)["next"], "validate")

if __name__ == "__main__":
    unittest.main()
