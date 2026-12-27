"""Reproduce the two 4.4.3 analyst failures through the real request adapters."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import autonomous_development as autonomy
import background_developer
import ollama_profile as profile
import workshop_service
from app_configuration import normalize_config
from autonomous_build import local_model
from code_edits import EditRequest
from development_context import DevelopmentText, structured
from development_roles import message_role, role_prompt
from qt_inference import InferenceMetrics
from qt_runtime import ModelService

BASE = {"ollama_url": "http://127.0.0.1:11434", "ollama_model": "qwen3:8b", "mode": "Только локально"}
ANSWER = {"message": {"content": '{"suggestions":[]}'}}


def estimate(messages):
    return 32 * len(messages) + 96 + (sum(len(m["content"].encode()) for m in messages) + 2) // 3


def exact_request(size):
    system = role_prompt("analyst", "Найди проблему. Верни JSON.")
    goal = "Проверь функцию trim_conversation_context в context_engine.py"
    source = "def trim_conversation_context(text):\n    return text\n"
    body = goal + "\nКод:\n" + source
    padding = "a" * ((size - 160) * 3 - len((system + body).encode()))
    text = DevelopmentText(padding + body, lambda _: body)
    return [dict(role="system", content=system), dict(role="user", content=text)]


class DevelopmentContextTests(unittest.TestCase):
    def setUp(self):
        self.ram = Mock()
        self.ram.virtual_memory.return_value.available = 12 << 30
        for key, value in (("psutil", self.ram), ("gpu_stats", Mock(return_value=("GTX 1070 Ti", 90, 6700, 8192)))):
            guard = patch.object(profile, key, value)
            guard.start()
            self.addCleanup(guard.stop)
        self.service = ModelService(Mock(return_value=False))

    def assert_room(self, payload, ctx):
        options = payload["options"]
        self.assertEqual(options["num_ctx"], ctx)
        self.assertGreaterEqual(options["num_predict"], 1024)
        self.assertLessEqual(estimate(payload["messages"]) + options["num_predict"], ctx)

    @patch("chat_interface.request_chat", return_value=ANSWER)
    def test_exact_analyst_sizes_expand_despite_busy_gpu_and_cpu(self, send):
        for size in (4401, 4753):
            messages = exact_request(size)
            self.assertEqual(estimate(messages), size)
            self.service.ask(BASE, "", True, messages, development=True)
            sent = send.call_args.args[2]
            self.assert_room(sent, 8192)
            self.assertEqual(sent["messages"], messages)
            self.assertEqual(sent["options"]["num_batch"], 32)
        self.assertEqual(send.call_count, 2)

    @patch("chat_interface.request_chat", return_value=ANSWER)
    def test_configured_maximum_and_low_ram_compact_without_mutating_prompts(self, send):
        for available, limit in ((3, 12288), (12, 4096)):
            self.ram.virtual_memory.return_value.available = available << 30
            for size in (4401, 4753):
                messages = exact_request(size)
                self.service.ask(dict(BASE, development_context_limit=limit), "", True, messages, development=True)
                payload = send.call_args.args[2]
                self.assert_room(payload, 4096)
                self.assertEqual(messages[0], payload["messages"][0])
                self.assertIn("def trim_conversation_context", payload["messages"][1]["content"])
                self.assertEqual(estimate(messages), size)

    @patch("chat_interface.request_chat", return_value=ANSWER)
    def test_context_above_8192_is_opt_in_for_16384(self, send):
        self.service.ask(BASE, "", False, exact_request(9500), development=True)
        self.assert_room(send.call_args.args[2], 12288)
        self.service.ask(dict(BASE, development_context_limit=16384), "", False, exact_request(12800), development=True)
        self.assert_room(send.call_args.args[2], 16384)
        settings = {"development_context_limit": 5137}
        normalize_config(settings)
        self.assertEqual(settings["development_context_limit"], 12288)

    @patch("autonomous_build.http.client.HTTPConnection")
    def test_real_background_analyst_with_context_engine_fits_4096(self, client):
        client.return_value.getresponse.return_value.status = 200
        client.return_value.getresponse.return_value.read.return_value = json.dumps(ANSWER).encode()
        settings = dict(BASE, inference_metrics=InferenceMetrics(), resource_pressure=True, development_context_limit=4096)
        name = "context_engine.py"
        goal = "Проверь trim_conversation_context и покрой изменение тестами."
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "src"
            root.mkdir()
            (root / name).write_bytes((Path(__file__).resolve().parents[1] / name).read_bytes())
            with patch.object(background_developer, "build_dependency_context", return_value="x" * 1000), \
                 patch.object(background_developer, "build_architecture_intelligence_context", return_value="я" * 1800):
                result = background_developer.run_background_development(
                    root, name, Path(tmp) / "updates", lambda messages, n: local_model(settings, messages, n),
                    candidate_sink=Mock(), development_goal=goal)
        self.assertEqual(result["status"], "no_suggestions")
        client.return_value.request.assert_called_once()
        data = json.loads(client.return_value.request.call_args.args[2])
        self.assert_room(data, 4096)
        self.assertEqual(message_role(data["messages"]), "analyst")
        self.assertIn(goal, data["messages"][1]["content"])
        self.assertIn("def trim_conversation_context", data["messages"][1]["content"])

    @patch("chat_interface.request_chat", return_value=ANSWER)
    def test_manual_analysis_preserves_name_and_selected_function(self, send):
        name = "context_engine.py"
        task = "Проверь trim_conversation_context"
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, MOYA_PROJECT_DIR=tmp):
            (Path(tmp) / name).write_bytes((Path(__file__).resolve().parents[1] / name).read_bytes())
            with patch.object(workshop_service, "build_dependency_context", return_value="я" * 6200):
                def ask(messages, n):
                    return self.service.ask(dict(BASE, development_context_limit=4096), "", True,
                                            messages, development=True, attempt=n)
                workshop_service.analyze(name, task, Path(tmp) / "updates", ask, Mock())
        payload = send.call_args.args[2]
        self.assert_room(payload, 4096)
        text = payload["messages"][1]["content"]
        self.assertIn(name, text)
        self.assertIn(task, text)
        self.assertIn("def trim_conversation_context", text)

    @patch("chat_interface.request_chat", return_value=ANSWER)
    def test_json_fields_retry_and_edit_schema_survive_compaction(self, send):
        body = {"target": "one.py", "contract": "Сохрани контракт.", "original": "n = 0\n", "dependencies": "x"*19000}
        messages = EditRequest([dict(role="system", content=role_prompt("coder", "Только JSON.")),
                                dict(role="user", content=structured(body, optional=("dependencies",))),
                                dict(role="user", content="Исправь предыдущую ошибку.")], {"one.py": "n = 0\n"})
        self.service.ask(dict(BASE, development_context_limit=4096), "", True, messages, development=True)
        sent = send.call_args.args[2]
        self.assert_room(sent, 4096)
        self.assertEqual(sent["format"], messages.schema)
        self.assertEqual(sent["messages"][2], messages[2])
        body.pop("dependencies")
        self.assertEqual(json.loads(sent["messages"][1]["content"]), body)

    def test_no_blind_retry_if_required_prompt_cannot_fit(self):
        goal = "context_engine.py"
        state = autonomy.fresh()
        settings = dict(enabled=True, code=True, goal=goal, model=False, docs=False, weekly=False)
        review = dict(modules=[goal], duplicates=[], suggestions=[])
        with tempfile.TemporaryDirectory() as tmp, patch.object(autonomy, "review_project", return_value=review), \
             patch.object(autonomy, "develop", side_effect=profile.ContextLimitError("Слишком много данных.")) as develop:
            p = Path(tmp)
            autonomy.cycle(state, settings, p, p, p, lambda: False)
            develop.assert_called_once()
            self.assertFalse(any(row[1] == goal for row in autonomy.plan(state, settings, review, 10**11)))
            settings["goal"] += " trim_conversation_context"
            self.assertTrue(any(row[1] == goal for row in autonomy.plan(state, settings, review, 10**11)))
