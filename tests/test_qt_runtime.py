"""Integration boundaries between Qt, worker threads, providers and the frozen application."""
from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from app_configuration import DEFAULT_CONFIG
from chat_stream import Generation, Stopped
from code_edits import EditRequest, EditResponseError
from qt_diagnostics import metrics, report
from qt_runtime import ModelService
from qt_tasks import Sample, TaskService, worker_identity


class TasksTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["ish-runtime-tests"])

    def setUp(self):
        self.tasks = TaskService(threads=1)
        self.addCleanup(self.tasks.shutdown)

    def settle(self):
        deadline = time.monotonic() + 15
        while self.tasks.active and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.002)
        self.assertEqual(self.tasks.active, 0)

    def test_io_callbacks_and_exceptions_return_to_gui_thread(self):
        gui = threading.get_ident()
        called = []
        self.tasks.submit("Чтение", threading.get_ident,
                          lambda worker: called.append((worker, threading.get_ident())))
        self.tasks.submit("Ошибка", lambda: 1/0, on_error=lambda e: called.append((type(e), threading.get_ident())))
        self.settle()
        self.assertNotEqual(called[0][0], gui)
        self.assertEqual(called[0][1], gui)
        self.assertEqual(called[1], (ZeroDivisionError, gui))
        self.assertEqual([s.status for s in self.tasks.samples], ["Готово", "Ошибка"])

    def test_cancel_before_start_and_during_execution(self):
        gate, entered = threading.Event(), threading.Event()
        called = Mock()

        def run():
            entered.set()
            gate.wait(5)

        first = self.tasks.submit("Ожидание", run, called)
        self.assertTrue(entered.wait(3))
        second = self.tasks.submit("Очередь", called, called)
        first.cancel()
        second.cancel()
        gate.set()
        self.settle()
        called.assert_not_called()
        self.assertEqual([s.status for s in self.tasks.samples], ["Отменено"] * 2)
        self.tasks.shutdown()
        with self.assertRaises(RuntimeError):
            self.tasks.submit("После закрытия", called)

    def test_process_has_its_own_pid(self):
        values = []
        self.tasks.cpu("Обзор", worker_identity, on_success=values.append)
        self.settle()
        self.assertEqual(len(values), 1)
        self.assertNotEqual(values[0], os.getpid())
        self.assertEqual(self.tasks.samples[-1].kind, "Процесс")

    def test_diagnostics_bounded_and_no_error_or_path_in_export(self):
        self.assertIsNone(metrics(self.tasks)["p95_ms"])
        self.tasks.delays.extend([999] * 10 + [1] * 570 + [80] * 30)
        for _ in range(203):
            self.tasks.samples.append(Sample("Поиск · secret.txt", "Поток", 1, 2, "Ошибка"))
        self.assertEqual(metrics(self.tasks), {
            "ticks": 600, "active": 0, "p95_ms": 1, "max_ms": 80, "over_50_ms": 30})
        text = report(self.tasks)
        self.assertNotIn("secret", text)
        self.assertEqual(len(json.loads(text)["tasks"]), 200)


class ModelServiceTest(unittest.TestCase):
    def setUp(self):
        self.confirm = Mock(return_value=False)
        self.models = ModelService(self.confirm)
        self.config = dict(DEFAULT_CONFIG, mode="Только онлайн", confirm_online=True,
                           ollama_model="qwen3:8b", ollama_url="http://localhost:11434")
        self.request = EditRequest([{"role": "user", "content": "изменить функцию"}], {"x.py": "x=2"})

    def test_no_online_fallback_when_local_required(self):
        self.models.providers = Mock()
        self.models.providers._call_ollama.return_value = "answer"
        self.assertEqual(self.models.ask(self.config, "fake", False, self.request,
                                        development=True, local_only=True), "answer")
        settings, messages = self.models.providers._call_ollama.call_args.args
        self.assertIs(messages, self.request)
        self.assertTrue(settings["local_only"])
        for url, model in (("https://example.org", "x"), ("http://localhost:11434", "x:cloud")):
            with self.assertRaises(RuntimeError):
                self.models.ask(dict(self.config, ollama_url=url, ollama_model=model), "fake", False,
                                self.request, development=True, local_only=True)
        self.models.providers._call_ollama.assert_called_once()
        self.models.providers._call_online.assert_not_called()
        self.confirm.assert_not_called()

    def test_consent_and_incomplete_edit_do_not_trigger_fallback(self):
        self.models.providers = Mock()
        self.config["mode"] = "Авто"
        with self.assertRaises(Stopped):
            self.models.ask(self.config, "fake", False, self.request, development=True)
        self.models.providers._call_online.assert_not_called()
        self.confirm.return_value = True
        self.models.providers._call_online.side_effect = EditResponseError("обрыв")
        with self.assertRaises(EditResponseError):
            self.models.ask(self.config, "fake", False, self.request, development=True)
        self.models.providers._call_ollama.assert_not_called()

    def test_images_always_route_to_vision_model(self):
        self.config["vision_model"] = "vision"
        job = Generation(queue.SimpleQueue(), "chat")
        with patch.object(self.models.providers, "_call_ollama", return_value="OK") as local:
            self.models.ask(self.config, "fake", False, [{"role": "user", "content": "фото"}],
                            job=job, images=["data"])
        self.assertEqual(local.call_args.args[0]["ollama_model"], "vision")
        self.assertTrue(local.call_args.args[0]["local_only"])
        self.assertIn("vision", job.source)

    def test_entry_selects_qt_or_explicit_classic(self):
        if getattr(sys, "frozen", False):
            self.skipTest("Frozen startup tested in the Windows build")
        import main
        with patch("qt_app.run_qt") as qt, patch.object(main, "main") as classic:
            with patch.object(sys, "argv", ["main.py"]):
                main._run_desktop_application()
            qt.assert_called_once_with()
            classic.assert_not_called()
            with patch.object(sys, "argv", ["main.py", "--legacy-tk"]):
                main._run_desktop_application()
            classic.assert_called_once_with()
