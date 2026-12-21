"""Qt history, private chat, drafts and the UI/worker request boundary."""
from __future__ import annotations

import os
import queue
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QMimeData, Qt, QUrl
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication, QPlainTextEdit

from conversation_store import Store
from qt_chat import ChatPage, FILE_MARKER, PAGE_SIZE
from qt_conversations import ConversationModel, HistoryReader, read_history
from qt_tasks import TaskService


class QtChatTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["ish-chat-tests"])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = Store(self.root / "данные #1.db")
        self.addCleanup(self.store.close)
        self.tasks = TaskService(threads=2)
        self.addCleanup(self.tasks.shutdown)
        config = dict(mode="Авто", auto_memory=False, ollama_model="chat",
                      updates_dir=str(self.root / "Updates"))
        self.errors = []
        self.tasks.error.connect(self.errors.append)
        self.host = SimpleNamespace(
            store=self.store, config=config, tasks=self.tasks, busy=False,
            ask=Mock(return_value="Готово"), notify=Mock(), save_config=config.update,
            resource_governor=Mock(), workshop=Mock(), backups=Mock(), latencies={},
            plugin_manager=Mock(build_skill_prompt=Mock(return_value=""),
                                try_handle_command=Mock(return_value=None)),
            research_library=None, research=Mock(), windows=Mock(),
        )
        self.page = ChatPage(self.host)
        self.addCleanup(self.page.deleteLater)
        self.addCleanup(self.page.shutdown)
        self.cid = self.page.current_id
        self.wait_idle()

    def wait_for(self, condition):
        until = time.monotonic() + 5
        while not condition():
            if time.monotonic() > until:
                self.fail(f"Timeout, task errors {self.errors}")
            self.app.processEvents()
            time.sleep(.005)
        self.assertEqual(self.errors, [])

    def wait_idle(self):
        self.wait_for(lambda: not self.tasks.active)

    def test_sidebar_uses_virtual_rows_and_ignores_outdated_results(self):
        sidebar = self.page.sidebar
        self.store.rename_conversation(self.cid, "Обычный")
        pinned = self.store.create_conversation("Важный проект")
        self.store.add_message(pinned, "user", "ПРОВЕРКА")
        self.store.set_options(pinned, pinned=True, folder="Работа")
        with self.store.db:
            self.store.db.executemany("INSERT INTO conversations VALUES (?, ?, ?, ?)",
                                      [(str(i), f"Чат {i}", "", "") for i in range(1000)])
        sidebar.reload()
        self.wait_idle()
        self.assertEqual(sidebar.model.rowCount(), 1002)
        self.assertEqual(sidebar.model.index(0).data(ConversationModel.Row)["id"], pinned)
        self.assertTrue(sidebar.list.uniformItemSizes())
        self.assertIsNone(sidebar.list.indexWidget(sidebar.model.index(0)))
        self.assertFalse(sidebar.grab().isNull())
        sidebar.folders.setCurrentIndex(1)
        self.assertEqual(sidebar.model.rowCount(), 1)
        sidebar.folders.setCurrentIndex(0)
        sidebar.search.setText("Обычный")
        sidebar.reload()
        sidebar.search.setText("проверка")
        sidebar.reload()
        self.wait_idle()
        self.assertEqual(sidebar.model.rowCount(), 1)
        self.assertEqual(sidebar.model.index(0).data(), "Важный проект")
        self.assertEqual(self.page.current_id, self.cid)
        sidebar.list.setCurrentIndex(sidebar.model.index(0))
        self.assertEqual(self.page.current_id, pinned)

    def test_worker_database_is_read_only_and_temporary_chat_not_saved(self):
        self.page.new_chat(True)
        cid = self.page.current_id
        self.store.add_message(cid, "user", "временный")
        self.page.refresh()
        self.wait_idle()
        self.assertEqual(self.page.sidebar.model.rowCount(), 2)
        token = threading.Event()
        reader = HistoryReader(self.store.path, token)
        try:
            self.assertIsNone(reader.get_conversation(cid))
            with self.assertRaises(sqlite3.OperationalError):
                reader.create_conversation()
        finally:
            reader.close()
        token.set()
        self.assertEqual(read_history(self.store.path, "", [], token), ([], []))

    def test_paging_and_branching_preserve_original_and_draft(self):
        for i in range(PAGE_SIZE + 1):
            self.store.add_message(self.cid, "user", f"строка {i}.")
        page = self.page
        page.refresh()
        self.assertNotIn("строка 0.", page.transcript.toPlainText())
        page._older()
        self.assertIn("строка 0.", page.transcript.toPlainText())
        self.assertNotIn("строка 1.", page.transcript.toPlainText())
        page._newer()
        page.set_prompt("Черновик")
        page.attach_material("Заметка", "План")
        page.revise(True)
        self.assertNotEqual(page.current_id, self.cid)
        self.assertEqual(len(self.store.get_messages(page.current_id)), PAGE_SIZE)
        self.assertEqual(page.input.toPlainText(), f"строка {PAGE_SIZE}.")
        self.assertNotIn(page.current_id, page.drafts)
        page.open_chat(self.cid)
        self.assertEqual(page.input.toPlainText(), "Черновик")
        self.assertEqual(page.drafts[self.cid].content(), ("Заметка", "План"))
        self.wait_idle()

    def test_paste_file_and_send_from_worker(self):
        path = self.root / "план.txt"
        path.write_text("текст документа", encoding="utf-8")
        data = QMimeData()
        data.setUrls([QUrl.fromLocalFile(str(path))])
        self.page.input.insertFromMimeData(data)
        self.wait_for(lambda: not self.page.drafts[self.cid].busy)
        self.assertEqual(self.page.drafts[self.cid].content(), (path.name, "текст документа"))
        worker = []

        def answer(messages, **options):
            worker.append((threading.get_ident(), messages))
            options["job"].source = "Локально"
            return "Проверено"

        self.host.ask.side_effect = answer
        self.page.set_prompt("Проверь")
        event = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(self.page.input, event)
        self.wait_idle()
        self.assertEqual(self.store.last_answer(self.cid), "Проверено")
        self.assertNotEqual(worker[0][0], threading.get_ident())
        self.assertIn(FILE_MARKER, worker[0][1][-1]["content"])
        self.assertIn("текст документа", worker[0][1][-1]["content"])
        self.assertNotIn("текст документа", self.page.transcript.toPlainText())
        self.assertIn("Локально", self.page.transcript.toPlainText())
        self.host.workshop.observe.assert_not_called()
        self.host.backups.mark_dirty.assert_called()

    def test_private_chat_and_secret_never_use_web_or_save_memory(self):
        self.host.config.update(mode="Только онлайн", auto_memory=True, memory=["факт"])
        with patch("qt_chat.search_and_fetch") as search:
            for temporary, prompt in ((True, "/поиск мой город"), (False, "/поиск пароль test")):
                self.page.new_chat(temporary)
                self.page.set_prompt(prompt)
                self.page.send()
                self.wait_idle()
                self.assertEqual(self.store.last_answer(self.page.current_id), "Готово")
                self.assertTrue(self.host.ask.call_args.kwargs["local_only"])
                self.assertEqual(self.host.ask.call_args.kwargs["memory"], [])
                if temporary:
                    self.host.backups.mark_dirty.assert_not_called()
            search.assert_not_called()
        self.host.workshop.observe.assert_not_called()
        self.host.plugin_manager.try_handle_command.assert_not_called()

    def test_declined_online_confirmation_does_not_send(self):
        approved = []

        def confirm(messages, **options):
            options["job"].approve("https://example.invalid", messages)
            approved.append(True)

        self.host.ask.side_effect = confirm
        self.page.set_prompt("<img src='http://example.invalid/test'>")
        self.page.send()
        self.wait_for(lambda: self.page._approval is not None)
        viewer = self.page._approval.findChild(QPlainTextEdit)
        self.assertTrue(viewer.isReadOnly())
        self.assertIn("<img", viewer.toPlainText())
        self.page._approval.reject()
        self.wait_idle()
        self.assertEqual(approved, [])
        self.assertFalse(self.host.busy)
        self.assertEqual(self.store.last_answer(self.cid), "")

    def test_late_answer_after_cancel_cannot_overwrite_another_chat(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def reply(messages, job, **options):
            job.token("поток")
            release.wait(5)
            return "отменён"

        self.host.ask.side_effect = reply
        self.page.set_prompt("Вопрос")
        self.page.send()
        self.wait_for(lambda: "поток" in self.page.transcript.toPlainText())
        old = self.page.generation
        self.page.stop()
        self.page.new_chat()
        self.assertTrue(old.cancel.is_set())
        self.host.ask.side_effect = None
        self.page.set_prompt("Новый вопрос")
        self.page.send()
        release.set()
        self.wait_idle()
        self.assertEqual(self.store.last_answer(self.cid), "")
        self.assertEqual(self.store.last_answer(self.page.current_id), "Готово")
        self.assertFalse(self.host.busy)

    def test_latency_survives_fast_completion_and_local_mode_remains_private(self):
        def answer(messages, job, **options):
            job.emit("latency", ("local", .1))
            return "Да"

        self.host.config.update(mode="Только локально")
        self.host.ask.side_effect = answer
        self.page.set_prompt("Проверка")
        self.page.send()
        self.wait_idle()
        self.page._receive()
        self.assertEqual(self.host.latencies, {"local": .1})
        self.assertTrue(self.host.ask.call_args.kwargs["local_only"])

    def test_changing_chat_or_privacy_cancels_voice_input(self):
        self.host.voice_busy = True
        self.page.new_chat()
        self.host.windows.cancel_recording.assert_called_once()
        self.host.windows.cancel_recording.reset_mock()
        self.page._options(excluded=True)
        self.host.windows.cancel_recording.assert_called_once()
        self.wait_idle()

    def test_preview_from_background_chat_is_dismissed(self):
        self.page.attach_material("Заметка", "123")
        draft = self.page.drafts[self.cid]
        self.page.new_chat()
        response = queue.Queue()
        self.page._attachment_event(self.cid, draft, "preview", ("file.png", None, True, response))
        self.assertIsNone(response.get_nowait())
        self.wait_idle()
