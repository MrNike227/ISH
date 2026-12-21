"""Recovery and statistics use a disposable profile and never contact providers."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QMessageBox, QPushButton, QSplitter, QTabWidget, QVBoxLayout, QWidget,
)

import qt_app
from qt_diagnostics import InferencePage, report
from qt_health import ProblemLog, StartupGuard, Watchdog
from qt_inference import InferenceMetrics, LoadedModel
from qt_session import LayoutState, Problems, recovery_dialog
from qt_tasks import TaskService


class HealthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["ish-health-test"])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_only_two_abnormal_exits_request_recovery(self):
        first = StartupGuard(self.root)
        self.assertFalse(first.begin())
        second = StartupGuard(self.root)
        self.assertFalse(second.begin())
        second.finish()
        self.assertEqual(json.loads(first.path.read_text())["pending"], 1)
        first.finish(clean=False)
        self.assertFalse(second.begin())
        self.assertEqual(second.failures, 1)
        second.finish(clean=False)
        third = StartupGuard(self.root)
        self.assertTrue(third.begin())
        third.finish()
        self.assertFalse(first.path.exists())
        fourth = StartupGuard(self.root)
        self.assertFalse(fourth.begin())
        fourth.finish()

    def test_updater_and_smoke_checks_do_not_interfere_with_crash_history(self):
        with patch.object(qt_app, "DATA_DIR", self.root), patch.object(qt_app, "_desktop", return_value=[]) as desktop:
            guard = StartupGuard(self.root / "Diagnostics")
            guard.begin()
            guard.finish(clean=False)
            guard.begin()
            guard.finish(clean=False)
            before = guard.path.read_bytes()
            with patch.object(sys, "argv", ["ISH.exe", "--confirm-update"]):
                qt_app.run_qt()
                self.assertEqual(desktop.call_args.args[2:], (False, True))
            qt_app.run_qt(smoke=True)
            self.assertIsNone(desktop.call_args.args[1].path)
            self.assertFalse(desktop.call_args.args[2])
            self.assertEqual(before, guard.path.read_bytes())
            with patch.object(sys, "argv", ["ISH.exe"]), patch.dict(os.environ, MOYA_UPDATE_RECEIPT=""):
                qt_app.run_qt()
            self.assertTrue(desktop.call_args.args[2])
            self.assertFalse(guard.path.exists())

    def test_recovery_can_start_without_layout_and_never_opens_store(self):
        def choose():
            dialog = self.app.activeModalWidget()
            for button in dialog.findChildren(QPushButton):
                if button.text() == "Без раскладки":
                    button.click()
                    return
            dialog.reject()

        with patch.object(qt_app, "Store") as store:
            QTimer.singleShot(0, choose)
            self.assertEqual(recovery_dialog(ProblemLog(), automatic=True), 2)
            store.assert_not_called()

    def test_log_omits_payload_and_paths_and_can_be_copied_and_cleared(self):
        log = ProblemLog(self.root)
        error = ValueError("edits PRIVATE_TOKEN /private/example.py")
        log.record("Саморазвитие · PRIVATE_TOKEN", error)
        log.record("Интерфейс", error)
        log.record("Чат", InterruptedError())
        self.assertEqual(len(log.snapshot()), 1)
        self.assertEqual(log.snapshot()[0].area, "Саморазвитие")
        for secret in ("PRIVATE_TOKEN", "/private", "example.py"):
            self.assertNotIn(secret, log.path.read_text(encoding="utf-8"))
        reloaded = ProblemLog(self.root)
        self.assertEqual(log.snapshot(), reloaded.snapshot())
        viewer = Problems(reloaded)
        self.addCleanup(viewer.deleteLater)
        with patch("qt_session.QApplication.clipboard") as clipboard:
            viewer.copy.click()
            clipboard.return_value.setText.assert_called_once_with(log.snapshot()[0].text())
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            viewer.clear.click()
        self.assertFalse(viewer.copy.isEnabled())
        self.assertFalse(viewer.details.toPlainText())
        self.assertEqual(ProblemLog(self.root).snapshot(), ())

    def test_log_limit_invalid_json_and_unwritable_directory(self):
        path = self.root / "problems.json"
        path.write_text("invalid")
        log = ProblemLog(self.root)
        self.assertFalse(log.snapshot())
        with patch("qt_health.atomic_json_save", side_effect=PermissionError()):
            for _ in range(110):
                log.startup()
        self.assertFalse(log.persistent)
        self.assertEqual(len(log.snapshot()), 100)
        log.record("Окно", PermissionError())
        self.assertTrue(log.persistent)
        self.assertEqual(len(ProblemLog(self.root).snapshot()), 100)

    def test_watchdog_reports_once_per_stall_and_resets_after_recovery(self):
        log = ProblemLog()
        monitor = Watchdog(log)
        monitor.check(monitor.last + 2.9)
        self.assertFalse(log.snapshot())
        monitor.check(monitor.last + 3.2)
        monitor.check(monitor.last + 10)
        self.assertEqual(len(log.snapshot()), 1)
        self.assertIn("qt_health.py", log.snapshot()[0].location)
        monitor.beat()
        monitor.check(monitor.last + .1)
        monitor.check(monitor.last + 4)
        self.assertEqual(len(log.snapshot()), 2)
        monitor.thread.start()
        monitor.close()
        self.assertFalse(monitor.thread.is_alive())

    def test_restore_writes_only_window_layout_and_skips_hidden_tabs(self):
        path = self.root / "window.json"
        window = QMainWindow()
        self.addCleanup(window.close)
        window.resize(650, 400)
        window.current = "workshop"
        window.pages = ["workshop"]
        page = window.workshop = QWidget()
        window.setCentralWidget(page)
        layout = QVBoxLayout(page)
        tabs = page.tabs = QTabWidget()
        tabs.addTab(QWidget(), "One")
        tabs.addTab(QWidget(), "PRIVATE_TEXT")
        tabs.setCurrentIndex(1)
        layout.addWidget(tabs)
        split = QSplitter()
        split.addWidget(QWidget())
        split.addWidget(QWidget())
        layout.addWidget(split)
        window.show()
        self.app.processEvents()
        split.setSizes([150, 400])
        widths = split.sizes()
        LayoutState(path).save(window)
        self.assertNotIn("PRIVATE_TEXT", path.read_text())
        restored = LayoutState(path)
        self.assertEqual(restored.first_page(window.pages), "workshop")
        self.assertEqual(restored.first_page(["chat"]), "chat")
        tabs.setCurrentIndex(0)
        split.setSizes([300, 200])
        restored.restore_page("workshop", page)
        self.assertEqual(tabs.currentIndex(), 1)
        self.assertEqual(split.sizes(), widths)
        tabs.setTabVisible(1, False)
        restored.restore_page("workshop", page)
        self.assertEqual(tabs.currentIndex(), 0)
        window.resize(520, 360)
        restored.restore_window(window)
        self.assertEqual(window.width(), 650)
        path.write_text('{"workshop":null, "page":[], "geometry":{}}')
        bad = LayoutState(path)
        bad.restore_page("workshop", page)
        bad.restore_window(window)
        self.assertEqual(bad.first_page(window.pages), "chat")

    def test_chat_runs_while_io_worker_is_occupied(self):
        tasks = TaskService(threads=1)
        self.addCleanup(tasks.shutdown)
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        tasks.submit("Загрузка", lambda: (started.set(), release.wait(5)))
        self.assertTrue(started.wait(2))
        ui_thread = threading.get_ident()
        replies = []
        tasks.submit_chat("Чат", threading.get_ident, lambda worker: replies.append((worker, threading.get_ident())))
        end = time.monotonic() + 2
        while not replies and time.monotonic() < end:
            self.app.processEvents()
            time.sleep(.005)
        self.assertTrue(replies)
        self.assertNotEqual(replies[0][0], ui_thread)
        self.assertEqual(replies[0][1], ui_thread)
        self.assertEqual(tasks.samples[-1].kind, "Чат")

    def test_model_page_only_polls_visible_local_instance_and_report_omits_text(self):
        metrics = InferenceMetrics()
        metrics.record({"model": "qwen3:8b", "options": {"num_ctx": 4096}, "messages": ["PRIVATE_TEXT"]},
                       {"eval_count": 12, "eval_duration": 2000000000, "response": "PRIVATE_TEXT"}, False, .25)
        tasks = Mock(delays=[], samples=[], active=0)
        host = SimpleNamespace(tasks=tasks, config={"ollama_url": "https://example.com"},
                               models=SimpleNamespace(metrics=metrics), smoke=True)
        page = InferencePage(host)
        self.addCleanup(page.close)
        page.show()
        self.app.processEvents()
        self.assertEqual(page.history.item(0, 2).text(), "250 мс")
        self.assertEqual(page.history.item(0, 3).text(), "6.0")
        self.assertNotIn("PRIVATE_TEXT", report(tasks, metrics.snapshot()))
        page.measure()
        tasks.submit.assert_not_called()
        host.config["ollama_url"] = "http://127.0.0.1:11434"
        host.smoke = False
        page.measure()
        tasks.submit.call_args.args[2]([LoadedModel("qwen3:8b", 5 * 2**30, 6 * 2**30)])
        self.assertEqual(page.resident.item(0, 1).text(), "5.00 ГиБ")
        self.assertTrue(page.poll.isActive())
        page.hide()
        self.assertFalse(page.poll.isActive())
        page.measure()
        host.config["ollama_url"] = "http://localhost:1234"
        tasks.submit.call_args.args[2]([])
        self.assertEqual(page.resident.rowCount(), 0)
        self.assertFalse(page.poll.isActive())
