"""Saved chat search on disposable databases, plus navigation and agent handoff."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QPushButton

from chat_stream import Stopped
from conversation_store import Store
from history_search import BATCH, LIMIT, protected_text, search_history, still_available
from project_memory import chat_project, set_chat_project
from qt_chat import ChatPage, PAGE_SIZE
from qt_tasks import TaskService


@contextmanager
def local_ollama(*, redirect=False):
    """Report one installed local embedding model, log every path and body."""
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def respond(self, obj):
            data = json.dumps(obj).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            calls.append((self.path, None))
            self.respond({"models": [{"name": "local:latest"}, {"name": "alias", "remote_model": "cloud"}]})

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, data))
            if redirect:
                self.send_response(307)
                self.send_header("Location", "/unexpected")
                self.end_headers()
            else:
                self.respond({"embeddings": [[1, 0] if s in ("машина", "автомобиль") else [0, 1]
                                              for s in data["input"]]})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=lambda: server.serve_forever(.01), daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", calls
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=1)


class SearchTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name) / "История #1.db")
        self.addCleanup(self.store.close)
        self.cid = self.store.create_conversation()
        self.project = self.store.workspace.add_project("ИШ")
        self.project_chat = self.store.create_conversation()
        set_chat_project(self.store, self.project_chat, self.project)

    def search(self, query="движок", **kw):
        return search_history(self.store.path, query, threading.Event(), **kw)

    def test_scopes_and_late_exclusion(self):
        self.store.add_message(self.cid, "user", "движок")
        self.store.add_message(self.project_chat, "assistant", "Новый движок")
        self.assertEqual([self.cid], [h.conversation for h in self.search().hits])
        result = self.search(project=self.project)
        self.assertEqual(result.hits[0].project, "ИШ")
        self.assertEqual(len(result.hits), 1)
        self.assertEqual(len(self.search(all_projects=True).hits), 2)
        hit = result.hits[0]
        self.assertTrue(still_available(self.store.db, hit, self.project, False))
        self.assertFalse(still_available(self.store.db, hit, None, False))
        self.store.set_options(self.project_chat, excluded=True)
        self.assertFalse(still_available(self.store.db, hit, self.project, True))

    def test_local_semantic_match_without_shared_words_keeps_private_data_out(self):
        self.store.add_message(self.cid, "user", "автомобиль")
        self.store.add_message(self.cid, "assistant", "спутник")
        self.store.add_message(self.cid, "system", "скрытые инструкции")
        self.store.add_message(self.cid, "user", "ghp_example")
        self.store.add_message(self.cid, "user", "приложение\n\n[Контекст файла: a.txt]\nматериалы")
        self.store.add_message(self.cid, "user", "вложение", "Vision")
        self.store.add_message(self.cid, "user", "a" * 385 + " пароль личный")
        self.store.add_message(self.store.create_temporary(), "user", "временно")
        self.store.add_message(self.project_chat, "user", "другой проект")
        excluded = self.store.create_conversation()
        self.store.set_options(excluded, excluded=True)
        self.store.add_message(excluded, "user", "бюджет")
        with local_ollama() as (base, calls):
            result = self.search("машина", base=base, model="local", enabled=True)
        self.assertTrue(result.semantic)
        self.assertEqual(result.scanned, 2)
        self.assertEqual([h.excerpt for h in result.hits], ["автомобиль"])
        self.assertEqual([name for name, _ in calls], ["/api/tags", "/api/embed", "/api/embed"])
        self.assertEqual([s for _, body in calls if body for s in body["input"]], ["машина", "спутник", "автомобиль"])

    def test_remote_cloud_disabled_pressure_and_sensitive_queries_never_connect(self):
        self.store.add_message(self.cid, "user", "движок")
        with patch("history_search.installed") as installed:
            for base, model, enabled, pressure in (
                ("https://example.com", "local", True, False),
                ("http://localhost", "remote-cloud:latest", True, False),
                ("http://localhost", "local", False, False),
                ("http://localhost", "local", True, True),
            ):
                result = self.search(base=base, model=model, enabled=enabled, pressure=pressure)
                self.assertEqual(len(result.hits), 1)
                self.assertFalse(result.semantic)
                self.assertTrue(result.reason)
            with self.assertRaises(ValueError):
                self.search("password=abcdef", base="http://localhost", model="local", enabled=True)
            installed.assert_not_called()
        self.assertTrue(protected_text("x" * 500 + " github_pat_example"))

    def test_redirect_and_local_remote_alias_never_forward_history(self):
        self.store.add_message(self.cid, "user", "движок")
        with local_ollama(redirect=True) as (base, calls):
            alias = self.search(base=base, model="alias", enabled=True)
            self.assertFalse(alias.semantic)
            self.assertEqual(calls, [("/api/tags", None)])
            result = self.search(base=base, model="local", enabled=True)
            self.assertFalse(result.semantic)
            self.assertEqual(len(result.hits), 1)
            self.assertEqual([name for name, _ in calls], ["/api/tags", "/api/tags", "/api/embed"])

    def test_old_messages_rank_first_without_materializing_the_database(self):
        self.store.add_message(self.cid, "user", "движок для проекта")
        for _ in range(3 * LIMIT):
            self.store.add_message(self.cid, "assistant", "движок")
        progress = []
        result = self.search("движок для проекта", progress=progress.append)
        self.assertEqual(len(result.hits), LIMIT)
        self.assertEqual(result.hits[0].excerpt, "движок для проекта")
        self.assertEqual(progress[0], BATCH)
        self.assertEqual(progress[-1], 3 * LIMIT + 1)

    def test_semantic_search_in_late_passages_yields_one_result_per_message(self):
        message = "Первое предложение. " * 120 + "автомобиль " * 110
        self.store.add_message(self.cid, "assistant", message)
        sizes = []

        def vectors(base, model, texts, stop):
            sizes.append(len(texts))
            return [[1, 0] if "автомобиль" in s or s == "машина" else [0, 1] for s in texts]

        with patch("history_search.installed", return_value={"local"}), patch(
            "history_search._embeddings", side_effect=vectors
        ):
            result = self.search("машина", base="http://localhost", model="local", enabled=True)
        self.assertTrue(result.semantic)
        self.assertEqual(len(result.hits), 1)
        self.assertTrue(1 < max(sizes) <= BATCH)

    def test_mid_run_embedding_failure_discards_incomparable_scores(self):
        self.store.add_message(self.cid, "user", "движок")
        for _ in range(BATCH):
            self.store.add_message(self.cid, "assistant", "диалог")
        with patch("history_search.installed", return_value={"local"}), patch(
            "history_search._embeddings", side_effect=[[[1, 0]], [[1, 0]] * BATCH, TimeoutError()]
        ):
            result = self.search(base="http://localhost", model="local", enabled=True)
        self.assertFalse(result.semantic)
        self.assertEqual([h.excerpt for h in result.hits], ["движок"])

    def test_cancel_between_batches(self):
        for _ in range(2 * BATCH):
            self.store.add_message(self.cid, "user", "движок")
        stop = threading.Event()
        with self.assertRaises(Stopped):
            search_history(self.store.path, "движок", stop, progress=lambda count: stop.set())


class HistoryUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["ish-history-tests"])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name) / "История.db")
        self.addCleanup(self.store.close)
        self.tasks = TaskService(threads=1)
        self.addCleanup(self.tasks.shutdown)
        config = dict(mode="Авто", auto_memory=True, memory_semantic_enabled=False,
                      updates_dir=str(Path(directory.name) / "Updates"))
        self.host = SimpleNamespace(
            store=self.store, config=config, tasks=self.tasks, busy=False,
            ask=Mock(return_value="Готово"), notify=Mock(), save_config=config.update,
            resource_governor=Mock(), workshop=Mock(), backups=Mock(), latencies={},
            plugin_manager=Mock(build_skill_prompt=Mock(return_value=""),
                                try_handle_command=Mock(return_value=None)),
            research_library=None, research=Mock(), windows=Mock(), show_page=Mock(),
        )
        self.page = ChatPage(self.host)
        self.addCleanup(self.page.deleteLater)
        self.addCleanup(self.page.shutdown)
        self.cid = self.page.current_id
        self.idle()

    def idle(self):
        end = time.monotonic() + 4
        while self.tasks.active and time.monotonic() < end:
            self.app.processEvents()
            time.sleep(.005)
        self.assertFalse(self.tasks.active)

    def test_search_navigation_older_than_page_size(self):
        other = self.store.create_conversation()
        self.store.add_message(other, "user", "Забытый рецепт")
        for i in range(PAGE_SIZE + 1):
            self.store.add_message(other, "assistant", f"Ответ {i}")
        self.page.set_prompt("Черновик")
        next(b for b in self.page.sidebar.findChildren(QPushButton) if b.text() == "Поиск по смыслу").click()
        dialog = self.page.history_dialog
        dialog.query.setText("рецепт")
        dialog.run.click()
        self.idle()
        self.assertIn("Поиск по словам", dialog.status.text())
        self.assertEqual(dialog.matches.count(), 1)
        dialog.jump.click()
        self.assertEqual(self.page.current_id, other)
        self.assertIn("Забытый рецепт", self.page.transcript.toPlainText())
        self.assertTrue(self.page.transcript.textCursor().hasSelection())
        self.assertIsNone(self.page.history_dialog)
        self.page.open_chat(self.cid)
        self.assertEqual(self.page.input.toPlainText(), "Черновик")

    def test_cancel_ignores_late_results_and_clears_dialog(self):
        self.page.find_history()
        dialog = self.page.history_dialog
        dialog.query.setText("Работа")
        started, stopped = threading.Event(), threading.Event()

        def wait(path, query, stop, **kw):
            started.set()
            if stop.wait(2):
                stopped.set()
            raise Stopped()

        with patch("qt_conversations.search_history", side_effect=wait):
            dialog.run.click()
            self.assertTrue(started.wait(2))
            dialog.reject()
            self.idle()
        self.assertTrue(stopped.is_set())
        self.assertIsNone(self.page.history_dialog)

    def test_agent_command_is_local_until_explicit_handoff(self):
        self.page.set_prompt("/Агент  Исправь запуск\nПроверь замеры")
        self.page.send()
        self.host.show_page.assert_called_once_with("workshop")
        self.host.show_page.return_value.start_agent.assert_called_once_with("Исправь запуск\nПроверь замеры")
        self.host.ask.assert_not_called()
        self.assertEqual(self.store.get_messages(self.cid), [])
        self.assertFalse(self.page.input.toPlainText())
        self.host.show_page.return_value.start_agent.return_value = False
        self.page.set_prompt("/агент Проверь")
        self.page.send()
        self.assertEqual(self.page.input.toPlainText(), "/агент Проверь")

    def test_reject_unsafe_empty_and_private_agent_requests(self):
        for text in ("/агент", "/агент токен: aaa"):
            self.page.set_prompt(text)
            self.page.send()
        self.page.attach_material("Личное", "данные")
        self.page.set_prompt("/агент Проверь")
        self.page.send()
        self.page.new_chat(True)
        self.page.set_prompt("/агент Проверь")
        self.page.send()
        self.page.find_history()
        self.assertIsNone(self.page.history_dialog)
        self.page.new_chat()
        self.page._options(excluded=True)
        self.page.set_prompt("/агент Проверь")
        self.page.send()
        self.host.show_page.assert_not_called()
        self.host.ask.assert_not_called()
        self.assertEqual(self.store.get_messages(self.cid), [])

    def test_project_correction_only_enters_its_own_chat_and_branches(self):
        project = self.store.workspace.add_project("Зелёный")
        set_chat_project(self.store, self.cid, project)
        self.host.config.update(memory=["Личный факт"])
        self.page.set_prompt("Поправка: Пишем на Python")
        self.page.send()
        self.idle()
        self.assertEqual(self.host.ask.call_args.kwargs["memory"], ["Пишем на Python"])
        self.assertIn("Зелёный", self.page.subtitle.full_text)
        self.page.revise(True)
        self.assertEqual(chat_project(self.store, self.page.current_id)[0], project)
        self.page.new_chat()
        self.page.set_prompt("Какой язык?")
        self.page.send()
        self.idle()
        self.assertEqual(self.host.ask.call_args.kwargs["memory"], ["Личный факт"])
