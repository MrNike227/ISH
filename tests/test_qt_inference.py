"""Deterministic Ollama scheduling, telemetry and local-only retry tests."""
from __future__ import annotations

import json
import queue
import threading
import unittest
from unittest.mock import Mock, patch

import ollama_profile as profile
from autonomous_build import local_model
from chat_stream import Generation, Stopped
from code_edits import EditRequest
from development_roles import role_prompt
from qt_inference import InferenceMetrics, LoadedModel, loaded_models
from qt_runtime import ModelService

BASE = "http://127.0.0.1:11434"
CHAT = "qwen3:8b"
CODE = "qwen2.5-coder:7b"
CONFIG = dict(ollama_url=BASE, ollama_model=CHAT, developer_coder_model=CODE,
              mode="Только локально", model_idle_minutes=7)
TASK = [dict(role="system", content=role_prompt("coder", "Проверь код."))]
REPLY = dict(message=dict(content="ответ"), eval_count=25, eval_duration=2_000_000_000)


class MetricsTests(unittest.TestCase):
    def test_numeric_only_bounded_history_and_clear(self):
        metrics = InferenceMetrics()
        payload = dict(model=CHAT, options=dict(num_ctx=8192), messages=TASK, api_key="sk-private")
        metrics.record(payload, REPLY, False, .125)
        first, = metrics.snapshot()
        self.assertEqual((first.model, first.phase, first.first_token_ms, first.tokens_per_second,
                          first.context), (CHAT, "Чат", 125., 12.5, 8192))
        for private in ("Проверь код.", "ответ", "sk-private"):
            self.assertNotIn(private, repr(first))
        for _ in range(101):
            metrics.record(payload, dict(eval_count=True, eval_duration=0), True, None)
        samples = metrics.snapshot()
        self.assertEqual(len(samples), 100)
        self.assertNotIn(first, samples)
        self.assertIsNone(samples[-1].tokens_per_second)
        self.assertIsNone(samples[-1].first_token_ms)
        metrics.clear()
        self.assertEqual(metrics.snapshot(), ())

    @patch("ollama_profile.http.client.HTTPConnection")
    def test_vram_uses_runtime_allocation_only_on_loopback(self, client):
        conn = client.return_value
        response = conn.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps(dict(models=[
            dict(model=CHAT, size=8192, size_vram=4096),
            dict(name=CODE, size=500, size_vram=501),
            dict(name="https://secret@host", size=True, size_vram=-1),
        ])).encode()
        self.assertEqual(loaded_models(BASE), (LoadedModel(CHAT, 4096, 8192),
                                              LoadedModel(CODE, None, 500), LoadedModel("Ollama", None, None)))
        conn.request.assert_called_once_with("GET", "/api/ps")
        conn.close.assert_called_once()
        for url in ["http://example.org", "http://name:password@localhost", BASE + "/api", BASE + "?token=1"]:
            with self.assertRaises(ValueError):
                loaded_models(url)
        client.assert_called_once()
        response.status = 302
        with self.assertRaisesRegex(RuntimeError, "302"):
            loaded_models(BASE)
        self.assertEqual(conn.request.call_count, 2)


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.gate = profile.InferenceQueue()
        self.order = []

    def enqueue(self, name, background):
        # The first cancellation check happens under the queue lock, after enqueue.
        checked, stop = threading.Event(), threading.Event()

        def cancelled():
            checked.set()
            return stop.is_set()

        def run():
            try:
                with self.gate.reserve(background, Mock(is_set=cancelled)):
                    self.order.append(name)
            except Stopped:
                self.order.append("stopped")

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        self.assertTrue(checked.wait(2))
        return worker, stop

    def test_chat_goes_first_at_next_handoff_fifo_within_each_class(self):
        with self.gate.reserve(True, None):
            workers = [self.enqueue(name, name.startswith("bg"))[0]
                       for name in ("bg1", "chat1", "bg2", "chat2")]
            self.assertEqual(self.order, [])
        for worker in workers:
            worker.join(2)
            self.assertFalse(worker.is_alive())
        self.assertEqual(self.order, ["chat1", "chat2", "bg1", "bg2"])

    def test_cancelled_waiter_exits_while_current_request_is_still_running(self):
        with self.gate.reserve(False, None):
            worker, stop = self.enqueue("bg", True)
            stop.set()
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(self.order, ["stopped"])
        worker, _ = self.enqueue("next", True)
        worker.join(2)
        self.assertEqual(self.order, ["stopped", "next"])


class InferenceTests(unittest.TestCase):
    def setUp(self):
        self.gpu = Mock(return_value=("GTX", 0, 1000, 8192))
        self.psutil = Mock()
        self.psutil.virtual_memory.return_value.available = 12 << 30
        for key, value in (("gpu_stats", self.gpu), ("psutil", self.psutil)):
            mocked = patch.object(profile, key, value)
            mocked.start()
            self.addCleanup(mocked.stop)
        self.service = ModelService(Mock(return_value=True))

    def configure(self, size=10, **extra):
        payload = dict(model=CHAT, messages=[dict(role="user", content="x" * size)],
                       options=dict(num_predict=4096))
        settings = dict(CONFIG, inference_metrics=self.service.metrics)
        settings.update(extra)
        with profile.inference(settings, payload):
            return payload

    def test_adaptive_context_and_per_request_idle_timers(self):
        short = self.configure()
        self.gpu.assert_not_called()
        self.assertEqual(short["options"]["num_ctx"], 4096)
        self.assertEqual(short["keep_alive"], "7m")
        self.assertEqual(self.configure(model_idle_minutes=0)["keep_alive"], 0)
        self.assertEqual(self.configure(6100)["options"]["num_ctx"], 8192)
        self.gpu.return_value = ("GPU", 0, 2000, 16384)
        self.assertEqual(self.configure(6100)["options"]["num_ctx"], 12288)
        self.gpu.return_value = ("GPU", 0, 6100, 8192)
        tight = self.configure(6100)
        self.assertEqual((tight["options"]["num_ctx"], tight["options"]["num_batch"]), (4096, 32))
        self.psutil.virtual_memory.return_value.available = 2 << 30
        self.assertEqual(self.configure()["keep_alive"], 0)
        self.assertEqual(self.configure(resource_pressure=True)["keep_alive"], 0)

    @patch("chat_interface.request_chat", return_value=REPLY)
    def test_loaded_8b_on_8gb_card_preserves_real_analyst_and_edit_budgets(self, send):
        self.gpu.return_value = ("GTX 1070 Ti", 0, 5100, 8192)
        for size in (13735, 13674, 7600):
            messages = [dict(role="system", content="audit"), dict(role="user", content="x" * (size - 5))]
            for request, budget in ((messages, 1536), (EditRequest(messages, {"main.py": "x"}), 2048)):
                with self.subTest(size=size, budget=budget):
                    self.service.ask(CONFIG, "", False, request, development=True)
                    payload = send.call_args.args[2]
                    options = payload["options"]
                    self.assertEqual((options["num_ctx"], options["num_batch"], options["num_predict"]),
                                     (8192, 32, budget))
                    self.assertEqual(payload["messages"], messages)
        self.service.ask(CONFIG, "", False, TASK, development=True)
        self.assertEqual(send.call_args.args[2]["options"]["num_ctx"], 4096)

    @patch("chat_interface.request_chat")
    def test_vram_pressure_does_not_override_low_ram_or_explicit_resource_limits(self, send):
        self.gpu.return_value = ("GTX 1070 Ti", 0, 5100, 8192)
        for available, pressure in ((6, False), (12, True)):
            self.psutil.virtual_memory.return_value.available = available << 30
            with self.assertRaisesRegex(profile.ContextLimitError, r"4096.*1024"):
                self.service.ask(CONFIG, "", pressure, [dict(role="user", content="x" * 13735)], development=True)
        with self.assertRaisesRegex(profile.ContextLimitError, r"8192.*1024"):
            self.service.ask(CONFIG, "", False, [dict(role="user", content="x" * 24000)], development=True)
        send.assert_not_called()

    def test_source_has_room_for_response_or_is_rejected_before_network(self):
        work = self.configure(15000, task_profile="self_improvement", deep_reply=True)
        self.assertEqual(work["options"]["num_predict"], 8192 - 5000 - 128)
        self.assertFalse(work["think"])
        with patch("chat_interface.request_chat") as send, self.assertRaises(profile.ContextLimitError):
            self.service.ask(CONFIG, "", True, [dict(role="user", content="я" * 8000)], development=True)
        send.assert_not_called()
        self.assertEqual(self.service.metrics.snapshot(), ())

    def test_stream_timing_excludes_queue_wait(self):
        job = Generation(queue.SimpleQueue(), "one")
        settings = dict(CONFIG, stream_replies=True, job=job, inference_metrics=self.service.metrics)
        payload = dict(model=CHAT, options={}, messages=[])
        with patch("ollama_profile.time.monotonic", side_effect=[100., 100.25]):
            with profile.inference(settings, payload) as record:
                job.token("первый")
                record(REPLY)
        sample, = self.service.metrics.snapshot()
        self.assertEqual((sample.first_token_ms, sample.tokens_per_second), (250., 12.5))

    @patch("chat_interface.request_chat", return_value=REPLY)
    @patch("ollama_profile.installed", return_value={CHAT, CODE})
    def test_third_attempt_uses_installed_alternative_without_changing_role(self, installed, send):
        progress = []
        for attempt, expected in enumerate((CODE, CODE, CHAT)):
            answer = self.service.ask(CONFIG, "unused", False, TASK, development=True,
                                      attempt=attempt, progress=progress.append)
            self.assertEqual(answer, "ответ")
            settings, url, payload = send.call_args.args
            self.assertTrue(settings["local_only"])
            self.assertEqual(url, BASE + "/api/chat")
            self.assertEqual((payload["model"], payload["keep_alive"]), (expected, "7m"))
            self.assertEqual(progress[-1], dict(model=expected, role="coder", attempt=attempt + 1))
        installed.assert_called_once_with(BASE, timeout=3, cancel=settings["job"].cancel)
        self.service.approve.assert_not_called()
        self.assertEqual(CONFIG["developer_coder_model"], CODE)
        latest = self.service.metrics.snapshot()[-1]
        self.assertEqual((latest.model, latest.phase, latest.tokens_per_second), (CHAT, "Саморазвитие", 12.5))
        self.assertIsNone(latest.first_token_ms)

    @patch("ollama_profile.installed")
    def test_no_remote_uninstalled_embedding_or_oversized_fallback(self, installed):
        config = dict(CONFIG, ollama_model="other-cloud", developer_tester_model="nomic-embed-text",
                      developer_reviewer_model="qwen3:14b")
        installed.return_value = {CODE, "other-cloud", "nomic-embed-text:latest", "qwen3:14b"}
        with patch.object(profile, "large_model_fits", return_value=False):
            self.assertEqual(profile.retry_model(config, CODE, 2), CODE)
        installed.side_effect = TimeoutError()
        self.assertEqual(profile.retry_model(CONFIG, CODE, 2), CODE)
        installed.reset_mock()
        self.assertEqual(profile.retry_model(dict(CONFIG, ollama_url="https://example.org"), CODE, 2), CODE)
        installed.assert_not_called()

    @patch("ollama_profile.http.client.HTTPConnection")
    def test_cloud_aliases_in_tags_are_never_local_candidates(self, client):
        conn = client.return_value
        response = conn.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps(dict(models=[
            dict(name=CHAT, remote_host="https://example.org"),
            dict(name="alias:latest", remote_model="remote:cloud"),
            dict(name="alias-cloud:latest"),
            dict(name=CODE),
        ])).encode()
        config = dict(CONFIG, developer_tester_model="alias", developer_analyst_model="alias-cloud:latest")
        self.assertEqual(profile.retry_model(config, CODE, 2), CODE)
        conn.request.assert_called_once_with("GET", "/api/tags")
        with self.assertRaises(ValueError):
            local_model(dict(config, developer_coder_model="alias-cloud:latest"), TASK)
        conn.request.assert_called_once()

    @patch("ollama_profile.installed")
    def test_online_only_never_switches_to_local_fallback(self, installed):
        with patch.object(self.service.providers, "_call_online", return_value="OK") as online:
            answer = self.service.ask(dict(CONFIG, mode="Только онлайн"), "key", False, TASK,
                                      development=True, attempt=2)
        self.assertEqual(answer, "OK")
        online.assert_called_once()
        with patch.object(self.service.providers, "_call_ollama") as local, self.assertRaisesRegex(RuntimeError, "API"):
            self.service.ask(dict(CONFIG, mode="Только онлайн"), "", False, TASK, development=True, attempt=2)
        local.assert_not_called()
        installed.assert_not_called()

    def test_cancelled_cloud_confirmation_cannot_start_local_or_online_request(self):
        stop = threading.Event()

        def approve(url, messages, cancel):
            cancel.set()
            return True

        service = ModelService(approve)
        service.providers = Mock()
        with self.assertRaises(Stopped):
            service.ask(dict(CONFIG, mode="Авто"), "key", False, TASK, development=True, cancel_event=stop)
        self.assertTrue(stop.is_set())
        service.providers._call_online.assert_not_called()
        service.providers._call_ollama.assert_not_called()

    @patch("ollama_profile.installed")
    def test_cancel_before_retry_prevents_model_lookup(self, installed):
        stop = threading.Event()
        stop.set()
        with self.assertRaises(Stopped):
            self.service.ask(CONFIG, "", False, TASK, development=True, attempt=2, cancel_event=stop)
        with self.assertRaises(Stopped):
            local_model(dict(CONFIG, cancel_event=stop), TASK, attempt=2)
        installed.assert_not_called()

    @patch("ollama_profile.installed", return_value={CHAT})
    @patch("autonomous_build.http.client.HTTPConnection")
    def test_autonomous_retry_keeps_schema_and_reports_the_actual_model(self, client, installed):
        conn = client.return_value
        response = conn.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps(REPLY).encode()
        settings = dict(CONFIG, inference_metrics=self.service.metrics, cancel_event=threading.Event())
        self.assertEqual(local_model(settings, TASK, attempt=2, structured=True), "ответ")
        payload = json.loads(conn.request.call_args.args[2])
        self.assertEqual((payload["model"], payload["format"], payload["keep_alive"]), (CHAT, "json", "7m"))
        sample, = self.service.metrics.snapshot()
        self.assertEqual((sample.model, sample.phase), (CHAT, "Саморазвитие"))
        conn.close.assert_called_once()
