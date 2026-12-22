"""Project locks, accepted edits, source verification and subtitle interchange."""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_pipeline as t
from test_pipeline import invoke, read_json, write_json
import asmr_subtitle as cli
import manage_project_config
import workflow_io
import workflow_planner as planner


class Integrity(unittest.TestCase):
    setUp = t.Workflow.setUp
    confirm = t.Workflow.confirm

    def transcribe(self, *args):
        self.confirm(*args)
        with patch.object(t.audio_api, "transcribe", return_value=t.TRANSCRIPT):
            invoke(t.audio_api, self.work, *self.asr_args[1:])

    def test_accept_asr_scopes_invalidation_and_preserves_human_changes(self):
        t.wav(self.work / "b.wav")
        self.transcribe()
        original_profile = (self.root / "run_profile.json").read_bytes()
        with patch.object(t.tr, "post_json", side_effect=t.translator):
            for name in ("a", "b"):
                invoke(t.tr, self.asr / (name + ".ja.asr.srt"), self.zh / (name + ".zh.srt"), *self.gate)
        self.assertEqual(cli.status(self.root)["next"], "validate")
        manifest = self.asr / "asr_manifest.json"
        old = read_json(manifest)["entries"]
        changed = t.JA.replace("00:00:00,000", "00:00:00,120")
        self.ja_file.write_text(changed, encoding="utf-8")
        self.assertEqual(cli.status(self.root)["asr"], "edited")
        args = ["accept-asr", self.work, "--track", "a", "--reason", "复听修正首句时间"]
        state = json.loads(invoke(cli, *args))
        self.assertEqual((state["next"], state["affected_tracks"]), ("translate", ["a"]))
        self.assertEqual((self.root / "run_profile.json").read_bytes(), original_profile)
        new = read_json(manifest)["entries"]
        b = str(self.asr / "b.ja.asr.srt")
        self.assertEqual(old[b], new[b])
        edit = new[str(self.ja_file)]["accepted_edits"][0]
        self.assertEqual(edit["previous_sha256"], old[str(self.ja_file)]["srt_sha256"])
        self.assertEqual(edit["sha256"], workflow_io.file_digest(self.ja_file))
        self.assertTrue(edit["accepted_at"])
        self.assertEqual(edit["reason"], args[-1])
        with self.assertRaises(SystemExit):
            invoke(cli, *args)
        with patch.object(t.audio_api, "transcribe", return_value=t.TRANSCRIPT) as model:
            invoke(t.audio_api, *self.asr_args)
            with self.assertRaises(SystemExit):
                invoke(t.audio_api, *self.asr_args, "--force")
            model.assert_not_called()
            invoke(t.audio_api, *self.asr_args, "--force", "--overwrite-edited")
            self.assertEqual(next(self.asr.glob("*.bak")).read_text(encoding="utf-8"), changed)

    def test_reject_uncertain_asr_edits(self):
        self.transcribe()
        manifest = self.asr / "asr_manifest.json"
        before = manifest.read_bytes()
        def reject(stem="a", reason="edit"):
            with self.assertRaises(SystemExit):
                invoke(cli, "accept-asr", self.work, "--track", stem, "--reason", reason)
            self.assertEqual(manifest.read_bytes(), before)
        self.ja_file.write_text("broken", encoding="utf-8")
        reject()
        self.ja_file.write_text(t.JA.replace("はい", "ええ"), encoding="utf-8")
        reject("../a")
        reject(reason="  ")
        t.wav(self.audio, seconds=4)
        reject()
        self.confirm("--reuse-existing-asr")
        reject()

    def test_read_only_cache_and_changed_media(self):
        self.transcribe()
        cache = self.root / ".audio_hashes.json"
        with patch.object(planner, "file_digest", wraps=workflow_io.file_digest) as read:
            def audio_reads():
                return sum(call.args[0].suffix == ".wav" for call in read.call_args_list)
            cli.status(self.root)
            cli.status(self.root)
            self.assertFalse(cache.exists())
            self.assertEqual(audio_reads(), 1)
            with patch.object(cli, "tool"):
                invoke(cli, "resume", self.work)
            before = cache.stat().st_mtime_ns
            planner.cached_audio_hash.cache_clear()
            self.assertEqual(cli.status(self.root)["asr"], "complete")
            self.assertEqual(audio_reads(), 1)
            self.assertEqual(cache.stat().st_mtime_ns, before)
            old = self.audio.stat()
            replacement = self.work / "replacement"
            replacement.write_bytes(self.audio.read_bytes()[:-1] + b"x")
            os.utime(replacement, ns=(old.st_atime_ns, old.st_mtime_ns))
            replacement.replace(self.audio)
            self.assertEqual(cli.status(self.root)["asr"], "stale")
            self.assertEqual(audio_reads(), 2)

    def test_finalize_never_trusts_cached_digest(self):
        self.transcribe("--quality-mode", "draft", "--qc-backend", "off", "--qc-model", "", "--qc-base-url", "")
        with patch.object(t.tr, "post_json", side_effect=t.translator):
            invoke(t.tr, *self.translation)
        self.assertEqual(json.loads(invoke(cli, "resume", self.work))["next"], "export")
        cache = self.root / ".audio_hashes.json"
        data = read_json(cache)
        t.wav(self.audio, seconds=4)
        data[str(self.audio)]["stamp"] = list(planner.audio_stamp(self.audio))
        write_json(cache, data)
        self.assertEqual(cli.status(self.root)["next"], "export")
        with self.assertRaisesRegex(SystemExit, "asr"):
            invoke(cli, "resume", self.work, "--finalize")
        self.assertFalse((self.work / "subtitles").exists())

    def test_writers_share_workflow_lock(self):
        # Hold the lock in another process, including on platforms with per-process locks.
        command = ("import sys; from pathlib import Path; from workflow_io import workflow_lock\n"
                   "with workflow_lock(Path(sys.argv[1])):\n print('ready', flush=True)\n input()")
        with subprocess.Popen([sys.executable, "-c", command, str(self.root)], cwd=Path(cli.__file__).parent,
                              text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as holder:
            try:
                self.assertEqual(holder.stdout.readline().strip(), "ready")
                original = workflow_io.writer_lock
                def immediate(path, timeout):
                    return original(path, timeout=0)
                with patch.object(workflow_io, "writer_lock", side_effect=immediate):
                    for module, args in [(cli, ["run", self.work, "--interactive", "--answers", "missing"]),
                                         (cli, ["resume", self.work]), (cli, ["init", self.work]),
                                         (cli, ["accept-asr", self.work, "--track", "a", "--reason", "edit"]),
                                         (t.prepare, [self.root]), (t.models, ["init", self.root]),
                                         (manage_project_config, ["init", self.root])]:
                        with self.subTest(args=args), self.assertRaisesRegex(
                                (SystemExit, TimeoutError), f"PID {holder.pid}"):
                            invoke(module, *args)
                for file in ["project_config.json", "run_profile.json", "model_profile.json"]:
                    self.assertFalse((self.root / file).exists())
            finally:
                holder.communicate("\n", timeout=10)
        invoke(cli, "init", self.work)
        self.assertTrue((self.root / "project_config.json").is_file())

    def test_player_fixtures_match_release(self):
        samples = Path(__file__).parent / "fixtures/player"
        source = samples / "01 Quiet 夜.zh.srt"
        output = self.work / "subtitles"
        t.export.export_files([source], samples, output, "both", False)
        self.assertEqual({p.name for p in output.iterdir()}, {p.name for p in samples.iterdir()})
        for sample in samples.iterdir():
            expected = sample.read_text(encoding="utf-8").encode("utf-8")
            self.assertEqual((output / sample.name).read_bytes(), expected)
