"""Offline end-to-end checks for composite ASR. All inputs are synthetic."""
from copy import deepcopy
import json
from pathlib import Path
import shutil
import struct
import unittest
from unittest.mock import patch
import wave

import test_pipeline as t
from test_pipeline import invoke, read_json, write_json, reply
from test_flash import SECOND
from test_omlx_switch import BASE, Pool
import asmr_subtitle as cli
import asr_feedback as feedback
import composite_asr as secondary
import detect_channel_activity as activity
import omlx_switch
import prepare_model_stage as stage


class Signals(unittest.TestCase):
    def test_checked_metrics(self):
        for name, value in [("avg_logprob", -1.2), ("confidence", .35), ("compression_ratio", 2.5),
                            ("no_speech_prob", .9)]:
            self.assertEqual(feedback.confidence_reasons({name: value}), {name: value})
        self.assertTrue(feedback.confidence_reasons({"avg_logprob": -.58, "no_speech_prob": .71}))
        for row in ({}, {"avg_logprob": -.2, "no_speech_prob": .67}, {"confidence": False},
                    {"compression_ratio": float("inf"), "avg_logprob": "bad", "no_speech_prob": 1.1}):
            self.assertFalse(feedback.confidence_reasons(row))

    def test_quiet_gap_and_stereo_overlap(self):
        raw = [(i/2, (i+1)/2, 1, 1) for i in range(16)]
        self.assertEqual(secondary.windows(raw, [], [], 8), [])
        raw[1] = (.5, 1, 50, 50)
        self.assertEqual(secondary.windows(raw, [], [], 8), [])
        raw[2] = (1, 1.5, 60, 60)
        quiet = secondary.windows(raw, [], [], 8)
        self.assertEqual(quiet[0]["reasons"], ["quiet_gap"])
        self.assertEqual(quiet[0]["decision"], "pending")
        text = [{"start": 0, "end": 8, "text": "今日はいい天気だね", "weak": False}]
        raw[4:6] = [(2, 2.5, 1200, 1100), (2.5, 3, 1250, 1200)]
        self.assertEqual(secondary.windows(raw, text, [], 8, [1]*16), [])
        split = secondary.windows(raw, text, [], 8, [.25]*16)
        self.assertEqual(split[0]["reasons"], ["stereo_overlap"])
        self.assertEqual(split[0]["channels"], ["left", "right"])
        self.assertEqual(activity.stereo_similarity(struct.pack("<hh", 100, -50)*30), 1)

    def test_qc_requests_are_specific_and_typed(self):
        for text in ("ASR 可能误听", "疑似漏识别", "转写与前后矛盾，需复听", "ASR hallucination"):
            self.assertTrue(feedback.qc_request({"problem": text}), text)
        for text in ("中文不够自然", "代词不明确", "中文漏译", "不是ASR误识别", "无需复听", "中文漏句",
                     "ASR正确但中文翻译错误", "ASR 无误，代词有误", "不需要复听"):
            self.assertFalse(feedback.qc_request({"problem": text}), text)
        self.assertFalse(feedback.qc_request({"problem": "ASR 错误", "asr_uncertain": False}))
        row = dict(i=1, problem="可疑", suggest="核对原音", asr_uncertain=True)
        self.assertIs(t.qc.checked_issues([row], [1], "light")[0]["asr_uncertain"], True)
        with self.assertRaises(ValueError):
            t.qc.checked_issues([{**row, "asr_uncertain": "false"}], [1], "light")


@unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg unavailable")
class Feedback(unittest.TestCase):
    confirm = t.Workflow.confirm

    def setUp(self):
        t.Workflow.setUp(self)
        deny = patch.object(secondary, "open_request", side_effect=AssertionError("Unexpected live request"))
        deny.start()
        self.addCleanup(deny.stop)

    def resume(self, *args):
        return json.loads(invoke(cli, "resume", self.work, *args))

    def report(self, name):
        return read_json(self.root / "composite_asr" / (name + ".json"))["tracks"]["a"]

    def recognize(self, *options, low=True):
        self.confirm(*SECOND, *options)
        data = deepcopy(t.TRANSCRIPT)
        for row, text in zip(data["segments"], ("お休みなさい。", "また明日ね。", "いい夢を見てね。")):
            row["text"] = text
        if low:
            data["segments"][0]["avg_logprob"] = -1.25
        with patch.object(t.audio_api, "transcribe", return_value=data):
            invoke(t.audio_api, *self.asr_args)

    def test_raw_confidence_is_verified_and_never_replaces_the_source(self):
        self.recognize()
        source = self.ja_file.read_bytes()
        with patch.object(secondary, "recognize_api", return_value="お帰りなさい。") as api:
            self.assertEqual(self.resume()["next"], "translate")
            self.assertEqual(api.call_count, 1)
            window = self.report("report")["windows"][0]
            self.assertEqual(window["metrics"]["1"]["avg_logprob"], -1.25)
            self.assertEqual(window["indexes"], [1])
            self.assertEqual(window["decision"], "review")
            self.assertEqual(self.ja_file.read_bytes(), source)
            raw = self.ja_file.with_suffix(".json")
            write_json(raw, {"segments": [{**row, "confidence": .05} for row in t.TRANSCRIPT["segments"]]})
            self.assertEqual(cli.status(self.root)["next"], "composite-asr")
            self.resume()
            self.assertEqual(self.report("report")["windows"], [])
            self.assertEqual(api.call_count, 1)

    def test_independent_stereo_voices_under_a_full_subtitle(self):
        with wave.open(str(self.audio), "wb") as out:
            out.setparams((2, 2, 16000, 0, "NONE", ""))
            out.writeframes(bytes(64000))
            out.writeframes(b"".join(struct.pack("<hh", 800 if i%17 < 8 else -800,
                                                 1000 if i%13 < 6 else -1000) for i in range(16000)))
            out.writeframes(bytes(64000))
        self.recognize(low=False)
        with patch.object(secondary, "recognize_api", side_effect=["お休みなさい。", "もう寝た？"]) as api:
            self.resume()
            self.assertEqual(api.call_count, 2)
        item = self.report("report")["windows"][0]
        self.assertEqual(item["indexes"], [2])
        self.assertEqual(item["secondary"]["right"], "もう寝た？")
        self.assertIn("stereo_overlap", item["reasons"])

    def translate(self, flags):
        rows = [{"i": i, "zh": "晚安。", "flags": flags.get(i, [])} for i in range(1, 4)]
        with patch.object(t.tr, "post_json", return_value=reply(rows)) as send:
            invoke(t.tr, self.ja_file, self.zh_file, *self.gate)
            self.assertIn("同音误听", send.call_args.args[2]["messages"][0]["content"])

    def test_shared_budget_reuse_and_stale_flags(self):
        self.recognize("--secondary-asr-max-seconds", 2)
        with patch.object(secondary, "recognize_api", return_value="昨日のこと") as api:
            self.resume()
            self.translate({1: ["asr_uncertain"], 2: ["possible_noise"], 3: ["needs_context"]})
            self.assertEqual(cli.status(self.root)["action"], "translation-asr")
            with patch.object(secondary, "run_ffmpeg_pcm") as decode:
                state = self.resume()
                decode.assert_not_called()
            self.assertEqual(state["action"], "validate")
            self.assertEqual(api.call_count, 1)
            rows = self.report("translation")["windows"]
            self.assertEqual([r["decision"] for r in rows], ["review", "over_budget"])
            self.assertIn("reused_interval", rows[0])
            self.assertEqual(state["composite_asr"]["secondary_seconds"], 1.25)
            self.assertEqual(state["composite_asr"]["review_windows"], 2)
            flags = Path(str(self.zh_file) + ".flags.json")
            write_json(flags, {"3": ["asr_uncertain"]})
            self.assertNotIn("translation_report", cli.status(self.root)["composite_asr"])
            self.assertEqual(cli.status(self.root)["next"], "validate")

    def test_legacy_translation_requires_matching_chunks(self):
        self.recognize(low=False)
        self.resume()
        self.translate({2: ["asr_uncertain"]})
        manifest = Path(str(self.zh_file) + ".translate_manifest.json")
        data = read_json(manifest)
        del data["flags_sha256"]
        write_json(manifest, data)
        self.assertEqual(cli.status(self.root)["action"], "translation-asr")
        write_json(Path(str(self.zh_file) + ".flags.json"), {"3": ["asr_uncertain"]})
        self.assertEqual(cli.status(self.root)["action"], "validate")
        self.assertFalse((self.root / "composite_asr/translation.json").exists())

    def test_disabled_skips_low_confidence_and_translation_flags(self):
        self.confirm()
        data = deepcopy(t.TRANSCRIPT)
        data["segments"][0]["confidence"] = .1
        with patch.object(t.audio_api, "transcribe", return_value=data):
            invoke(t.audio_api, *self.asr_args)
        self.assertEqual(cli.status(self.root)["next"], "translate")
        rows = [dict(i=i, zh="晚安", flags=["asr_uncertain"]) for i in range(1, 4)]
        with patch.object(t.tr, "post_json", return_value=reply(rows)):
            invoke(t.tr, self.ja_file, self.zh_file, *self.gate)
        self.assertEqual(cli.status(self.root)["action"], "validate")
        self.assertFalse((self.root / "composite_asr").exists())

    def test_speaker_retry_keeps_first_channel_and_no_duplicate_work(self):
        self.recognize(low=False)
        self.resume()
        self.translate({2: ["speaker_ambiguous"]})
        with patch.object(secondary, "recognize_api", side_effect=["左", RuntimeError("busy"), "右"]) as api:
            with self.assertRaisesRegex(SystemExit, "busy"):
                self.resume()
            self.assertEqual(cli.status(self.root)["action"], "translation-asr")
            self.assertEqual(self.resume()["action"], "validate")
            self.assertEqual(api.call_count, 3)
        self.assertEqual(self.report("translation")["seconds"], 3)
        self.assertEqual(self.report("translation")["windows"][0]["secondary"], {"left": "左", "right": "右"})

    def test_translation_and_qc_feedback_no_loop_through_delivery(self):
        self.recognize()
        source = self.ja_file.read_bytes()
        original = cli.tool
        stages = []
        def dispatch(name, *args, **kwargs):
            if name == "prepare_model_stage":
                stages.append(args[1])
                return ""
            if name == "translate_srt_omlx":
                return self.translate({2: ["asr_uncertain"]})
            if name == "qc_srt_omlx":
                return invoke(t.qc, *args)
            return original(name, *args, **kwargs)
        def check(url, key, body, timeout):
            message = body["messages"][1]["content"]
            self.assertIn("asr_uncertain=true", message)
            rows = json.loads(message[message.index('{\n  "context_before"'):])["target_items"]
            return reply([dict(i=r["i"], problem="原文语义突变", suggest="请核实", asr_uncertain=True)
                          for r in rows if r["i"] in (2, 3)])
        with patch.object(cli, "tool", side_effect=dispatch), patch.object(t.qc, "post_json", side_effect=check), \
                patch.object(secondary, "recognize_api", side_effect=["一", "二", "三"]) as api:
            state = self.resume("--until-review")
            self.assertTrue(state["requires_confirmation"])
            self.assertEqual(stages, ["translate", "qc"])
            self.assertEqual(api.call_count, 3)
            self.assertEqual(self.report("qc")["seconds"], 1.25)
            self.assertEqual(state["composite_asr"]["secondary_seconds"], 4)
            self.assertEqual(state["composite_asr"]["review_windows"], 3)
            self.assertEqual(self.ja_file.read_bytes(), source)
            self.assertEqual(self.zh_file.read_text(encoding="utf-8"), t.ZH.replace("你好", "晚安。"))
            review = self.root / "qc_review_items.json"
            rows = read_json(review)
            self.assertEqual([r["index"] for r in rows], [2, 3])
            self.assertEqual(rows[1]["asr_feedback"][0]["secondary"]["mix"], "三")
            self.assertEqual(rows[0]["decision"], "pending")
            self.assertIn("二次识别候选", (self.root / "qc_review.md").read_text(encoding="utf-8"))
            for row in rows:
                row.update(decision="reject", decision_reason="复听后保留原译")
            rows[0].update(decision="accept", replacement="明天见。", evidence_level="ja_context_confirmed",
                           decision_reason="核对日文后修正", evidence_summary="日文原文また明日ね表示明天见")
            write_json(review, rows)
            self.assertIn("qc_dry_run.json", invoke(cli, "resume", self.work))
            self.assertEqual(self.resume("--apply")["next"], "validate")
            self.assertIn("明天见。", self.zh_file.read_text(encoding="utf-8"))
            self.assertEqual(self.resume()["next"], "export")
            self.assertEqual(self.resume("--finalize")["next"], "learning")
            self.assertEqual(api.call_count, 3)
            self.assertEqual(stages, ["translate", "qc"])

    def test_invalidated_qc_does_not_request_audio(self):
        self.recognize(low=False)
        self.resume()
        self.translate({})
        self.resume()
        issue = {"i": 1, "problem": "疑似误听", "suggest": "晚安"}
        with patch.object(t.qc, "post_json", return_value=reply([issue])):
            invoke(t.qc, "--asr-dir", self.asr, "--zh-dir", self.zh, "--out", self.out, *self.gate)
        self.assertEqual(cli.status(self.root)["action"], "qc-asr")
        write_json(self.out, {self.ja_file.name: []})
        self.assertEqual(cli.status(self.root)["action"], "qc")

    def test_separate_asr_service_does_not_forget_the_resident_chat_model(self):
        profile = self.confirm(*SECOND, "--translate-base-url", BASE, "--qc-base-url", BASE)
        other = profile["composite_asr"]["base_url"]
        self.assertNotEqual(other, BASE)
        omlx_switch.remember(self.root, profile, "translate")
        omlx_switch.remember(self.root, profile, "composite_asr")
        self.assertEqual(omlx_switch.last_stage(self.root, profile, BASE), "translate")
        omlx_switch.remember(self.root, profile, "qc")
        self.assertEqual(omlx_switch.last_stage(self.root, profile, BASE), "qc")
        self.assertEqual(omlx_switch.last_stage(self.root, profile, other), "composite_asr")
        self.assertIsNone(omlx_switch.last_stage(self.root, {**profile, "profile_sha256": "changed"}, BASE))

    def test_same_server_switch_and_opt_out(self):
        profile = self.confirm(*SECOND, "--secondary-asr-base-url", BASE, "--translate-base-url", BASE)
        pool = Pool()
        pool.models["asr"]["loaded"] = False
        pool.models["translation"]["loaded"] = True
        pool.models["second"] = dict(id="second", loaded=False, pinned=False, is_loading=False)
        omlx_switch.remember(self.root, profile, "translate")
        with patch.object(stage, "open_request", side_effect=pool.open), patch.object(omlx_switch.time, "sleep"):
            secondary.prepare_secondary(self.root, profile, 30)
        self.assertEqual(pool.posts, [("unload", "translation"), ("load", "second")])
        self.assertEqual(omlx_switch.last_stage(self.root, profile), "composite_asr")
        self.recognize()
        with patch.object(secondary, "prepare_secondary") as prepare, patch.object(secondary, "recognize_api", return_value="音"):
            self.resume("--no-omlx-switch")
            prepare.assert_not_called()
