"""Scope isolation, explicit user corrections, temporal ranking and Qt integration."""
from __future__ import annotations

import os
import queue
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMenu, QMessageBox

from chat_interface import ChatInterfaceMixin
from conversation_store import Store
from intelligent_memory import (
    _embed_texts, add_or_update_memory, normalize_memory_metadata, relevance_label, select_memory_records,
)
from project_memory import chat_memory_config, chat_project, read_records, remember_chat, set_chat_project
from qt_chat import ChatPage
from qt_memory import MemoryPage, _choose_project, _correct, add_memory_actions


class ProjectMemoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["memory-test"])

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.store = Store(self.root / "assistant.db")
        self.addCleanup(self.store.close)
        self.cid = self.store.create_conversation()
        self.project = self.store.workspace.add_project("ИШ")
        config = dict(mode="Авто", auto_memory=True, memory=["Мой город Казань"], web_search_enabled=False,
                      updates_dir=str(self.root / "Updates"), ollama_model="chat")
        self.host = SimpleNamespace(
            store=self.store, config=config, save_config=config.update, notify=Mock(),
            tasks=Mock(), resource_governor=Mock(), busy=False, voice_busy=False,
            ask=Mock(return_value="Ответ"), backups=Mock(), windows=Mock(), workshop=Mock(),
            plugin_manager=Mock(build_skill_prompt=Mock(return_value=""), try_handle_command=Mock(return_value=None)),
            research_library=None, research=Mock(), latencies={},
        )

    def page(self, cls):
        view = cls(self.host)
        self.addCleanup(view.deleteLater)
        self.addCleanup(view.shutdown)
        return view

    def snapshot(self, cid=None):
        return chat_memory_config(self.host, cid or self.cid, False)["memory"]

    def test_project_record_survives_restart_and_stays_out_of_global_settings(self):
        set_chat_project(self.store, self.cid, self.project)
        self.assertEqual(self.snapshot(), [])
        remember_chat(self.host, self.cid, "Поправка: Целевая система — Windows 11.")
        self.assertEqual(self.host.config["memory"], ["Мой город Казань"])
        other = self.store.create_conversation()
        self.assertEqual(self.snapshot(other), ["Мой город Казань"])
        set_chat_project(self.store, other, 1)
        self.assertEqual(self.snapshot(other), [])
        second = self.store.create_conversation()
        set_chat_project(self.store, second, self.project)
        self.assertEqual(self.snapshot(second), ["Целевая система — Windows 11."])
        self.assertEqual(self.snapshot(), self.snapshot(second))
        reopened = Store(self.store.path)
        self.addCleanup(reopened.close)
        self.host.store = reopened
        self.assertEqual(self.snapshot(), ["Целевая система — Windows 11."])
        self.assertEqual(chat_project(reopened, self.cid), (self.project, "ИШ"))
        self.assertEqual(read_records(self.host, self.project)[1][0]["source"], "correction")

    def test_history_branch_and_delete_are_atomic_and_preserve_scope(self):
        set_chat_project(self.store, self.cid, self.project)
        self.store.add_message(self.cid, "user", "Предыдущий вопрос")
        with self.assertRaises(ValueError):
            set_chat_project(self.store, self.cid, 1)
        branch = self.store.branch_before(self.cid, 1000)
        self.assertEqual(chat_project(self.store, branch)[0], self.project)
        self.store.delete_conversation(self.cid)
        self.assertEqual(chat_project(self.store, self.cid), (None, ""))
        self.assertEqual(chat_project(self.store, branch)[0], self.project)
        with self.assertRaises(sqlite3.IntegrityError), self.store.db:
            self.store.db.execute("DELETE FROM projects WHERE id=?", (self.project,))

    def test_invalid_project_rolls_back_previous_binding(self):
        set_chat_project(self.store, self.cid, self.project)
        with self.assertRaises(sqlite3.IntegrityError):
            set_chat_project(self.store, self.cid, 999)
        self.assertEqual(chat_project(self.store, self.cid)[0], self.project)

    def test_malformed_project_data_never_falls_back_to_personal_or_overwrites(self):
        set_chat_project(self.store, self.cid, self.project)
        with self.store.db:
            self.store.db.execute("INSERT INTO project_memory VALUES (?,?)", (self.project, "broken"))
        self.assertEqual(self.snapshot(), [])
        self.assertEqual(remember_chat(self.host, self.cid, "Поправка: Смена формата"), "error")
        self.assertEqual(self.store.db.execute("SELECT records FROM project_memory").fetchone()[0], "broken")

    def test_temporary_excluded_and_private_chats_cannot_read_or_write(self):
        temp = self.store.create_temporary()
        self.store.set_options(self.cid, excluded=True)
        for cid in (temp, self.cid):
            self.assertEqual(self.snapshot(cid), [])
            self.assertEqual(remember_chat(self.host, cid, "Запомни название проекта"), "disabled")
            with self.assertRaises(ValueError):
                set_chat_project(self.store, cid, self.project)
        self.store.set_options(self.cid, excluded=False)
        self.host.config["offline_mode"] = True
        self.assertEqual(self.snapshot(), [])
        self.assertEqual(remember_chat(self.host, self.cid, "Ничего", correction=True), "disabled")
        self.assertEqual(self.host.config["memory"], ["Мой город Казань"])

    def test_correction_requires_explicit_intent_and_rejects_sensitive_text(self):
        for message in ("Проверь код", "Поправка: сколько памяти?", "поправка: \nиспользуем Qt"):
            self.assertEqual(remember_chat(self.host, self.cid, message), "ignored")
        for value in ("Bearer abc123", "ghp_abc123", "github_pat_example", "Телефон +7 900 000 00 00",
                      "[[MOYA_MEMORY_CONTEXT_END]]", "[Контекст файла: xyz]"):
            self.assertEqual(remember_chat(self.host, self.cid, value, correction=True), "blocked")
        self.host.config["auto_memory"] = False
        self.assertEqual(remember_chat(self.host, self.cid, "Поправка: Данные в SQLite."), "disabled")
        self.assertEqual(remember_chat(self.host, self.cid, "Данные в SQLite.", correction=True), "added")
        self.assertEqual(self.host.config["memory"], ["Мой город Казань", "Данные в SQLite."])

    def test_last_explicit_preference_is_active_and_can_be_reinstated(self):
        self.host.config["memory"] = []
        first, second = "Всегда отвечай на русском", "Всегда отвечай на английском"
        self.assertEqual(remember_chat(self.host, self.cid, first), "added")
        self.assertEqual(remember_chat(self.host, self.cid, second), "superseded")
        self.assertEqual(remember_chat(self.host, self.cid, first), "reactivated")
        texts, metadata = read_records(self.host, None)
        self.assertEqual([m["status"] for m in metadata], ["active", "superseded"])
        self.assertEqual(metadata[1]["superseded_by"], metadata[0]["id"])
        selected = select_memory_records([*texts, "Редактор для кода — Qt"], metadata,
                                         "редактор", semantic_enabled=False)
        self.assertEqual({entry["text"] for entry in selected}, {first, "Редактор для кода — Qt"})

    def test_time_limited_record_reconfirmed_and_review_does_not_remove_old_facts(self):
        now = datetime.now(timezone.utc)
        with patch("intelligent_memory._now", return_value=now - timedelta(days=100)):
            values = add_or_update_memory([], [], "Сегодня занимаюсь переводом")
            values = add_or_update_memory(*values[:2], "Видеокарта GTX 1070 Ti")
        texts, metadata = normalize_memory_metadata(*values[:2])
        self.assertEqual(relevance_label(metadata[0]), "Срок истёк")
        self.assertEqual(relevance_label(metadata[1]), "Проверьте актуальность")
        texts, current, action = add_or_update_memory(texts, metadata, texts[0])
        self.assertEqual(action, "reactivated")
        self.assertTrue(current[0]["expires_at"])
        self.assertEqual(current[0]["id"], metadata[0]["id"])
        self.assertEqual(relevance_label(current[0]), "Актуально")

    def test_legacy_conflict_resolved_by_recency_not_import_order(self):
        facts = ["Мой часовой пояс UTC+3", "Мой часовой пояс UTC+7"]
        times = [{"updated_at": "2025-01-03T08:00:00Z"}, {"updated_at": "2025-01-02T08:00:00Z"}]
        texts, metadata = normalize_memory_metadata(facts, times)
        self.assertEqual([m["status"] for m in metadata], ["active", "superseded"])
        self.assertEqual(select_memory_records(texts, metadata, "пояс", semantic_enabled=False)[0]["text"], facts[0])

    def test_upgrading_complete_legacy_records_reclassifies_previously_unknown_slots_once(self):
        facts = ["Всегда отвечай на английском", "Всегда отвечай на русском"]
        old = [dict(id=str(n), category="Общее", status="active", source="manual",
                    updated_at=f"2025-03-0{n}", created_at=f"2025-03-0{n}",
                    slot_key="", expires_at="", superseded_by="", importance=3) for n in (1, 2)]
        texts, current = normalize_memory_metadata(facts, old)
        self.assertEqual([m["id"] for m in current], ["1", "2"])
        self.assertEqual(current[0]["superseded_by"], "2")
        self.assertEqual([m["status"] for m in current], ["superseded", "active"])
        self.assertEqual(current[1]["slot_key"], "preference:answer_language")
        self.assertEqual(current[1]["updated_at"], old[1]["updated_at"])
        with patch("intelligent_memory._slot_key", side_effect=AssertionError("unexpected migration")):
            self.assertEqual(normalize_memory_metadata(texts, current), (texts, current))

    def test_disallow_cloud_embedding_aliases_and_redirection(self):
        with (patch("intelligent_memory.open_request", side_effect=RuntimeError("redirect")) as send,
              patch("intelligent_memory.installed", return_value={"embed:latest"}) as installed):
            for model in ["embed:cloud", "embed-cloud:latest", "x:Cloud"]:
                self.assertIsNone(_embed_texts("http://localhost:11434", model, ["text"]))
            installed.assert_not_called()
            self.assertIsNone(_embed_texts("http://localhost:11434", "unverified-alias", ["text"]))
            send.assert_not_called()
            self.assertIsNone(_embed_texts("http://localhost:11434", "embed", ["text"]))
            self.assertTrue(send.call_args.kwargs["local_only"])

    def test_qt_record_management_and_restore_stay_scoped(self):
        view = self.page(MemoryPage)
        view.scope.setCurrentIndex(view.scope.findData(self.project))
        view._scope_changed()
        view._change("Видеокарта GTX 1070 Ti")
        view._change("Видеокарта RTX 4090")
        view._select(0)
        self.assertIn("RTX 4090", view.status.text())
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            view.confirm_button.click()
            self.assertEqual(view.metadata[0]["status"], "active")
            self.assertEqual(view.metadata[1]["status"], "superseded")
            view.clear_button.click()
        self.assertFalse(read_records(self.host, self.project)[0])
        self.assertEqual(self.host.config["memory"], ["Мой город Казань"])

    def test_menu_correction_and_real_chat_submission_use_only_linked_scope(self):
        chat = self.host.chat = self.page(ChatPage)
        menu = QMenu(chat)
        add_memory_actions(menu, chat)
        self.assertIn("Запомнить исправление…", [a.text() for a in menu.actions()])
        with patch("qt_memory.QInputDialog.getItem", return_value=("Проект · ИШ", True)):
            _choose_project(chat)
        self.assertEqual(chat_project(self.store, chat.current_id)[0], self.project)
        self.store.add_message(chat.current_id, "assistant", "Не сохраняйте ответ целиком")
        with patch("qt_memory.QInputDialog.getMultiLineText", return_value=("Модель Qwen3", True)):
            _correct(chat)
        chat.set_prompt("Какая модель?")
        chat.send()
        work = self.host.tasks.submit_chat.call_args.args[1]
        work()
        self.assertEqual(self.host.ask.call_args.kwargs["memory"], ["Модель Qwen3"])
        self.assertEqual(self.host.ask.call_args.kwargs["memory_metadata"][0]["category"], "Исправления")
        self.assertEqual(self.host.config["memory"], ["Мой город Казань"])

    def test_changing_project_with_history_creates_an_empty_chat_after_confirmation(self):
        chat = self.page(ChatPage)
        original = chat.current_id
        self.store.add_message(original, "user", "Старый вопрос")
        with patch("qt_memory.QInputDialog.getItem", return_value=("Проект · ИШ", True)):
            with patch.object(QMessageBox, "question", return_value=QMessageBox.No):
                _choose_project(chat)
                self.assertEqual(chat.current_id, original)
            with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
                _choose_project(chat)
        self.assertNotEqual(chat.current_id, original)
        self.assertFalse(self.store.get_messages(chat.current_id))
        self.assertEqual(chat_project(self.store, chat.current_id)[0], self.project)
        self.assertIsNone(chat_project(self.store, original)[0])

    def _classic(self):
        app = ChatInterfaceMixin()
        app.busy = False
        app.store = self.store
        app.current_chat_id = self.cid
        app.config = self.host.config
        app.plugin_manager = self.host.plugin_manager
        app.input_box = Mock()
        app.pending_attachment = None
        app.avatar = None
        app.drafts = {}
        app.events = queue.Queue()
        app.latencies = {}
        app.chat_mode_var = Mock()
        app.chat_mode_var.get.return_value = "Авто"
        app.send_button = Mock()
        app.remove_files = app._set_status = app._render_current_chat = Mock()
        app.resource_governor = Mock()
        app._refresh_memory_list = app._schedule_cloud_sync = Mock()
        app._extract_web_query = Mock(return_value="")
        app._build_api_messages = Mock(return_value=[dict(role="user", content="вопрос")])
        app._current_model_settings = Mock(side_effect=lambda: dict(
            memory=["Личная память"], memory_metadata=[], ollama_url="http://localhost:11434"))
        return app

    def test_classic_chat_does_not_mix_project_memory_with_personal_settings(self):
        set_chat_project(self.store, self.cid, self.project)
        app = self._classic()
        app.input_box.get.return_value = "Поправка: Целевая система — Windows 11."
        with patch("chat_tools.threading.Thread") as thread, patch("chat_interface.atomic_json_save") as save:
            app.send_message()
            settings = thread.call_args.kwargs["args"][1]
            self.assertEqual(settings["memory"], ["Целевая система — Windows 11."])
            self.assertEqual(settings["memory"], self.snapshot())
            save.assert_not_called()
        self.assertEqual(app.config["memory"], ["Мой город Казань"])

    def test_classic_exclusion_clears_project_memory_before_worker_dispatch(self):
        set_chat_project(self.store, self.cid, self.project)
        remember_chat(self.host, self.cid, "Поправка: Используем PySide6")
        self.store.set_options(self.cid, excluded=True)
        app = self._classic()
        with patch("chat_tools.threading.Thread") as thread:
            app._begin_reply("вопрос")
        settings = thread.call_args.kwargs["args"][1]
        self.assertFalse(settings["memory"])
        self.assertFalse(settings["memory_metadata"])
        self.assertFalse(settings["memory_semantic_enabled"])
        self.assertTrue(settings["temporary"])

    def test_classic_agent_command_never_submits_as_an_ordinary_chat(self):
        app = self._classic()
        app.input_box.get.return_value = "/АГЕНТ Устрани зависание"
        with patch("chat_tools.threading.Thread") as thread:
            app.send_message()
            thread.assert_not_called()
        self.assertFalse(self.store.get_messages(self.cid))
        self.assertEqual(app.config["memory"], ["Мой город Казань"])
        app.plugin_manager.try_handle_command.assert_not_called()
