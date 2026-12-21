"""Desktop draft lifecycle without credentials, network or real user data."""
from __future__ import annotations

import os
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMessageBox, QPlainTextEdit

from backup_manager import create_backup
from chat_stream import Stopped
from conversation_store import Store
from qt_chat import ChatPage
from qt_drafts import DraftStore, bind_workshop


class DraftTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["ish-drafts-test"])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = Store(self.root / "assistant.db")
        self.addCleanup(self.store.close)
        self.envelopes = {}
        protection = patch("qt_drafts.dpapi_transform", side_effect=self.protect)
        self.dpapi = protection.start()
        self.addCleanup(protection.stop)
        self.drafts = DraftStore(self.root)
        self.host = SimpleNamespace(
            config=dict(mode="Авто", auto_memory=False), draft_store=self.drafts, store=self.store,
            notify=Mock(), record_error=Mock(), tasks=Mock(), busy=False,
            resource_governor=Mock(), workshop=Mock(), backups=Mock(), windows=Mock(),
            ask=Mock(), plugin_manager=Mock(), research_library=None,
        )

    def protect(self, data, protect, **kwargs):
        # A fake DPAPI vault, accepting only previously issued envelopes.
        if protect:
            envelope = b"stub-" + str(len(self.envelopes)).encode()
            self.envelopes[envelope] = data
            return envelope
        if data not in self.envelopes:
            raise OSError("Unrecognized envelope")
        return self.envelopes[data]

    def page(self):
        page = ChatPage(self.host)
        self.addCleanup(page.deleteLater)
        self.addCleanup(page.shutdown)
        return page

    def test_multiple_chat_drafts_and_workshop_are_independent_across_restart(self):
        page = self.page()
        first = page.current_id
        text = "Вопрос\nсо второй строкой"
        page.set_prompt(text)
        page.attach_material("Пример", "private-file-body")
        page.new_chat()
        second = page.current_id
        page.set_prompt("Второй текст")
        prompt = QPlainTextEdit()
        binding = bind_workshop(self.host, prompt)
        prompt.setPlainText("Проверь код")
        page.shutdown()
        binding.flush()

        self.assertNotIn(b"private-file-body", b"".join(self.envelopes.values()))
        self.assertNotIn(text.encode(), b"".join(f.read_bytes() for f in self.drafts.directory.iterdir()))
        self.assertEqual(self.store.get_messages(first), [])
        self.host.draft_store = DraftStore(self.root)
        restored = self.page()
        restored.open_chat(first)
        self.assertEqual(restored.input.toPlainText(), text)
        self.assertFalse(restored.drafts)
        restored.open_chat(second)
        self.assertEqual(restored.input.toPlainText(), "Второй текст")
        next_prompt = QPlainTextEdit()
        next_binding = bind_workshop(self.host, next_prompt)
        self.assertEqual(next_prompt.toPlainText(), "Проверь код")
        next_prompt.clear()
        next_binding.flush()
        self.assertEqual(self.drafts.read("workshop"), "")

    def test_startup_prefers_a_valid_draft_unless_a_chat_was_requested(self):
        older = self.store.create_conversation("Старое обсуждение")
        newer = self.store.create_conversation("Последняя беседа")
        self.store.add_message(newer, "user", "Последний вопрос")
        self.drafts.write("chat:" + older, "Продолжи")
        self.drafts.write("chat:deleted", "Из удалённого чата")
        self.drafts.write("workshop", "Задание")
        page = self.page()
        self.assertEqual(page.current_id, older)
        self.assertEqual(page.input.toPlainText(), "Продолжи")
        page.shutdown()
        self.host.initial_chat_id = newer
        self.assertEqual(self.page().current_id, newer)

    def test_startup_skips_excluded_chats_and_global_privacy_mode(self):
        first = self.store.create_conversation()
        self.drafts.write("chat:" + first, "Заготовка")
        self.store.set_options(first, excluded=True)
        self.assertIsNone(self.drafts.latest_chat(self.store))
        self.store.set_options(first, excluded=False)
        self.host.config["smart_routing_preference"] = "privacy"
        page = self.page()
        page.open_chat(first)
        self.assertEqual(page.input.toPlainText(), "")
        page.set_prompt("Сообщение без сохранения")
        page.input.clear()
        page.shutdown()
        self.assertEqual(self.drafts.read("chat:" + first), "Заготовка")
        self.host.config["smart_routing_preference"] = "balanced"
        self.assertEqual(self.page().input.toPlainText(), "Заготовка")

    def test_debounced_draft_updated_before_shutdown_and_removed_after_send(self):
        page = self.page()
        key = "chat:" + page.current_id
        page.message_draft.timer.setInterval(20)
        page.set_prompt("начало")
        page.input.insertPlainText(" и конец")
        self.dpapi.assert_not_called()
        deadline = time.monotonic() + 2
        while page.message_draft.timer.isActive() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.005)
        self.assertEqual(len(self.envelopes), 1)
        self.assertEqual(self.drafts.read(key), "начало и конец")
        page.send()
        self.host.tasks.submit_chat.assert_called_once()
        page.shutdown()
        self.assertEqual(self.drafts.read(key), "")

    def test_private_modes_never_write_even_after_switching_back(self):
        page = self.page()
        first = page.current_id
        page.new_chat(True)
        page.set_prompt("Временная запись")
        page.open_chat(first)
        page._options(excluded=True)
        page.set_prompt("Исключённый чат")
        page._options(excluded=False)
        page.input.insertPlainText(" дополнение")
        page.message_draft.flush()
        page.new_chat()
        self.host.config["smart_routing_preference"] = "privacy"
        page.refresh()
        page.set_prompt("Личное сообщение")
        self.host.config["smart_routing_preference"] = "balanced"
        page.refresh()
        page.input.insertPlainText(" дополнение")
        page.shutdown()
        self.dpapi.assert_not_called()
        self.assertFalse(self.drafts.directory.exists())

    def test_exclusion_and_deletion_purge_saved_text_and_pending_writes(self):
        page = self.page()
        key = "chat:" + page.current_id
        page.set_prompt("До исключения")
        page.message_draft.flush()
        self.assertTrue(self.drafts.read(key))
        page._options(excluded=True)
        self.assertEqual(self.drafts.read(key), "")
        page.input.clear()
        page._options(excluded=False)
        page.set_prompt("После исключения")
        page.message_draft.flush()
        self.assertTrue(self.drafts.read(key))
        page.input.insertPlainText(" ещё")
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            page._delete(True)
        page.shutdown()
        self.assertEqual(self.drafts.read(key), "")
        self.assertFalse(page.message_draft.timer.isActive())

    def test_known_secrets_and_file_context_replace_old_draft_with_nothing(self):
        key = "workshop"
        for text in ("password=sample", "токен: sample", "github_pat_example",
                     "ghp_example", "Bearer sample", "ключ\n\n[Контекст файла: a.txt]\nabc"):
            with self.subTest(text=text):
                self.drafts.write(key, "Старый текст")
                self.assertTrue(self.drafts.read(key))
                self.drafts.write(key, text)
                self.assertEqual(self.drafts.read(key), "")

    def test_no_plaintext_fallback_and_no_sensitive_data_in_errors(self):
        self.dpapi.side_effect = OSError("secret provider error")
        draft = QPlainTextEdit()
        binding = bind_workshop(self.host, draft)
        draft.setPlainText("Рабочий текст")
        binding.flush()
        self.assertFalse(self.drafts.directory.exists())
        self.host.record_error.assert_called_once()
        args = str(self.host.record_error.call_args)
        self.assertNotIn("Рабочий текст", args)
        self.assertNotIn("secret provider error", args)

    def test_corrupt_or_swapped_envelope_never_restored_or_overwritten_on_read(self):
        self.drafts.write("chat:1", "Чужой текст")
        path = self.drafts._path("workshop")
        path.write_bytes(self.drafts._path("chat:1").read_bytes())
        draft = QPlainTextEdit()
        binding = bind_workshop(self.host, draft)
        self.assertFalse(draft.toPlainText())
        binding.flush()
        self.assertTrue(path.exists())
        self.host.notify.assert_called_once()

    def test_backups_do_not_include_drafts(self):
        self.drafts.write("workshop", "Сделай тест")
        with patch("backup_manager.get_temp_directory", return_value=self.root):
            archive = create_backup(self.root)
        with zipfile.ZipFile(archive) as backup:
            names = backup.namelist()
            self.assertTrue(any("assistant.db" in name for name in names))
            self.assertFalse(any("Drafts" in name for name in names))

    def test_chat_errors_go_to_error_center_but_cancellation_does_not(self):
        page = self.page()
        for error in (Stopped(), RuntimeError("offline")):
            page.set_prompt("Вопрос")
            page.send()
            page._finish(page.generation, error=error)
        self.host.record_error.assert_called_once_with("Диалоги", error)

    def test_native_protection_roundtrip_or_fails_closed(self):
        from secure_storage import dpapi_transform
        self.dpapi.side_effect = dpapi_transform
        if os.name == "nt":
            self.drafts.write("test", "Windows DPAPI")
            self.assertEqual(self.drafts.read("test"), "Windows DPAPI")
        else:
            with self.assertRaises(OSError):
                self.drafts.write("test", "Linux")
            self.assertFalse(self.drafts.directory.exists())
