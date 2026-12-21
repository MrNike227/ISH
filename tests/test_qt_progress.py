"""Role progress is driven by actual worker events, including terminal and retry events."""
from __future__ import annotations

import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from qt_progress import ProgressPage


class ProgressTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.page = ProgressPage()
        self.addCleanup(self.page.deleteLater)

    def test_timer_and_model_retries_follow_real_events(self):
        page = self.page
        with patch("qt_progress.time.monotonic", return_value=200.) as clock:
            page.start("patch", "Разработка · main.py")
            clock.return_value += 1
            page.consume("Разработчик · шаг 1/2")
            page.consume(dict(role="coder", attempt=1, model="first"))
            clock.return_value += 61
            page.consume(dict(role="coder", attempt=3, model="fallback"))
            self.assertEqual(page.elapsed.text(), "01:02")
            self.assertEqual(page.rows["coder"].text(4), "01:01")
            self.assertEqual(page.rows["coder"].text(1), "В работе")
            self.assertEqual(page.rows["coder"].text(2), "fallback")
            self.assertEqual(page.rows["coder"].text(3), "3")
            page.consume("Тестировщик · шаг 1/2")
            page.finish(error=True)
        self.assertEqual(page.rows["coder"].text(1), "Выполнено")
        self.assertEqual(page.rows["tester"].text(1), "Ошибка")
        page.details.click()
        self.assertTrue(page.log.isReadOnly())
        self.assertIs(page.panels.currentWidget(), page.log)
        self.assertIn("first", page.log.toPlainText())
        self.assertIn("fallback", page.log.toPlainText())
        page.start("analysis", "Анализ")
        self.assertIs(page.panels.currentWidget(), page.tree)
        self.assertNotIn("fallback", page.log.toPlainText())

    def test_queued_steps_use_worker_time_and_keep_task_visible_on_model_events(self):
        page = self.page
        with patch("qt_progress.time.monotonic", return_value=100.) as clock:
            page.start("patch", "Разработка")
            clock.return_value = 140.
            page.consume("Разработчик · шаг 1/2", timestamp=101.)
            page.consume("Тестировщик · шаг 1/2", timestamp=115.)
            page.consume("Разработчик · шаг 2/2", timestamp=121.)
            status = page.consume(dict(role="coder", attempt=2, model="qwen3:8b"), timestamp=122.)
            self.assertIn("шаг 2/2", status)
            page.consume("Тестировщик · шаг 2/2", timestamp=131.)
            page.finish()
        self.assertEqual(page.rows["coder"].text(4), "00:24")
        self.assertEqual(page.rows["tester"].text(4), "00:15")
        self.assertIn("00:22   Разработчик · qwen3:8b", page.log.toPlainText())
        self.assertFalse(page.summary.isHidden())

    def test_skipped_and_cancelled_roles_are_never_marked_as_done(self):
        page = self.page
        page.start("analysis", "Анализ")
        page.consume("Аналитик · проверяю код")
        page.finish(result=[])
        self.assertEqual(page.rows["reviewer"].text(1), "Не запускался")
        page.start("background", "Разработка")
        page.consume("Разработчик · готовлю изменение")
        page.finish(cancelled=True)
        self.assertEqual(page.rows["coder"].text(1), "Отменено")
        self.assertEqual(page.rows["sandbox"].text(1), "Не запускался")
        self.assertIsNone(page.active)

    def test_sandbox_and_reviewer_outcomes_are_separate(self):
        page = self.page
        page.start("background", "Разработка")
        page.consume("Тестировщик · пишу проверки")
        page.consume("Тестировщик · выполняю проверки в Windows Sandbox")
        self.assertEqual(page.active, "sandbox")
        page.consume("Критик · проверяю результаты")
        page.consume("Оценщик · сравниваю результаты")
        page.finish(result=dict(passed=False, tests_passed=True, review_approved=False,
                                measured_benefit="Регрессии по времени не обнаружены."))
        self.assertEqual(page.rows["sandbox"].text(1), "Выполнено")
        self.assertEqual(page.rows["reviewer"].text(1), "Отклонено")
        self.assertIn("Регрессии", page.summary.text())

    def test_no_proposal_does_not_report_a_sandbox_failure(self):
        self.page.start("background", "Разработка")
        self.page.consume("Аналитик · анализ")
        self.page.consume("Координатор · завершаю без изменений")
        self.page.finish(result={"passed": None, "message": "Изменений нет."})
        self.assertEqual(self.page.rows["sandbox"].text(1), "Не запускался")
        self.assertEqual(self.page.summary.text(), "Изменений нет.")
