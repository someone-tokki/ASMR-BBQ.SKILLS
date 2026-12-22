"""Exercise video discovery and real decoding without calling a model."""
from __future__ import annotations

import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch
import wave

import test_pipeline as fixtures
from test_pipeline import invoke, read_json, write_json, TRANSCRIPT
import asmr_subtitle as cli
import media_inputs
import scan_audio_scope
import transcribe_openai_audio as api
from workflow_io import file_digest


def video(path, *, streams=1, delay=0):
    path.parent.mkdir(exist_ok=True, parents=True)
    command = ["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "lavfi", "-i",
               "color=c=black:s=48x32:r=5:d=4"]
    if streams:
        command += ["-itsoffset", str(delay), "-f", "lavfi", "-i", "sine=frequency=440:duration=3"]
    if streams == 2:
        command += ["-f", "lavfi", "-i", "anullsrc=cl=stereo:d=4"]
    command += ["-map", "0:v", "-c:v", "mpeg4"]
    if streams:
        command += ["-map", "1:a", "-c:a", "aac"]
    if streams == 2:
        command += ["-map", "2:a", "-disposition:a:0", "0", "-disposition:a:1", "default"]
    subprocess.run([*command, str(path)], check=True)
    return path


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools unavailable")
class VideoWorkflow(unittest.TestCase):
    setUp = fixtures.Workflow.setUp
    confirm = fixtures.Workflow.confirm

    def test_mixed_inventory_skips_silent_broken_and_generated_videos(self):
        video(self.work / "bonus/a.MKV", streams=2)
        video(self.work / "mute.mp4", streams=0)
        for path in ("._hidden.mp4", "bad.mov", "subtitle_project/other.mp4"):
            (self.work / path).write_bytes(b"invalid")
        profile = self.confirm()
        scope = read_json(self.root / "audio_scope_report.json")
        self.assertEqual(scope["audio_file_count"], 2)
        self.assertEqual({i["path"]: i["reason"] for i in scope["skipped_videos"]},
                         {"mute.mp4": "no_audio_stream", "bad.mov": "probe_failed"})
        tracks = profile["tracks"]
        self.assertEqual({t["asr_input"] for t in tracks}, {"a.wav", "bonus/a.MKV"})
        self.assertEqual(len({t["stem"] for t in tracks}), 2)
        menu = (self.root / "preflight_questionnaire.md").read_text(encoding="utf-8")
        for phrase in ("没有音轨", "无法读取音轨", "bonus/a.MKV", "2 条音轨"):
            self.assertIn(phrase, menu)
        self.assertFalse(list(self.root.rglob("*.wav")))

    def test_single_video_cli_through_translation_and_export(self):
        source = video(self.work / "夜 空.MP4", streams=2, delay=1)
        original = file_digest(source)
        with patch.object(sys.stdin, "isatty", return_value=False):
            menu = invoke(cli, "run", source, "--interactive")
        self.assertIn("第一条音轨", menu)
        self.assertIn("7. 不适用", menu)
        answers = read_json(self.root / "answers.template.json")
        answers.update(confirmed=True, scope="all", output_format="both", quality_mode="standard")
        for stage, settings in answers["stages"].items():
            settings.update(backend="local-asr-api" if stage == "asr" else "openai-compatible",
                            model=stage, base_url="http://localhost:8000/v1")
        path = self.root / "answers.json"
        write_json(path, answers)
        with self.assertRaises(SystemExit):
            invoke(cli, "run", self.audio, "--interactive", "--answers", path)
        invoke(cli, "run", source, "--interactive", "--answers", path)
        with self.assertRaises(SystemExit):
            invoke(cli, "resume", self.audio)
        original_tool = cli.tool

        def offline(name, *args, **kwargs):
            if name == "prepare_model_stage":
                return ""
            modules = {"transcribe_openai_audio": api, "translate_srt_omlx": fixtures.tr, "qc_srt_omlx": fixtures.qc}
            if name in modules:
                return invoke(modules[name], *args)
            return original_tool(name, *args, **kwargs)

        def transcribe(audio, **kwargs):
            self.assertEqual(audio.suffix, ".wav")
            self.assertTrue(audio.is_relative_to(self.root))
            with wave.open(str(audio), "rb") as wav:
                self.assertEqual(wav.getparams()[:3], (2, 2, 16000))
                self.assertAlmostEqual(wav.getnframes() / 16000, 4, delta=.1)
                self.assertFalse(any(wav.readframes(12000)))
                wav.setpos(20000)
                self.assertTrue(any(wav.readframes(8000)))
            return {"segments": [{"start": 1, "end": 2, "text": "はい"}]}

        with patch.object(cli, "tool", side_effect=offline), patch.object(api, "transcribe", side_effect=transcribe) as model, \
                patch.object(fixtures.tr, "post_json", side_effect=fixtures.translator), \
                patch.object(fixtures.qc, "post_json", return_value=fixtures.reply([])):
            invoke(cli, "resume", source, "--until-review")
            self.assertEqual(cli.status(self.root)["next"], "export")
            invoke(cli, "resume", source, "--finalize")
        model.assert_called_once()
        self.assertFalse(model.call_args.args[0].exists())
        self.assertEqual(file_digest(source), original)
        final = self.work / "subtitles"
        self.assertEqual({p.name for p in final.iterdir()}, {"夜 空.zh.vtt", "夜 空.zh.srt"})
        text = (final / "夜 空.zh.vtt").read_text(encoding="utf-8")
        self.assertIn("00:00:01.000 --> 00:00:02.000", text)
        self.assertIn("你好", text)
        video(source, delay=0)
        self.assertEqual(cli.status(self.root)["next"], "asr")

    def test_segmented_audio_cleanup_and_resume(self):
        source = video(self.work / "part.mkv")
        args = [source, *self.asr_args[1:], "--segment-sec", "2", "--overlap-sec", "0"]
        self.confirm(scope="selected_files", selected=["a.wav"])
        with patch.object(media_inputs, "run_ffmpeg_pcm") as extract, self.assertRaises(SystemExit):
            invoke(api, *args)
        extract.assert_not_called()
        self.confirm(scope="selected_files", selected=[source.name])
        short = {"segments": TRANSCRIPT["segments"][:1]}
        with patch.object(api, "transcribe", side_effect=[short, RuntimeError("interrupted")]), \
                self.assertRaisesRegex(RuntimeError, "interrupted"):
            invoke(api, *args)
        self.assertFalse(list(self.root.rglob("*.wav")))
        with patch.object(api, "transcribe", return_value=short) as model:
            invoke(api, *args)
            model.assert_called_once()
            self.assertEqual(model.call_args.args[0].suffix, ".wav")
        with patch.object(media_inputs, "run_ffmpeg_pcm") as extract:
            invoke(api, *args)
            extract.assert_not_called()
        self.assertFalse(list(self.root.rglob("*.wav")))

    def test_missing_tools_never_fall_back_to_sending_video(self):
        source = video(self.work / "track.mp4")
        with patch.object(media_inputs.subprocess, "run", side_effect=FileNotFoundError):
            item = scan_audio_scope.scan(source)["folders"][0]["files"][0]
            self.assertIsNone(item["audio_stream_count"])
        self.confirm(scope="selected_files", selected=[source.name])
        with patch.object(media_inputs.subprocess, "run", side_effect=FileNotFoundError), \
                patch.object(api, "transcribe") as model, self.assertRaisesRegex(SystemExit, "ffmpeg"):
            invoke(api, source, *self.asr_args[1:])
        model.assert_not_called()
        self.assertFalse(list(self.root.glob("video-*")))
