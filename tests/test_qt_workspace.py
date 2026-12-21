"""Qt projects and Discord studio, using isolated storage and no network calls."""
import gc
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from code_edits import EditRequest
from conversation_store import Store
from discord_project import COMMANDS
from plugin_manager import PluginManager
from qt_discord import DiscordPage
from qt_tasks import TaskService
from qt_workspace import WorkspacePage


APP_ID = "123456789012345678"
READY = dict(type="ready", owner_id="234567890123456789", name="ИШ", application_id=APP_ID)


class QtWorkspaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])

    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch("qt_discord.DATA_DIR", self.base))
        self.host = SimpleNamespace(
            store=Store(self.base / "база #1.sqlite"), smoke=True, tasks=Mock(), notify=Mock(),
            plugin_manager=PluginManager(self.base), chat=Mock(), show_page=Mock(), ask=Mock(),
            config={"ollama_url": "http://localhost:11434", "ollama_model": "qwen3:8b"},
            save_config=Mock(), research=Mock(), busy=False, research_busy=False,
            resource_governor=Mock(), _database_restore_in_progress=False,
        )
        self.host.resource_governor.last_snapshot.throttled = False
        self.addCleanup(self.host.store.close)
        self.page = WorkspacePage(self.host)
        self.addCleanup(self.page.deleteLater)
        self.addCleanup(self.page.shutdown)
        self.db = self.host.store.workspace

    def test_virtual_table_search_and_chat_attachment_are_scoped_by_project(self):
        other = self.db.add_project("Другой")
        self.page.refresh()
        self.db.save(other, "Черновик", "СЕКРЕТНАЯ ТЕМА")
        self.db.save(1, "Памятка", "Совсем другой текст")
        key = self.db.save(1, "<img src='x'>", "Искомая тема")
        self.page.query.setText("ТЕМА")
        self.page.refresh_docs()
        model = self.page.docs.model()
        self.assertEqual(model.rowCount(), 1)
        self.assertEqual(model.index(0, 1).data(), "<img src='x'>")
        self.assertNotIn("<img", model.index(0, 1).data(Qt.ToolTipRole))
        self.page.docs.selectRow(0)
        self.assertEqual(self.page.docs.key(), key)
        self.page.attach()
        self.host.chat.attach_material.assert_called_once_with("<img src='x'>", "Искомая тема")
        self.host.show_page.assert_called_once_with("chat")
        self.page.projects.setCurrentIndex(1)
        self.page.select()
        self.assertEqual(self.page.project, other)
        self.assertEqual(model.index(0, 1).data(), "Черновик")
        self.assertIsNone(self.page.docs.key())

    def test_background_sqlite_search_returns_only_the_latest_query(self):
        gc.collect()  # Dispose of any Tk fixtures from older suites on the main thread.
        for n in range(500):
            self.db.save(1, f"Материал {n}", "описание")
        host = self.host
        host.smoke = False
        host.tasks = TaskService(threads=1)
        self.addCleanup(host.tasks.shutdown)
        self.page.query.setText("описание")
        self.page.refresh_docs()
        first = self.page.search_job
        self.page.query.setText("МАТЕРИАЛ 365")
        self.page.refresh_docs()
        self.assertTrue(first.cancelled.is_set())
        deadline = time.monotonic() + 5
        while host.tasks.active and time.monotonic() < deadline:
            self.qt.processEvents()
            time.sleep(.005)
        self.assertEqual(host.tasks.active, 0)
        self.assertEqual(self.page.docs.rows.rowCount(), 1, self.page.count.text())
        self.assertEqual(self.page.docs.rows.index(0, 1).data(), "Материал 365")

    def test_scheduled_web_is_deferred_but_local_journal_still_runs(self):
        self.page.open_tab("tasks")
        self.assertEqual(self.page.tabs.currentIndex(), 1)
        self.db.schedule(1, "Исследование", "Статьи", 1, 0)
        self.db.schedule(1, "Запись в журнал", "Итоги", 2, 0)
        for setting in ({"offline_mode": True}, {"smart_routing_preference": "privacy"}):
            self.host.config = setting
            self.page.tick()
            self.host.research.start_search.assert_not_called()
        self.assertEqual(self.page.docs.rows.index(0, 1).data(), "Итоги")
        self.host.config = {}
        self.page.tick()
        self.page.tick()
        self.host.research.start_search.assert_called_once_with("Статьи", automatic=True)

    def test_imported_skill_inactive_until_explicitly_enabled(self):
        self.page.open_tab("plugins")
        path = self.base / "sample.json"
        path.write_text(json.dumps(dict(name="Кратко", instructions="Ответь кратко", enabled=True)))
        with patch("qt_workspace.QFileDialog.getOpenFileName", return_value=(str(path), "")):
            self.page.import_skill()
        manager = self.host.plugin_manager
        self.assertEqual(manager.build_skill_prompt(), "")
        self.page.plugins.selectRow(0)
        self.page.toggle()
        self.assertIn("Ответь кратко", manager.build_skill_prompt())
        with patch("qt_workspace.confirm", return_value=False):
            self.page.toggle_python()
        self.assertFalse(manager.enabled_python)
        self.host.save_config.assert_not_called()

    def bind(self):
        self.page.open_tab("discord")
        discord = self.page.discord
        self.assertIsNone(discord.project)
        discord.identifier.setText(APP_ID)
        discord.bind_bot()
        self.assertEqual(discord.application_id, APP_ID)
        return discord

    def test_one_link_reopens_without_token_or_automatic_execution(self):
        discord = self.bind()
        discord.token.setText("placeholder")
        discord.editor.appendPlainText("# changed")
        with patch("qt_discord.QMessageBox.question", return_value=QMessageBox.Cancel):
            self.assertFalse(self.page.can_close())
        with patch("qt_discord.QMessageBox.question", return_value=QMessageBox.Yes):
            self.assertTrue(self.page.can_close())
        other = DiscordPage(self.host)
        self.addCleanup(other.deleteLater)
        self.addCleanup(other.shutdown)
        self.assertEqual(other.project.root, self.base / "DiscordBot")
        self.assertEqual(other.editor.toPlainText(), discord.editor.toPlainText())
        self.assertEqual(other.token.text(), "")
        self.assertIsNone(other.runner)
        self.assertFalse(other.send_button.isEnabled())
        self.host.tasks.submit.assert_not_called()

    def test_command_editor_does_not_overwrite_disk_or_unsaved_changes(self):
        discord = self.bind()
        discord.switch_file(COMMANDS)
        discord.editor.appendPlainText(" ")
        with self.assertRaisesRegex(ValueError, "сохраните"):
            discord._command_data(new=True)
        self.assertTrue(discord.save())
        original, items, _ = discord._command_data(new=True)
        items.append(dict(name="новая", description="Пример", reply="Привет"))
        discord._store_commands(original, items)
        self.assertEqual(discord.project.commands(), items)
        self.assertEqual(discord.command_model.rowCount(), len(items))
        discord.project.save(COMMANDS, original, discord.project.read(COMMANDS))
        with self.assertRaisesRegex(ValueError, "изменены вне"):
            discord._command_data(new=True)
        self.assertEqual(discord.project.read(COMMANDS), original)

    def test_owner_dm_requires_matching_ack_and_offline_cancels_pending_reply(self):
        discord = self.bind()
        runner = discord.runner = Mock(cancelled=threading.Event())
        discord._event(READY)
        discord.outgoing.setText("Вопрос")
        discord.send_dm()
        discord.send_dm()
        runner.send.assert_called_once()
        key = runner.send.call_args.args[0]["id"]
        discord._event(dict(type="sent", id="unrelated"))
        self.assertEqual(discord.outgoing.text(), "Вопрос")
        discord._event(dict(type="sent", id=key))
        self.assertEqual(discord.outgoing.text(), "")
        discord._event(dict(type="ask", id="request", text="Как дела?"))
        job = discord.answer_job
        finish = self.host.tasks.submit.call_args.args[2]
        discord._event(dict(type="offline"))
        self.assertTrue(job.cancel.is_set())
        finish("Поздний ответ")
        runner.send.assert_called_once()
        self.assertFalse(discord.send_button.isEnabled())

    def test_discord_code_stays_local_with_a_cloud_coder_override(self):
        discord = self.bind()
        self.host.config["developer_coder_model"] = "example:cloud"
        with patch("qt_discord.QInputDialog.getMultiLineText", return_value=("Обнови", True)) as prompt:
            discord.suggest()
        prompt.assert_not_called()
        self.host.tasks.submit.assert_not_called()
        self.assertIn("локальная модель", discord.status.text())

    def test_long_error_remains_available_without_expanding_the_window(self):
        discord = self.bind()
        before = discord.minimumSizeHint()
        error = "Путь " + "файл" * 150
        discord.error(ValueError(error))
        self.assertEqual(discord.status.text(), error)
        self.assertIn(error, discord.output.toPlainText())
        self.assertEqual(discord.minimumSizeHint(), before)

    def test_local_edit_request_updates_editor_only_after_review(self):
        discord = self.bind()
        path = "extensions/demo.py"
        discord.project.save(path, "value = 1\n", None)
        discord.switch_file(path)
        self.host.ask.return_value = json.dumps({"edits": [dict(path=path, old="value = 1", new="value = 2")]})
        with patch("qt_discord.QInputDialog.getMultiLineText", return_value=("Обнови value", True)):
            discord.suggest()
        _, generate, offer, _ = self.host.tasks.submit.call_args.args
        diff = generate()
        self.assertIsInstance(self.host.ask.call_args.args[0], EditRequest)
        self.assertTrue(self.host.ask.call_args.kwargs["local_only"])
        with patch("qt_discord.text_view", return_value=True):
            offer(diff)
        self.assertEqual(discord.editor.toPlainText(), "value = 2\n")
        self.assertEqual(discord.project.read(path), "value = 1\n")
        self.assertTrue(discord.editor.document().isModified())
        with patch("qt_discord.text_view") as review:
            offer(diff)
            review.assert_not_called()
        discord.editor.undo()
        self.assertEqual(discord.editor.toPlainText(), "value = 1\n")
