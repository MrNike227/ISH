"""Regression tests for Qt memory, web research and opt-in voice controls."""
from __future__ import annotations

import os
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMessageBox, QPlainTextEdit

from app_configuration import DEFAULT_CONFIG
from conversation_store import Store
from qt_memory import MemoryPage
from qt_research import ResearchPage
from qt_windows import WindowsPage
from web_research import ResearchLibrary


class PendingTasks:
    """Let each test control the gap between submission, execution and display."""

    def __init__(self):
        self.items = []

    def submit(self, name, work, on_success, on_error):
        self.items.append((work, on_success, on_error))

    def run(self):
        work, done, failed = self.items.pop(0)
        try:
            value = work()
        except Exception as error:
            failed(error)
        else:
            done(value)


class QtFeatureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "library.json"
        config = deepcopy(DEFAULT_CONFIG)
        governor = Mock()
        governor.last_snapshot.throttled = False
        self.host = SimpleNamespace(
            config=config, save_config=config.update, notify=Mock(), show_page=Mock(),
            smoke=False, busy=False, voice_busy=False, voice_download_busy=False,
            research_busy=False, _database_restore_in_progress=False,
            research_library=ResearchLibrary(self.path), resource_governor=governor,
            tasks=PendingTasks(), backups=Mock(),
        )

    def page(self, cls):
        page = cls(self.host)
        self.addCleanup(page.close)
        self.addCleanup(page.shutdown)
        return page

    def voice(self):
        self.host.store = store = Store(Path(":memory:"))
        self.addCleanup(store.close)
        self.host.chat = SimpleNamespace(current_id=store.ensure_conversation(),
                                         input=QPlainTextEdit("Черновик"), set_prompt=Mock())
        return self.page(WindowsPage)

    def test_memory_preserves_metadata_on_filtered_edit_and_delete(self):
        page = self.page(MemoryPage)
        page._change("Предпочитаю короткие ответы")
        page._change("Предпочитаю подробные ответы")
        page._change("Разрабатываю на Python")
        self.assertEqual(self.host.config["memory_metadata"][0]["status"], "superseded")
        page.query.setText("нет совпадений")
        self.assertFalse(page.remove_button.isEnabled())
        page.query.setText("подробные")
        self.assertEqual(page.detail.toPlainText(), "Предпочитаю подробные ответы")
        old_id = page.metadata[1]["id"]
        page._change("Отвечай подробно", page._selected_text())
        self.assertEqual(page.metadata[1]["id"], old_id)
        self.assertEqual(page._selected_text(), "Отвечай подробно")
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            page.remove()
        self.assertEqual(self.host.config["memory"], ["Предпочитаю короткие ответы", "Разрабатываю на Python"])
        self.assertEqual(len(self.host.config["memory_metadata"]), 2)

    def test_sensitive_memory_stale_edit_and_duplicate_are_safe(self):
        page = self.page(MemoryPage)
        page._change("пароль: example")
        self.assertEqual(page.model.rowCount(), 0)
        page._change("Код на Python")
        page._change("Код   на  PYTHON")
        self.assertEqual(page.model.rowCount(), 1)
        self.host.config.update(memory=["Интересуюсь природой"], memory_metadata=[])
        page._change("Изменить", "Код на Python")
        self.assertEqual(page.texts, ["Интересуюсь природой"])
        page.embedding.setText("untrusted:cloud")
        page.save_settings()
        self.assertEqual(self.host.config["memory_embedding_model"], "nomic-embed-text")

    def test_memory_save_failure_keeps_records(self):
        page = self.page(MemoryPage)
        page._change("Путешествую")
        self.host.save_config = Mock(side_effect=OSError("Нет места"))
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            page.clear()
        self.assertEqual(page.texts, ["Путешествую"])
        self.assertIn("Нет места", self.host.notify.call_args.args[0])

    def test_research_schedule_requires_opt_in_and_respects_pressure(self):
        page = self.page(ResearchPage)
        self.assertFalse(page.timer.isActive())
        page.automatic.setChecked(True)
        page.topics.setPlainText("Python\nQt")
        page.interval.setValue(2)
        self.assertTrue(page.save_settings())
        self.assertTrue(page.timer.isActive())
        page.timer.stop()
        self.host.resource_governor.last_snapshot.throttled = True
        page._scheduled()
        self.assertEqual(page.timer.interval(), 60_000)
        self.assertFalse(self.host.tasks.items)
        page.timer.stop()
        self.host.resource_governor.last_snapshot.throttled = False
        with patch("qt_research.search_and_fetch", return_value=[]) as search:
            page._scheduled()
            self.assertTrue(self.host.research_busy)
            search.assert_not_called()
            self.host.tasks.run()
            self.assertEqual([call.args[0] for call in search.call_args_list], ["Python", "Qt"])
        self.assertFalse(self.host.research_busy)
        self.assertEqual(page.timer.interval(), 2 * 3_600_000)
        self.host.config["offline_mode"] = True
        page.refresh()
        self.assertFalse(page.timer.isActive())

    def test_offline_private_sensitive_and_cancelled_queries_do_not_leave_app(self):
        page = self.page(ResearchPage)
        self.assertFalse(page.start_search("пароль: example"))
        self.host.config["smart_routing_preference"] = "privacy"
        self.assertFalse(page.start_search("тема", automatic=True))
        self.host.config["smart_routing_preference"] = "balanced"
        self.assertTrue(page.start_search("тема"))
        self.host.config["offline_mode"] = True
        page.refresh()
        with patch("qt_research.search_and_fetch") as search:
            self.host.tasks.run()
            search.assert_not_called()
        self.assertFalse(self.host.research_busy)
        self.assertFalse(page.start_search("тема"))
        self.assertFalse(self.path.exists())

    def test_local_and_remote_writes_serialize_and_filter_across_empty_selection(self):
        page = self.page(ResearchPage)
        page.store_documents([{"url": "https://example.org/a", "title": "Новости"}])
        completed = Mock()
        page.store_documents([{"url": "https://example.org/b", "title": "Наука"}], remote=True,
                             completed=completed)
        self.assertEqual(len(self.host.tasks.items), 1)
        self.assertTrue(page.writing)
        self.host.tasks.run()
        self.assertTrue(page.writing)
        self.host.tasks.run()
        self.assertFalse(page.writing)
        completed.assert_called_once()
        self.host.backups.mark_dirty.assert_called_once()
        self.assertEqual(len(ResearchLibrary(self.path).items), 2)
        page.filter.setText("Программирование")
        self.assertFalse(page.remove.isEnabled())
        page.filter.setText("новости")
        self.assertIn("https://example.org/a", page.preview.toPlainText())
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            page.delete_source()
        self.host.tasks.run()
        self.assertEqual([d["title"] for d in ResearchLibrary(self.path).items], ["Наука"])

    def test_failed_write_preserves_the_last_good_library_and_releases_queue(self):
        page = self.page(ResearchPage)
        failed, done = Mock(), Mock()
        page.store_documents([{"url": "https://example.org/a"}], done, remote=True, on_error=failed)
        page.store_documents([{"url": "https://example.org/b"}])
        with patch.object(ResearchLibrary, "_save", side_effect=OSError("Нет места")):
            self.host.tasks.run()
        done.assert_not_called()
        failed.assert_called_once()
        self.assertEqual(page.model.rowCount(), 0)
        self.host.tasks.run()
        self.assertEqual(page._selected()["url"], "https://example.org/b")

    def test_library_never_opens_a_loopback_url(self):
        self.host.research_library.add_documents([{"url": "http://127.0.0.1/"}])
        page = self.page(ResearchPage)
        with patch("qt_research.QDesktopServices.openUrl") as open_url:
            page.open_source()
            self.host.tasks.run()
            open_url.assert_not_called()
        self.assertIn("запрещён", page.status.text())

    def test_voice_input_requires_consent_and_an_ordinary_chat(self):
        page = self.voice()
        page.start_voice_input()
        self.host.show_page.assert_called_with("windows")
        self.assertFalse(self.host.tasks.items)
        page.microphone.click()
        self.assertFalse(self.host.tasks.items)
        self.host.chat.current_id = self.host.store.create_temporary()
        page.start_voice_input()
        self.assertFalse(self.host.tasks.items)
        self.host.chat.current_id = self.host.store.ensure_conversation()
        page.start_voice_input()
        self.assertTrue(self.host.voice_busy)
        with patch("qt_windows.listen_once", return_value="открой блокнот"):
            self.host.tasks.run()
        self.host.chat.set_prompt.assert_called_once_with("Черновик открой блокнот")
        self.assertFalse(self.host.voice_busy)
        self.host.resource_governor.set_foreground_busy.assert_called_with(False)

    def test_cancelled_or_stale_recording_cannot_change_chat(self):
        page = self.voice()
        page.microphone.click()
        page.start_voice_input()
        page.stop_voice_input()
        with patch("qt_windows.listen_once") as listen:
            self.host.tasks.run()
            listen.assert_not_called()
        page.microphone.click()
        page.start_voice_input()
        self.host.chat.current_id = self.host.store.create_conversation()
        with patch("qt_windows.listen_once", return_value="Для другого чата"):
            self.host.tasks.run()
        self.host.chat.set_prompt.assert_not_called()
        self.assertFalse(self.host.voice_busy)

    def test_switching_chat_can_cancel_without_revoking_microphone_access(self):
        page = self.voice()
        page.microphone.click()
        page.start_voice_input()
        page.cancel_recording()
        with patch("qt_windows.listen_once") as listen:
            self.host.tasks.run()
            listen.assert_not_called()
        self.assertTrue(self.host.config["microphone_enabled"])
        self.assertTrue(page.start.isEnabled())
        self.host.chat.set_prompt.assert_not_called()

    def test_voice_library_requires_download_consent_and_can_use_system_voice(self):
        page = self.voice()
        page.voices.setCurrentIndex(1)
        self.host.config["offline_mode"] = True
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No) as ask:
            page.download.click()
            ask.assert_not_called()
            self.host.config["offline_mode"] = False
            page.download.click()
            ask.assert_called_once()
        self.assertFalse(self.host.tasks.items)
        page.voices.setCurrentIndex(0)
        page.apply.click()
        self.assertEqual(self.host.config["voice_engine"], "system")
        self.host.store.add_message(self.host.chat.current_id, "assistant", "Ответ", "ИШ")
        with patch("qt_windows.speak_text") as speak:
            page.read_last.click()
            self.host.tasks.run()
        self.assertEqual(speak.call_args.args, ("Ответ",))
        self.assertEqual(speak.call_args.kwargs["engine"], "system")

    def test_text_to_speech_is_queued_and_restores_controls_on_failure(self):
        page = self.voice()
        with patch("qt_windows.speak_text", side_effect=RuntimeError("Недоступно")) as speak:
            page.speak("Фраза")
            speak.assert_not_called()
            self.assertTrue(page.avatar.talking)
            self.host.tasks.run()
            speak.assert_called_once()
        self.assertFalse(page.avatar.talking)
        self.assertTrue(page.preview.isEnabled())
        self.assertIn("Недоступно", page.status.text())
