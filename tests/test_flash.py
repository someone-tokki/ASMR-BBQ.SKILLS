"""Offline contract tests. Exercise actual request builders and resume planning."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import struct
import sys
import unittest
from unittest.mock import patch
import wave

import test_pipeline as fixtures
from test_pipeline import invoke, reply, JA, ZH, read_json, write_json
import asmr_subtitle as cli
import composite_asr as secondary
import flash
import prepare_model_stage as stage
import qc_srt_omlx as qc
import translate_srt_omlx as tr
from qc_evidence import listening_report
from workflow_planner import status


def compact_response(url, key, body, timeout):
    data = json.loads(body["messages"][1]["content"].splitlines()[-1])
    return reply([{"i": row["i"], "zh": "晚安。"} for row in data["target_items"]])


def metered(rows, n):
    return {**reply(rows), "usage": {"completion_tokens_details": {"reasoning_tokens": n}}}


def stereo(path):
    with wave.open(str(path), "wb") as f:
        f.setparams((2, 2, 16000, 0, "NONE", ""))
        for second in range(12):
            left, right = (4200, 20) if 4 <= second < 6 else ((4000, 4000) if 8 <= second < 10 else (1, 1))
            f.writeframes(struct.pack("<hhhh", left, right, -left, -right)*8000)


SECOND = ["--secondary-asr-backend", "local-asr-api", "--secondary-asr-model", "second",
          "--secondary-asr-base-url", "http://127.0.0.1:8091/v1", "--confirmed-item", "composite_asr"]
FLASH = ["--quality-mode", "flash"]


class FlashTests(unittest.TestCase):
    setUp = fixtures.Workflow.setUp
    confirm = fixtures.Workflow.confirm
    pair = fixtures.Workflow.pair

    def test_old_profile_and_opt_in(self):
        old = self.confirm()
        self.assertNotIn("composite_asr", old)
        self.assertNotIn("flash", old["stages"]["translate"])
        new = self.confirm(*FLASH)
        self.assertEqual((new["chunk_preset"], new["stages"]["qc"]["tier"]), ("fast", "two-pass"))
        self.assertNotIn("composite_asr", new)
        for args in [FLASH + ["--qc-tier", "light"], FLASH + ["--qc-backend", "off"],
                     FLASH + ["--qc-backend", "mcp", "--qc-tool", "tool"],
                     ["--flash-reasoning", "budget"], SECOND[:-2],
                     SECOND + ["--secondary-asr-model", "asr"],
                     SECOND + ["--secondary-asr-base-url", "https://example.org/v1"],
                     SECOND + ["--secondary-asr-max-seconds", "0"]]:
            with self.subTest(args=args), self.assertRaises(SystemExit):
                self.confirm(*args)

    def test_probe_matches_production_and_detects_leak(self):
        self.confirm(*FLASH)
        self.ja_file.write_text(JA, encoding="utf-8")
        report = self.root / "stage.json"
        models = {"data": [{"id": "translation"}]}
        with patch.object(stage, "request_json", side_effect=[models, reply("OK")]), \
             patch.object(tr, "post_json", side_effect=compact_response) as send:
            invoke(stage, self.root, "translate", "--json-out", report)
            self.assertEqual(send.call_count, 1)
            self.assertIsNone(read_json(report)["target"]["behavior_probe"]["reasoning_tokens"])
            invoke(tr, *self.translation)
            self.assertEqual(send.call_args_list[0].args[2]["chat_template_kwargs"],
                             send.call_args_list[1].args[2]["chat_template_kwargs"])
            self.assertNotIn("thinking_budget", send.call_args.args[2])
        with patch.object(stage, "request_json", side_effect=[models, reply("OK")]), \
             patch.object(tr, "post_json", return_value=metered([{"i":1,"zh":"晚安。"}], 64)) as send:
            invoke(stage, self.root, "translate", "--json-out", report, expect=1)
            self.assertEqual(send.call_count, 1)
            self.assertEqual(read_json(report)["status"], "FAIL")

    def test_leak_aborts_and_does_not_log_generated_text(self):
        self.confirm(*FLASH)
        self.ja_file.write_text(JA, encoding="utf-8")
        bad = reply([{"i":1,"zh":"晚安。"}])
        bad["choices"][0]["message"]["reasoning_content"] = "private thinking"
        with patch.object(tr, "post_json", return_value=bad) as send:
            with self.assertRaises(flash.ReasoningLeak):
                invoke(tr, *self.translation)
            self.assertEqual(send.call_count, 1)
        self.assertFalse(self.zh_file.exists())
        log = (self.root / "flash_metrics.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("private thinking", log)
        self.assertTrue(json.loads(log)["reasoning_detected"])

    def test_truncated_translation_auto_split_and_cache_isolation(self):
        self.confirm(*FLASH)
        self.ja_file.write_text(JA, encoding="utf-8")
        def truncate(url, key, body, timeout):
            data = compact_response(url, key, body, timeout)
            if len(json.loads(data["choices"][0]["message"]["content"])) > 1:
                data["choices"][0]["finish_reason"] = "length"
            return data
        with patch.object(tr, "post_json", side_effect=truncate) as send:
            invoke(tr, self.ja_file, self.zh_file, *self.gate)
            self.assertEqual(send.call_count, 5)
            invoke(tr, self.ja_file, self.zh_file, *self.gate)
            self.assertEqual(send.call_count, 5)
        self.assertEqual(len(tr.checked_srt(self.zh_file)), 3)
        self.confirm()
        with patch.object(tr, "post_json", side_effect=fixtures.translator) as send:
            invoke(tr, self.ja_file, self.zh_file, *self.gate)
            self.assertEqual(send.call_count, 1)

    def test_metered_only_for_selected_risks_and_degrade(self):
        self.assertEqual(flash.level_for({1:["speaker_ambiguous"]}, [1]), 1)
        self.assertEqual(flash.level_for({1:["speaker_ambiguous","needs_context"]}, [1]), 2)
        self.assertEqual(flash.level_for({1:["speaker_ambiguous","asr_uncertain"]}, [1]), 0)
        runner = flash.Flash({"reasoning":"budget"})
        with patch.object(qc, "post_json", side_effect=[metered([], 0), metered([], 260), metered([], 0)]) as send:
            for phase in ("light", "deep"):
                qc.qc_chunk([{"i":1,"ja":"はい","zh":"好"}], [], [], url="mock", model="model",
                            api_key="", timeout=1, context="", qc_pass=phase, flash=runner,
                            reasoning_token_budget=0, level=1)
            self.assertEqual([c.args[2]["chat_template_kwargs"]["enable_thinking"] for c in send.call_args_list],
                             [False, True, False])
            self.assertEqual(send.call_args_list[1].args[2]["thinking_budget"], 256)
            self.assertFalse(runner.budgeted)
            self.assertEqual(send.call_args.args[2]["thinking_budget"], 0)

    def test_empty_length_stops_without_repeat(self):
        self.confirm(*FLASH)
        self.ja_file.write_text(JA, encoding="utf-8")
        empty = {"choices":[{"finish_reason":"length","message":{"content":None}}]}
        with patch.object(tr,"post_json",return_value=empty) as send:
            with self.assertRaises(flash.ReasoningLeak):
                invoke(tr,self.ja_file,self.zh_file,*self.gate)
        self.assertEqual(send.call_count,1)

    def test_unmetered_qc_stays_off(self):
        runner = flash.Flash({"reasoning":"budget"})
        with patch.object(qc, "post_json", return_value=reply([])) as send:
            for phase in ("light", "deep"):
                qc.qc_chunk([{"i":1,"ja":"はい","zh":"好"}], [], [], url="mock", model="model",
                            api_key="", timeout=1, context="", qc_pass=phase, flash=runner,
                            reasoning_token_budget=0, level=2)
        self.assertEqual([c.args[2]["thinking_budget"] for c in send.call_args_list], [0,0])

    def test_independent_windows_and_partial_retry(self):
        self.confirm(*FLASH, "--flash-reasoning", "budget")
        for path, msg in [(self.ja_file,"はい"), (self.zh_file,"好")]:
            path.write_text("".join(f"{i}\n00:00:{i-1:02},000 --> 00:00:{i:02},000\n{msg}\n\n"
                                    for i in range(1,31)), encoding="utf-8")
        write_json(Path(str(self.zh_file)+".flags.json"), {i:["needs_context"] for i in (5,15,25)})
        received = []
        def review(url, key, body, timeout):
            payload = json.loads(body["messages"][1]["content"].splitlines()[-1])
            if "windows" in payload:
                self.assertEqual(len(payload["windows"]), 3)
                self.assertEqual(body["thinking_budget"],256)
                received.append("packed")
                return metered([{"window":1,"issues":[]},
                                {"window":2,"issues":[{"i":5,"problem":"错窗","suggest":"越界"}]},
                                {"window":3,"issues":[]}], 10)
            if body["thinking_budget"]:
                received.append([r["i"] for r in payload["target_items"]])
            return metered([],0)
        with patch.object(qc,"post_json",side_effect=review) as send:
            invoke(qc,*self.quality[:-4])
            self.assertEqual(received, ["packed",[14,15,16]])
            self.assertEqual(read_json(self.out)[self.ja_file.name],[])
            before = send.call_count
            invoke(qc,*self.quality[:-4])
            self.assertEqual(send.call_count,before)
        chunks = read_json(self.root/"qc_report_chunks/manifest.json")["files"][self.ja_file.name]["chunks"]
        self.assertEqual([i for c in chunks if c["pass"]=="light" for i in c["target_indexes"]],list(range(1,31)))
        self.assertEqual([i for c in chunks if c["pass"]=="deep" for i in c["target_indexes"]],
                         [4,5,6,14,15,16,24,25,26])

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg unavailable")
    def test_stereo_review_cache_and_invalidation(self):
        stereo(self.audio)
        self.pair()
        profile = self.confirm(*SECOND, "--reuse-existing-asr")
        self.assertEqual(status(self.root)["next"], "composite-asr")
        with patch.object(secondary,"recognize_api",return_value="もう寝た？") as send:
            invoke(cli, "resume", self.work)
            self.assertEqual(send.call_count,3)
            self.assertEqual(status(self.root)["composite_asr"]["review_windows"],2)
            self.assertEqual(self.ja_file.read_text(),JA)
            self.assertEqual(self.zh_file.read_text(),ZH)
            result = listening_report(self.root,[self.ja_file],profile)
            items = result["tracks"]["a"]["items"]
            self.assertEqual(items[0]["decision"], "possible_omission")
            self.assertEqual(items[0]["indexes"], [])
            self.assertEqual(items[0]["channels"], ["left","right"])
            self.assertEqual(items[1]["channels"], ["mix"])
            self.ja_file.write_text(JA.replace("はい","そうだよ",1),encoding="utf-8")
            self.assertEqual(status(self.root)["next"],"composite-asr")
            invoke(cli, "resume", self.work)
            self.assertEqual(send.call_count,3)
            fixtures.wav(self.audio)
            self.assertEqual(status(self.root)["next"],"composite-asr")
            invoke(cli,"resume",self.work)
            self.assertEqual(send.call_count,3)
            self.assertEqual(status(self.root)["composite_asr"]["review_windows"],0)

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg unavailable")
    def test_budget_queues_and_resume_interrupted(self):
        stereo(self.audio)
        self.pair()
        self.confirm(*SECOND,"--reuse-existing-asr","--secondary-asr-max-seconds",5)
        with patch.object(secondary,"recognize_api",side_effect=["はい",RuntimeError("timeout"),"いいえ"]) as send:
            with self.assertRaises(SystemExit):
                invoke(cli,"resume",self.work)
            self.assertEqual(status(self.root)["next"],"composite-asr")
            invoke(cli,"resume",self.work)
            self.assertEqual(send.call_count,3)
        track = read_json(self.root/"composite_asr/report.json")["tracks"]["a"]
        self.assertEqual(track["seconds"],5)
        self.assertEqual(track["windows"][-1]["decision"], "over_budget")

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg unavailable")
    def test_flash_until_review_keeps_evidence_and_no_thinking_for_audio_uncertainty(self):
        import transcribe_openai_audio as primary
        stereo(self.audio)
        self.confirm(*FLASH, "--flash-reasoning", "budget", *SECOND)
        transcript = {"segments":[{"start":1,"end":3,"text":"今日はいい天気ですね。"},
                                  {"start":4,"end":6,"text":"……"},
                                  {"start":10,"end":11,"text":"ごきげんよう。"}]}
        original = cli.tool

        def execute(name, *args, **kwargs):
            if name == "transcribe_openai_audio":
                return invoke(primary, *args)
            if name == "prepare_model_stage":
                return invoke(stage, *args)
            if name == "translate_srt_omlx":
                return invoke(tr, *args)
            if name == "qc_srt_omlx":
                return invoke(qc, *args)
            return original(name, *args, **kwargs)

        def translate(url, key, body, timeout):
            rows = json.loads(body["messages"][1]["content"].splitlines()[-1])["target_items"]
            return metered([{"i":r["i"],"zh":"你好","flags":["needs_context"]} for r in rows],0)

        with patch.object(cli,"tool",side_effect=execute), \
             patch.object(primary,"transcribe",return_value=transcript), \
             patch.object(secondary,"recognize_api",return_value="眠い？"), \
             patch.object(stage,"request_json",side_effect=[{"data":[{"id":"translation"},{"id":"quality"}]}, reply("OK")] * 2), \
             patch.object(tr,"post_json",side_effect=translate), \
             patch.object(qc,"post_json",return_value=metered([],0)) as send:
            invoke(cli,"resume",self.work,"--until-review")
            self.assertTrue(all(c.args[2]["thinking_budget"]==0 for c in send.call_args_list))
            self.assertGreaterEqual(send.call_count,3)
        self.assertEqual(status(self.root)["next"],"export")
        self.assertFalse((self.work/"subtitles/a.zh.vtt").exists())
        self.assertIn("……",self.ja_file.read_text(encoding="utf-8"))
        review = read_json(self.root/"listening_review.json")["tracks"]["a"]
        self.assertEqual(review["indexes"],[2])
        self.assertEqual(review["items"][1]["indexes"],[])

    def test_native_backends_are_lazy(self):
        from unittest.mock import Mock
        mlx, ct2, whisper = Mock(), Mock(), Mock()
        mlx.transcribe.return_value = {"text":"そう"}
        ct2.WhisperModel.return_value.transcribe.return_value = ([type("S", (), {"text":"はい"})()], None)
        whisper.load_model.return_value.transcribe.return_value = {"text":"いいえ"}
        with patch.dict(sys.modules, {"mlx_whisper":mlx, "faster_whisper":ct2, "whisper":whisper}):
            for backend, expected in [("mlx_whisper","そう"),("faster-whisper","はい"),("python-whisper","いいえ")]:
                model = secondary.Recognizer({"backend":backend,"model":"model"})
                self.assertEqual(model(self.work/"空 白.wav"),expected)
                self.assertEqual(model(self.work/"試聴.wav"),expected)
        ct2.WhisperModel.assert_called_once()
        whisper.load_model.assert_called_once()

    def test_legacy_discovery_and_flash_answers(self):
        invoke(cli, "init", self.work)
        with patch.object(sys.stdin, "isatty", return_value=False):
            output = invoke(cli, "run", self.work, "--interactive")
        menu = (self.root / "preflight_questionnaire.md").read_text(encoding="utf-8")
        self.assertIn(menu, output)
        self.assertIn("主译和全量轻检关闭思考", menu)
        self.assertIn("composite_asr.enabled", menu)
        self.assertIn("默认 120 秒", menu)
        self.assertIn("flash_reasoning", menu)
        self.assertIn("疑难句允许有限推理（budget）", menu)
        answers = read_json(self.root / "answers.template.json")
        self.assertFalse(answers["composite_asr"]["enabled"])
        self.assertEqual(answers["composite_asr"]["max_seconds"], 120)
        self.assertEqual(answers["flash_reasoning"], "off")
        answers.update(confirmed=True,scope="all",quality_mode="flash",output_format="vtt",
                       wav_only_strategy="original_wav",flash_reasoning="budget")
        answers["composite_asr"].update(enabled=True,model="复听",backend="faster-whisper",max_seconds=90)
        for name, entry in answers["stages"].items():
            entry.update(backend="local-asr-api" if name=="asr" else "openai-compatible",
                         model=name,base_url="http://localhost:8080/v1")
        path = self.root / "answers.json"
        write_json(path,answers)
        invoke(cli,"run",self.work,"--interactive","--answers",path)
        profile = read_json(self.root/"run_profile.json")
        self.assertEqual(profile["composite_asr"]["backend"],"faster-whisper")
        self.assertEqual(profile["composite_asr"]["max_seconds"], 90)
        self.assertEqual(profile["stages"]["translate"]["flash"]["reasoning"], "off")
        self.assertEqual(profile["stages"]["qc"]["flash"]["reasoning"], "budget")
        self.assertEqual(profile["stages"]["qc"]["tier"], "two-pass")
        self.assertIn("composite_asr",profile["confirmed_items"])
        self.assertEqual(status(self.root)["next"],"asr")
