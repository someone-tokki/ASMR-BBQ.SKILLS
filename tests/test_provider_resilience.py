"""Exercise urllib's real opener and redirect policy without opening a socket."""
from email.message import Message
from io import BytesIO
import ssl
import unittest
import urllib.error
import urllib.request
from urllib.response import addinfourl
from unittest.mock import patch

import test_pipeline as t
from test_pipeline import invoke
import asmr_subtitle as cli
import chat_provider as provider
import composite_asr as secondary
import prepare_model_stage as stage


BASE = "http://127.0.0.1:8123/v1"


def response(code=200, body=b'{"data":[]}'):
    headers = Message()
    if code == 302:
        headers["Location"] = "http://other.invalid/redirected"
    result = addinfourl(BytesIO(body), headers, BASE, code)
    result.msg = "fixture"
    return result


def http_error(code, delay=None):
    headers = {"Retry-After": delay} if delay else {}
    return urllib.error.HTTPError(BASE, code, "fixture", headers, None)


class Transport(unittest.TestCase):
    setUp = t.Workflow.setUp
    confirm = t.Workflow.confirm

    def audio_request(self):
        return t.audio_api.transcribe(self.audio, base_url=BASE, api_key="private-token", model="asr",
                                      language="ja", timeout=1, prompt="")

    def check_models(self):
        return t.env.check_api({}, base_url_arg=BASE, api_key="private-token", timeout=1, skip_api=False)[0]

    def test_secondary_audio_rejects_proxy_and_redirect(self):
        calls = []
        def receive(req):
            calls.append((req.host, req.get_method(), req.get_header("Authorization")))
            return response(302, b"private-token")
        with patch.dict("os.environ", SECONDARY_ASR_API_KEY="private-token"), \
             patch.object(urllib.request, "getproxies", return_value={"http": "http://proxy.invalid:9090"}), \
             patch.object(urllib.request, "proxy_bypass", return_value=False), \
             patch.object(urllib.request.HTTPHandler, "http_open", side_effect=receive):
            with self.assertRaisesRegex(RuntimeError, "HTTP 302") as caught:
                secondary.recognize_api(self.audio, {"base_url": BASE, "model": "second"})
        self.assertNotIn("private-token", str(caught.exception))
        self.assertEqual(calls, [("127.0.0.1:8123", "POST", "Bearer private-token")])

    def test_no_loopback_proxy(self):
        hosts = []
        def receive(request):
            hosts.append(request.host)
            return response()
        with patch.object(urllib.request, "getproxies", return_value={"http": "http://proxy.invalid:9090"}), \
             patch.object(urllib.request, "proxy_bypass", return_value=False), \
             patch.object(urllib.request.HTTPHandler, "http_open", side_effect=receive):
            self.assertEqual(self.audio_request(), {"data": []})
            self.assertTrue(t.route.probe_audio_transcriptions(BASE)["ok"])
            self.assertEqual(self.check_models().status, "OK")
        self.assertEqual(hosts, ["127.0.0.1:8123"] * 3)

    def test_no_cross_host_redirect_or_echo_of_sensitive_body(self):
        calls = []
        def receive(req):
            calls.append((req.host, req.get_method(), req.get_header("Authorization")))
            return response(302, b"private-token")
        with patch.object(urllib.request.HTTPHandler, "http_open", side_effect=receive):
            with self.assertRaisesRegex(RuntimeError, "HTTP 302") as caught:
                self.audio_request()
            self.assertNotIn("private-token", str(caught.exception))
            self.assertFalse(t.route.probe_audio_transcriptions(BASE)["ok"])
            self.assertNotEqual(self.check_models().status, "OK")
        self.assertEqual(calls, [("127.0.0.1:8123", method, key) for method, key in
                                 [("POST", "Bearer private-token"), ("GET", None), ("GET", "Bearer private-token")]])

    def test_transient_errors_and_backoff(self):
        for error in (http_error(408), http_error(500), http_error(503), ConnectionResetError(),
                      urllib.error.URLError(ConnectionRefusedError()), TimeoutError()):
            with self.subTest(error=error), patch.object(provider, "open_request", side_effect=[error, response()]) as send, \
                    patch.object(provider.time, "sleep") as sleep:
                self.assertEqual(provider.post_json(BASE, "", {}, 1), {"data": []})
                self.assertEqual(send.call_count, 2)
                sleep.assert_called_once()
        with patch.object(provider, "open_request", side_effect=[http_error(429, "9"), http_error(503),
                          http_error(502), http_error(500)]) as send, patch.object(provider.time, "sleep") as sleep, \
                patch.object(provider.random, "uniform", return_value=0.125):
            with self.assertRaises(provider.TransientProviderError):
                provider.retry_response(lambda: provider.post_json(BASE, "", {}, 1))
            self.assertEqual(send.call_count, 4)
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [9, 2.125, 4.125])
        with patch.object(provider.time, "time", return_value=20):
            self.assertEqual(provider.retry_delay("Thu, 01 Jan 1970 00:01:00 GMT"), 40)

    def test_retry_read_timeout_and_stop_on_permanent_failure(self):
        timed = response()
        timed.read = lambda: (_ for _ in ()).throw(TimeoutError())
        with patch.object(provider, "open_request", side_effect=[timed, response()]), patch.object(provider.time, "sleep"):
            self.assertEqual(provider.post_json(BASE, "", {}, 1), {"data": []})
        for error in (http_error(400), http_error(401), http_error(403), http_error(429, "300"),
                      urllib.error.URLError(ssl.SSLCertVerificationError())):
            with self.subTest(error=error), patch.object(provider, "open_request", side_effect=error) as send, \
                    patch.object(provider.time, "sleep") as sleep:
                with self.assertRaises(RuntimeError):
                    provider.post_json(BASE, "", {}, 1)
                send.assert_called_once()
                sleep.assert_not_called()

    def test_warmup_deadline_is_separate_from_behavior(self):
        self.confirm()
        models = {"data": [{"id": "translation"}]}
        with patch.object(stage, "request_json", side_effect=[models, t.reply("OK")]) as req, \
                patch.object(stage, "behavior_probe_check", return_value=(
                    stage.Check("behavior_probe", "OK", "ready"), [], {})) as behavior:
            invoke(stage, self.root, "translate", "--probe-behavior", "--probe-timeout", "305")
            self.assertEqual([c.kwargs["timeout"] for c in req.call_args_list], [20, 305])
            self.assertEqual(behavior.call_args.kwargs["max_reasonable_sec"], 12)
            self.assertEqual(behavior.call_args.kwargs["timeout"], 20)
        with patch.object(stage, "request_json", side_effect=[models, urllib.error.URLError(TimeoutError())]) as req, \
                patch.object(stage, "behavior_probe_check") as behavior:
            result = invoke(stage, self.root, "translate", "--probe-behavior", expect=1)
            self.assertIn("预热超时", result)
            self.assertEqual(req.call_args.kwargs["timeout"], 180)
            behavior.assert_not_called()

    def test_resume_forwards_warmup_timeout(self):
        self.confirm("--reuse-existing-asr")
        self.ja_file.write_text(t.JA, encoding="utf-8")
        with patch.object(cli, "tool") as run:
            invoke(cli, "resume", self.work, "--probe-timeout", 245, "--no-omlx-switch")
            args = run.call_args_list[0].args
            self.assertEqual(args[0], "prepare_model_stage")
            self.assertEqual(args[args.index("--probe-timeout") + 1], 245)
            self.assertIn("--no-omlx-switch", args)
            with self.assertRaises(SystemExit):
                invoke(cli, "resume", self.work, "--probe-timeout", "nan")
