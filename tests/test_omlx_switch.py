"""Exercise the public oMLX model lifecycle without loading weights or using a live server."""
import io
import json
import unittest
import urllib.error
from unittest.mock import patch
from urllib.parse import urlsplit

import test_pipeline as fixtures
from test_pipeline import invoke, read_json, write_json
import omlx_switch as switch
import prepare_model_stage as stage


BASE = "http://127.0.0.1:8000/v1"


class Pool:
    """A single-model server that returns HTTP 500 on premature loads."""
    def __init__(self):
        self.models = {name: dict(id=name, loaded=name == "asr", pinned=False, is_loading=False)
                       for name in ("asr", "translation", "quality")}
        self.owner = "omlx"
        self.pending = None
        self.busy = 0
        self.posts = []
        self.probes = []
        self.errors = []
        self.complete_unload = True

    def open(self, req, timeout):
        path = urlsplit(req.full_url).path
        result = self.route(path, req.get_method(), json.loads(req.data) if req.data else {})
        return io.BytesIO(json.dumps(result).encode())

    def route(self, path, method, body):
        if path == "/v1/models":
            return {"data": [{"id": mid, "owned_by": self.owner} for mid in self.models]}
        if path == "/v1/models/status":
            rows = [dict(row, model_path="/private/never-log-me") for row in self.models.values()]
            if self.pending and self.complete_unload:
                self.models[self.pending]["loaded"] = False
                self.pending = None
            return {"models": rows}
        if path == "/api/status":
            active = int(self.busy > 0)
            self.busy -= active
            return {"status": "ok", "active_requests": active, "waiting_requests": 0, "models_loading": 0,
                    "loaded_models": [mid for mid, row in self.models.items() if row["loaded"]]}
        if method != "POST":
            raise AssertionError(path)
        if path == "/v1/chat/completions":
            self.probes.append(body["model"])
            return {"choices": [{"message": {"content": "OK"}}]}
        _, _, _, mid, action = path.split("/")
        self.posts.append((action, mid))
        if action == "unload":
            if self.busy or self.models[mid]["pinned"] or self.pending:
                raise AssertionError("Unexpected unload")
            self.pending = mid
            return {"status": "unloading", "model_id": mid}
        if action != "load":
            raise AssertionError(path)
        if self.errors or any(r["loaded"] for r in self.models.values()):
            code = self.errors.pop(0) if self.errors else 500
            raise urllib.error.HTTPError(path, code, "", {}, None)
        self.models[mid]["loaded"] = True
        return {"status": "ok", "model_id": mid}


class SwitchTests(unittest.TestCase):
    confirm = fixtures.Workflow.confirm

    def setUp(self):
        fixtures.Workflow.setUp(self)
        self.pool = Pool()
        for mocked in (patch.object(stage, "open_request", side_effect=self.pool.open),
                       patch.object(stage, "behavior_probe_check", return_value=(
                           stage.Check("behavior_probe", "OK", "passed"), [], {"verdict": "ok_for_translation"}))):
            mocked.start()
            self.addCleanup(mocked.stop)
        self.clock = 0
        timer = patch.object(switch, "time")
        mocked_time = timer.start()
        self.addCleanup(timer.stop)
        mocked_time.monotonic.side_effect = lambda: self.clock
        mocked_time.sleep.side_effect = lambda n: setattr(self, "clock", self.clock + n)

    def run_stage(self, name, *options, expect=0):
        path = self.root / (name + "_stage.json")
        invoke(stage, self.root, name, *options, "--json-out", path, expect=expect)
        self.assertNotIn("never-log-me", path.read_text(encoding="utf-8"))
        return read_json(path)

    def begin(self, *options):
        self.confirm("--asr-base-url", BASE, *options)
        with patch.object(fixtures.audio_api, "transcribe", return_value=fixtures.TRANSCRIPT):
            invoke(fixtures.audio_api, *self.asr_args)

    def test_round_trip_waits_for_idle_and_release(self):
        self.begin()
        self.pool.busy = 2
        report = self.run_stage("translate")
        self.assertEqual(report["previous"]["stage"], "asr")
        self.assertEqual(report["omlx_switch"], ["waiting_idle", "unload", "released", "load", "ready"])
        self.assertGreaterEqual(self.clock, 3)
        self.run_stage("qc")
        self.run_stage("qc")
        self.run_stage("translate")
        self.assertEqual(self.pool.posts, [("unload", "asr"), ("load", "translation"),
                                         ("unload", "translation"), ("load", "quality"),
                                         ("unload", "quality"), ("load", "translation")])
        self.assertEqual(self.pool.probes, ["translation", "quality", "quality", "translation"])

    def test_busy_or_pending_unload_blocks_next_stage(self):
        self.begin()
        self.pool.busy = 100
        self.run_stage("translate", "--switch-timeout", 2, expect=1)
        self.assertEqual(self.pool.posts, [])
        self.pool.busy = 0
        self.pool.complete_unload = False
        self.run_stage("translate", "--switch-timeout", 2, expect=1)
        self.assertEqual(self.pool.posts, [("unload", "asr")])
        self.assertFalse(self.pool.probes)
        self.assertEqual(read_json(self.root / switch.STATE)["stage"], "asr")

    def test_retry_load_only_after_rechecking_status(self):
        self.begin()
        self.pool.errors = [500]
        self.assertIn("load_retry_500", self.run_stage("translate")["omlx_switch"])
        self.assertEqual(self.pool.posts, [("unload", "asr"), ("load", "translation"), ("load", "translation")])
        self.pool.errors = [507]
        report = self.run_stage("qc", expect=1)
        self.assertEqual(self.pool.posts.count(("load", "quality")), 1)
        self.assertIn("HTTP 507", str(report["checks"]))
        self.assertEqual(self.pool.probes, ["translation"])
        self.run_stage("qc")
        self.assertEqual(self.pool.posts.count(("unload", "translation")), 1)

    def test_do_not_release_missing_target_pinned_or_unrelated_model(self):
        self.begin()
        target = self.pool.models.pop("translation")
        self.run_stage("translate", expect=1)
        self.assertEqual(self.pool.posts, [])
        self.pool.models["translation"] = target
        self.pool.models["asr"]["pinned"] = True
        self.pool.models["quality"]["loaded"] = True
        self.run_stage("translate", expect=1)
        self.assertFalse(any(action == "unload" for action, _ in self.pool.posts))
        self.assertFalse(self.pool.probes)

    def test_skip_flags_foreign_servers_and_unconfirmed_profiles(self):
        self.begin()
        self.run_stage("translate", "--skip-api")
        self.run_stage("translate", "--skip-chat-probe")
        self.run_stage("translate", "--no-omlx-switch")
        self.pool.owner = "other"
        self.run_stage("translate")
        self.pool.owner = "omlx"
        self.confirm("--qc-base-url", "https://example.invalid/v1")
        self.run_stage("qc", "--previous-stage", "translate")
        profile = read_json(self.root / "run_profile.json")
        profile["confirmed"] = False
        write_json(self.root / "run_profile.json", profile)
        self.pool.models["Qwen2.5-32B-Instruct-GGUF-Q4_K_M"] = {}
        self.run_stage("translate", "--previous-stage", "qc")
        self.assertEqual(self.pool.posts, [])

    def test_legacy_project_and_alias_of_same_engine(self):
        self.confirm()
        self.pool.models["asr"]["loaded"] = False
        self.run_stage("translate")
        (self.root / switch.STATE).unlink()
        self.pool.models["quality"]["source_model_id"] = "translation"
        self.assertEqual(self.run_stage("qc")["previous"]["stage"], "translate")
        self.assertEqual(self.pool.posts, [("load", "translation")])

    def test_flash_probes_after_load(self):
        self.begin("--quality-mode", "flash")
        def check(*args):
            self.assertTrue(self.pool.models["translation"]["loaded"])
            self.assertFalse(self.pool.models["asr"]["loaded"])
            return {"reasoning_tokens": 0}
        with patch("flash.probe", side_effect=check) as probe:
            self.run_stage("translate")
            probe.assert_called_once()
