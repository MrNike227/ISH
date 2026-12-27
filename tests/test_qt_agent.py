"""Qt controls for plans, informed approval, isolated model use and package transactions."""
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

import agent_workflow
import workshop_service
from app_configuration import DEFAULT_CONFIG
from code_edits import make_unified_diff
from qt_workshop import WorkshopPage


class Tasks:
    def submit(self, name, worker, done, failed):
        try:
            value = worker()
        except Exception as error:
            failed(error)
        else:
            done(value)
        return Mock()

    def cpu(self, name, worker, *args, **kwargs):
        return Mock()


class AgentControlsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["ish-agent-ui"])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        source = self.root / "source"
        (source / "tests").mkdir(parents=True)
        self.before = {"a.py": "import b\nUSE = b.VALUE\n", "b.py": "VALUE = 1\n"}
        self.patch_text = make_unified_diff(self.before, {"a.py": "import b\nUSE = b.VALUE + 1\n",
                                                         "b.py": "VALUE = 3\n"})
        for path, code in self.before.items():
            (source / path).write_bytes(code.encode())
        self.updates = self.root / "Updates"
        profile = patch("qt_autonomy.DATA_DIR", self.root)
        env = patch.dict(os.environ, MOYA_PROJECT_DIR=str(source))
        profile.start()
        self.addCleanup(profile.stop)
        env.start()
        self.addCleanup(env.stop)
        config = dict(DEFAULT_CONFIG, updates_dir=str(self.updates))
        self.host = SimpleNamespace(tasks=Tasks(), smoke=True, config=config, save_config=config.update,
                                    _database_restore_in_progress=False, ask=Mock(), workspace=SimpleNamespace(project=1))
        self.page = WorkshopPage(self.host)
        self.addCleanup(self.page.deleteLater)
        self.addCleanup(self.page.shutdown)

    def plan(self):
        self.page.prompt.setPlainText("Проверь a.py и b.py")
        self.page.plan_button.click()
        self.assertIsNotNone(self.page.agent.plan, self.page.error.toPlainText())

    def test_compact_window_reserves_space_for_editor_tabs_and_controls(self):
        page = self.page
        font = page.font()
        font.setPointSize(16)
        page.setFont(font)
        page.resize(750, 415)
        page.show()
        self.addCleanup(page.close)
        for key, widget in (("task", page.prompt), ("agent", page.agent.tabs), ("changes", page.preview)):
            with self.subTest(tab=key):
                page.open_tab(key)
                self.app.processEvents()
                self.assertGreaterEqual(widget.height(), widget.minimumHeight())
                for other in widget.parentWidget().children():
                    if other is widget or not other.isWidgetType() or other.isHidden():
                        continue
                    self.assertFalse(widget.geometry().intersects(other.geometry()),
                                     (key, widget.geometry(), other.geometry()))

    def test_map_is_local_with_direction_and_paired_tests(self):
        self.plan()
        panel = self.page.agent
        self.assertIs(self.page.tabs.currentWidget(), self.page.pages["agent"])
        self.assertTrue(panel.summary.isReadOnly())
        self.assertTrue(panel.run.isEnabled())
        self.assertEqual(panel.plan.modules, ("a.py", "b.py"))
        self.assertEqual(panel.plan.links, ("a.py → b.py",))
        self.assertEqual(panel.tree.topLevelItemCount(), 2)
        first = panel.tree.topLevelItem(0)
        self.assertEqual(first.child(0).text(0), "tests/test_a.py")
        self.assertIn("Импортирует", first.child(1).text(0))
        self.assertEqual(first.child(1).child(0).text(0), "b.py")
        self.assertIn("Используется в", panel.tree.topLevelItem(1).child(1).text(0))
        self.host.ask.assert_not_called()
        self.assertFalse(self.updates.exists())

    def test_chat_command_preserves_workshop_draft_and_rejects_busy_queue(self):
        self.page.prompt.setPlainText("Сохрани этот черновик")
        self.assertTrue(self.page.start_agent("Проверь a.py"))
        self.assertEqual(self.page.prompt.toPlainText(), "Сохрани этот черновик")
        self.assertEqual(self.page.agent.plan.goal, "Проверь a.py")
        self.host.busy = True
        self.assertFalse(self.page.start_agent("Проверь b.py"))
        self.host.busy = False
        self.assertFalse(self.page.start_agent("X" * (agent_workflow.MAX_GOAL + 1)))
        self.host.ask.assert_not_called()

    def test_user_change_prevents_use_of_late_plan_and_manual_module_is_respected(self):
        self.page.target.setCurrentIndex(self.page.target.findData("a.py"))
        self.page.prompt.setPlainText("Исправь использование")
        self.page.plan_button.click()
        self.assertEqual(self.page.agent.plan.modules, ("a.py",))
        self.page.prompt.setPlainText("Новая цель")
        self.assertFalse(self.page.agent.run.isEnabled())
        plan = agent_workflow.plan("Проверь a.py")

        def delayed(*args, **kwargs):
            self.page.prompt.setPlainText("Уже другое задание")
            return plan

        with patch("agent_workflow.plan", side_effect=delayed):
            self.page.plan_button.click()
        self.assertIsNone(self.page.agent.plan)
        self.assertFalse(self.page.agent.run.isEnabled())
        self.host.ask.assert_not_called()

    def test_declined_confirmation_never_starts_ollama_or_sandbox(self):
        self.plan()
        with patch("qt_workshop.confirm", return_value=False) as consent, patch("agent_workflow.run") as run:
            self.page.agent.run.click()
        for filename in ("a.py", "b.py", "tests/test_a.py", "tests/test_b.py"):
            self.assertIn(filename, consent.call_args.args[2])
        run.assert_not_called()
        self.host.ask.assert_not_called()

    def test_confirmed_plan_uses_only_local_model_and_opens_report_without_applying(self):
        self.plan()

        def run(plan, updates, ask, progress, *, cancelled):
            self.assertIs(plan, self.page.agent.plan)
            self.assertFalse(cancelled())
            progress("Архитектор · проверяю")
            ask([], 1)
            progress("Windows Sandbox · сверяю версии")
            progress("Критик · проверяю")
            return dict(passed=True, tests_run=3, patch=self.patch_text,
                        measured_benefit="Тесты сохранены.", skip_summary="Пропущено 0 тестов.")

        with patch("qt_workshop.confirm", return_value=True), patch("agent_workflow.run", side_effect=run), \
                patch("workshop_service.apply_verified") as apply:
            self.page.agent.run.click()
        self.host.ask.assert_called_once()
        opts = self.host.ask.call_args.kwargs
        self.assertTrue(opts["local_only"])
        self.assertTrue(opts["development"])
        self.assertIs(opts["cancel_event"], self.page.stop)
        self.assertEqual(opts["attempt"], 1)
        self.assertEqual(self.page.patch_text, self.patch_text)
        self.assertIs(self.page.tabs.currentWidget(), self.page.pages["changes"])
        self.assertIs(self.page.preview.currentWidget(), self.page.report)
        self.assertIn("Пропущено 0 тестов", self.page.report.toPlainText())
        self.assertIn("Тесты сохранены", self.page.report.toPlainText())
        self.assertFalse(self.host.background_development_busy)
        apply.assert_not_called()

    def test_agent_cancel_interrupts_after_architect_and_preserves_earlier_diff(self):
        self.page._show_patch(self.patch_text)
        self.plan()

        def late_answer(messages, **opts):
            self.page.cancel.click()
            self.assertTrue(opts["cancel_event"].is_set())
            return '{"proceed":true,"plan":"change","contract":"preserve"}'

        self.host.ask.side_effect = late_answer
        with patch("qt_workshop.confirm", return_value=True), patch("agent_workflow.test_change_bundle") as sandbox:
            self.page.agent.run.click()
        self.host.ask.assert_called_once()
        self.assertTrue(self.page.stop.is_set())
        self.assertEqual(self.page.timeline.rows["architect"].text(1), "Отменено")
        self.assertEqual(self.page.patch_text, self.patch_text)
        self.assertFalse(self.host.background_development_busy)
        sandbox.assert_not_called()

    def test_declining_design_does_not_report_a_failed_sandbox(self):
        self.plan()
        self.host.ask.return_value = '{"proceed":false}'
        with patch("qt_workshop.confirm", return_value=True):
            self.page.agent.run.click()
        self.assertIn("Архитектор", self.page.status.text())
        self.assertEqual(self.page.timeline.rows["sandbox"].text(1), "Не запускался")
        self.assertEqual(self.page.timeline.rows["reviewer"].text(1), "Не запускался")
        self.assertFalse(self.page.patch_text)

    def test_multi_file_transaction_requires_explicit_consent_to_entire_diff_and_undo(self):
        self.page._show_patch(self.patch_text)
        with patch("qt_workshop.confirm", side_effect=[False, True]) as consent, \
                patch("workshop_service.apply_verified", return_value=self.root) as apply:
            self.page._apply()
            apply.assert_not_called()
            self.page._apply()
            self.assertIn("a.py\nb.py", consent.call_args.args[2])
            apply.assert_called_once_with(self.updates, self.patch_text)
        self.assertFalse(self.page.patch_text)
        self.page._rows([workshop_service.Entry("a.py и b.py", "Сведения", undo="group")])
        with patch("qt_workshop.confirm", return_value=True) as consent, \
                patch("qt_workshop.rollback_change", return_value=self.root) as undo:
            self.page._use_entry()
            self.assertIn("все файлы", consent.call_args.args[2])
            undo.assert_called_once_with(self.root / "source", "group")
