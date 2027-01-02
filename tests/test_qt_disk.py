"""Qt controls use artificial previews. No host files, settings or programs are touched."""
from __future__ import annotations

import os
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QScrollArea

import qt_disk
from disk_cleanup import Result
from disk_inventory import Candidate, Inventory


class DiskPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.host = SimpleNamespace(
            smoke=False, closing=threading.Event(), _database_restore_in_progress=False,
            updates=SimpleNamespace(busy=False), tasks=Mock(), pages={}, show_page=Mock(),
            config={"backup_dir": "synthetic_backups", "api_key": "do not pass"},
        )
        with patch.object(qt_disk.service, "WINDOWS", True):
            self.page = qt_disk.DiskPage(self.host)
        self.view = QScrollArea()
        self.view.setWidgetResizable(True)
        self.view.setWidget(self.page)
        self.view.resize(750, 430)
        self.view.show()
        self.app.processEvents()
        self.addCleanup(self.view.deleteLater)
        self.addCleanup(self.view.close)
        self.addCleanup(self.page.shutdown)
        self.a = Candidate("temp", "one.tmp", Path("scratch/one.tmp"), 1024, "preview", 1)
        self.b = Candidate("temp", "two.tmp", Path("scratch/two.tmp"), 222, "preview", 2)
        self.movie = Candidate("file", "clip.mp4", Path("video/clip.mp4"), 2**30, "movie", 3)
        programs = tuple(Candidate("program", action, Path("apps") / action, None, "help", action=action)
                         for action in ("apps", "steam", "ollama"))
        self.data = Inventory("C:", (self.a, self.b, self.movie, *programs), 2**40, 2**36,
                              600, 7, ("only part",))

    def test_idle_and_isolated_startup_do_no_io(self):
        self.assertIsNone(self.page.inventory)
        self.assertFalse(self.page.action.isEnabled())
        self.host.smoke = True
        with patch.object(qt_disk.service, "WINDOWS", True):
            page = qt_disk.DiskPage(self.host)
        self.addCleanup(page.deleteLater)
        self.assertFalse(page.scan.isEnabled())
        self.assertFalse(page.storage.isEnabled())
        page._scan()
        self.host.tasks.submit.assert_not_called()

    def test_background_scan_and_cancellation(self):
        p = self.page
        with patch.object(qt_disk.service, "inspect_disk", return_value=self.data) as scan:
            p.scan.click()
            scan.assert_not_called()
            self.assertTrue(p.running)
            self.assertFalse(p.writing)
            name, work, done, failed = self.host.tasks.submit.call_args.args
            self.assertEqual(name, "Анализ диска")
            p._scan()
            self.host.tasks.submit.assert_called_once()
            done(work())
            config = scan.call_args.args[0]
            self.assertEqual(config["backup_dir"], "synthetic_backups")
            self.assertNotIn("api_key", config)
            self.assertIn("only part", p.last_report)
            self.assertFalse(p.model.checked)
            p.all.click()
            p.scan.click()
            p.cancel.click()
            self.assertTrue(p.stop.is_set())
            failed(InterruptedError())
            self.assertFalse(p.running)
            self.assertFalse(p.model.checked)
            self.assertIn("остановлен", p.status.text())

    def test_selection_filter_and_preview_decline(self):
        p = self.page
        p._done(self.data)
        self.assertFalse(p.action.isEnabled())
        p.all.click()
        self.assertEqual(p.model.chosen(), (self.a, self.b))
        p.filter.setText("two")
        self.assertFalse(p.action.isEnabled())
        self.assertEqual(p.model.rowCount(), 1)
        p.table.setFocus()
        QTest.keyClick(p.table, Qt.Key_Space)
        self.assertEqual(p.model.chosen(), (self.b,))
        with patch.object(qt_disk, "_dialog", return_value=False) as confirm:
            p.action.click()
            _, _, prompt, paths, _ = confirm.call_args.args
            self.assertIn("без корзины", prompt)
            self.assertIn(str(self.b.path), paths)
            self.assertNotIn(self.a.name, paths)
        p.tabs.setCurrentIndex(1)
        p.model.toggle_all()
        self.assertTrue(p.all.isHidden())
        self.assertFalse(p.model.checked)
        self.assertFalse(p.action.isEnabled())
        self.host.tasks.submit.assert_not_called()

    def test_confirmed_transfer_uses_preview_and_target_then_clears_marks(self):
        p = self.page
        p._done(self.data)
        p.tabs.setCurrentIndex(1)
        self.assertTrue(p.model.setData(p.model.index(0, 0), Qt.Checked, Qt.CheckStateRole))
        folder = Path.cwd() / "synthetic"
        result = Result(replace(self.data, items=(self.a,)), 1, self.movie.size, 0, False, "transfer log")
        with patch.object(qt_disk.QFileDialog, "getExistingDirectory", side_effect=["", str(folder)]), \
                patch.object(qt_disk, "_dialog", return_value=True) as confirm, \
                patch.object(qt_disk.service, "apply_selection", return_value=result) as apply:
            p.action.click()
            confirm.assert_not_called()
            p.action.click()
            self.assertIn(str(folder), confirm.call_args.args[3])
            self.assertIn(self.movie.name, confirm.call_args.args[3])
            self.assertTrue(p.writing)
            apply.assert_not_called()
            _, work, done, _ = self.host.tasks.submit.call_args.args
            done(work())
            self.assertIs(apply.call_args.args[0], self.data)
            self.assertEqual(apply.call_args.args[1], (self.movie,))
            self.assertEqual(apply.call_args.kwargs["folder"], folder)
        self.assertFalse(p.writing)
        self.assertIn("transfer log", p.last_report)
        self.assertFalse(p.action.isEnabled())
        self.assertEqual(p.model.rowCount(), 0)

    def test_only_confirmed_deletion_blocks_closing_and_ignores_stale_data(self):
        from qt_app import MainWindow
        p = self.page
        p._done(self.data)
        p.all.click()

        def change_preview(*args):
            p._done(replace(self.data, items=(self.b,)))
            return True

        with patch.object(qt_disk, "_dialog", side_effect=change_preview):
            p.action.click()
        self.host.tasks.submit.assert_not_called()
        p.all.click()
        self.host.pages["disk"] = p
        self.host.disk = p
        self.host.notify = Mock()
        with patch.object(qt_disk, "_dialog", return_value=True):
            p.action.click()
        self.assertTrue(p.writing)
        self.assertFalse(MainWindow.can_close(self.host))
        self.assertTrue(p.stop.is_set())
        self.host.tasks.submit.call_args.args[3](RuntimeError("aborted"))
        self.assertFalse(p.writing)
        self.assertFalse(p.action.isEnabled())
        self.assertIsNone(p.inventory)

    def test_program_actions_are_limited_to_settings_and_cannot_select_files(self):
        p = self.page
        p._done(self.data)
        p.tabs.setCurrentIndex(2)
        self.assertFalse(p.model.setData(p.model.index(0, 0), Qt.Checked, Qt.CheckStateRole))
        with patch.object(qt_disk.QDesktopServices, "openUrl", return_value=True) as opened:
            p.action.click()
            self.assertEqual(opened.call_args.args[0].toString(), "ms-settings:appsfeatures")
            p.table.selectRow(1)
            self.assertTrue(p.action.isHidden())
            p._act()
            p._system("unknown")
            p.table.selectRow(2)
            p.action.click()
            opened.assert_called_once()
            self.host.show_page.assert_called_once_with("settings")
            self.host.show_page.return_value.open_tab.assert_called_once_with("ollama")
        self.host.tasks.submit.assert_not_called()

    def test_small_viewport_has_separate_table_details_and_action(self):
        p = self.page
        p._done(self.data)
        for i in range(3):
            p.tabs.setCurrentIndex(i)
            for _ in range(3):
                self.app.processEvents()
            self.assertLess(p.table.geometry().bottom(), p.info.geometry().top())
            self.assertLess(p.info.geometry().bottom(), p.action.geometry().top())
            self.assertLess(p.action.geometry().bottom(), p.height())

    def test_enter_on_fresh_confirmation_defaults_to_cancel(self):
        QTimer.singleShot(0, lambda: QTest.keyClick(self.app.activeModalWidget(), Qt.Key_Return))
        self.assertFalse(qt_disk._dialog(self.page, "Очистка", "Предупреждение", "test.tmp", "Удалить"))
