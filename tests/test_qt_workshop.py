"""Regression coverage for Qt self-development using synthetic sources, without network or UAC."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication

import workshop_service as service
from app_configuration import DEFAULT_CONFIG
from change_history import list_changes, rollback_change
from code_edits import EditRequest, make_unified_diff
from development_roles import message_role
from qt_comparison import ComparisonDialog
from qt_runtime import ModelService
from qt_workshop import WorkshopPage


class _Tasks:
    """Deliver deterministically without starting a subprocess inside a frozen Sandbox test."""

    def __init__(self):
        self.process_calls = []

    def submit(self, name, work, on_success=None, on_error=None):
        try:
            result = work()
        except Exception as exc:
            if not on_error:
                raise
            on_error(exc)
        else:
            if on_success:
                on_success(result)
        return Mock()

    def cpu(self, name, work, *args, on_success, on_error):
        self.process_calls.append(work)
        return self.submit(name, lambda: work(*args), on_success, on_error)


class TemporaryProject(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.project = self.root / "source"
        self.updates = self.root / "Updates"
        (self.project / "tests").mkdir(parents=True)
        self.path = self.project / "ui_pages_interface.py"
        self.path.write_bytes(b"VALUE = 1\n")
        self.before = {self.path.name: "VALUE = 1\n"}
        self.after = {self.path.name: "VALUE = 2\n"}
        self.patch_text = make_unified_diff(self.before, self.after)
        env = patch.dict(os.environ, APPDATA=str(self.root), MOYA_PROJECT_DIR=str(self.project))
        env.start()
        self.addCleanup(env.stop)

    def report(self, bundle):
        manifest = bundle / "manifest.json"
        data = json.loads(manifest.read_text(encoding="utf-8"))
        data["test"] = dict(status="passed", report="test_report.json", sandboxed=True)
        manifest.write_text(json.dumps(data), encoding="utf-8")
        report = dict(schema=1, passed=True, sandboxed=True, tests_run=1, tests_exit_code=0,
                      failures=0, errors=0, checked_files=len(data["files"]))
        (bundle / "test_report.json").write_text(json.dumps(report), encoding="utf-8")


class WorkshopServiceTests(TemporaryProject):
    def test_application_requires_matching_sandbox_bundle_and_supports_rollback(self):
        bundle = service.save_bundle(self.updates, self.patch_text, "Check")
        with self.assertRaisesRegex(ValueError, "Sandbox"):
            service.apply_verified(self.updates, self.patch_text)
        self.report(bundle)
        with self.assertRaisesRegex(ValueError, "Sandbox"):
            service.apply_verified(self.updates, self.patch_text.replace("= 2", "= 3"))
        self.assertEqual(self.path.read_bytes(), b"VALUE = 1\n")
        backup = service.apply_verified(self.updates, self.patch_text)
        self.assertEqual(backup.read_bytes(), b"VALUE = 1\n")
        self.assertEqual(self.path.read_bytes(), b"VALUE = 2\n")
        rollback_change(self.project, list_changes(self.project)[0]["id"])
        self.assertEqual(self.path.read_bytes(), b"VALUE = 1\n")

    def test_stale_source_or_modified_bundle_cannot_replace_the_file(self):
        bundle = service.save_bundle(self.updates, self.patch_text, "Check")
        self.report(bundle)
        self.path.write_bytes(b"# changed\nVALUE = 1\n")
        with self.assertRaises(ValueError):
            service.apply_verified(self.updates, self.patch_text)
        self.assertEqual(self.path.read_bytes(), b"# changed\nVALUE = 1\n")
        self.path.write_bytes(b"VALUE = 1\n")
        (bundle / "files" / self.path.name).write_bytes(b"VALUE = 4\n")
        with self.assertRaisesRegex(ValueError, "Sandbox"):
            service.apply_verified(self.updates, self.patch_text)
        self.assertEqual(self.path.read_bytes(), b"VALUE = 1\n")

    def test_generation_handles_qwen_output_and_uses_independent_tester(self):
        test = "tests/test_ui_pages_interface.py"
        expected = "import unittest\nimport ui_pages_interface as ui\nclass Tests(unittest.TestCase):\n" \
                   "    def test_value(self): self.assertEqual(ui.VALUE, 2)\n"
        requests = []

        def ask(messages, attempt):
            self.assertIsInstance(messages, EditRequest)
            self.assertEqual(attempt, 0)
            role = message_role(messages)
            requests.append(role)
            if role == "coder":
                edit = dict(path=self.path.name, old="VALUE = 1", new="VALUE = 2")
            else:
                self.assertNotIn("VALUE = 2", messages[-1]["content"])
                edit = dict(path=test, old="", new=expected)
            return "<think>thinking</think>\n" + json.dumps(dict(edits=[edit]))

        result = service.generate_patch(self.path.name, "Set value to two", self.updates, ask, Mock())
        self.assertEqual(requests, ["coder", "tester"])
        sources, changes = service.validate_patch(result)
        self.assertIsNone(sources[test])
        self.assertEqual(changes[test], expected)
        self.assertEqual(changes[self.path.name], "VALUE = 2\n")
        self.assertEqual(self.path.read_bytes(), b"VALUE = 1\n")
        self.assertFalse((self.project / test).exists())
        with self.assertRaisesRegex(ValueError, "Draft PR"):
            service.apply_verified(self.updates, result)

    def test_analysis_without_prompt_can_review_large_sources(self):
        self.path.write_text("".join(f"def function{i}():\n    return {i}\n" for i in range(600)),
                             encoding="utf-8")
        ask = Mock(return_value='{"suggestions":[]}')
        self.assertEqual(service.analyze(self.path.name, "", self.updates, ask, Mock()), [])
        ask.assert_called_once()
        self.assertIn("Автоматический анализ", ask.call_args.args[0][-1]["content"])


class QtWorkshopTests(TemporaryProject):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        profile = patch("qt_autonomy.DATA_DIR", self.root)
        profile.start()
        self.addCleanup(profile.stop)
        limits = SimpleNamespace(gaming=False, last_snapshot=SimpleNamespace(throttled=False))
        config = dict(DEFAULT_CONFIG, updates_dir=str(self.updates))
        self.host = SimpleNamespace(tasks=_Tasks(), smoke=True, config=config, save_config=config.update,
                                    _database_restore_in_progress=False, ask=Mock(), resource_governor=limits,
                                    workspace=SimpleNamespace(project=1))
        self.page = WorkshopPage(self.host)
        self.addCleanup(self.page.deleteLater)
        self.addCleanup(self.page.shutdown)

    def test_automatic_target_and_review_run_in_process_queue(self):
        page = self.page
        page.prompt.setPlainText(f"Исправь {self.path.name}")
        page._find_target()
        self.assertEqual(page.resolved, self.path.name)
        page.section.setCurrentText("Регрессионные тесты")
        page.inspect()
        self.assertEqual(page.model.rowCount(), 1)
        self.assertEqual(self.host.tasks.process_calls[-1], service.inspect_project)
        self.assertEqual(len(self.host.tasks.process_calls), 2)
        page._use_entry()
        self.assertEqual(page.target.currentData(), self.path.name)
        self.assertEqual(page.tabs.currentWidget(), page.pages["task"])

    def test_qt_ollama_recovers_truncated_edit_without_losing_role_or_schema(self):
        page = self.page
        self.host.config.update(mode="Только локально", developer_coder_model="qwen3:14b",
                                developer_tester_model="qwen2.5-coder:7b")
        service_model = ModelService(approve=Mock(return_value=False))
        self.host.ask = lambda messages, **options: service_model.ask(
            self.host.config, "", False, messages, **options)
        page.prompt.setPlainText(f"Измени значение на два в {self.path.name}")
        test_path = "tests/test_ui_pages_interface.py"

        def reply(path, old, new):
            edit = dict(path=path, old=old, new=new)
            return dict(done=True, message=dict(content=json.dumps(dict(edits=[edit]))))

        test_code = ("import unittest, ui_pages_interface\nclass Example(unittest.TestCase):\n"
                     "    def test_value(self): self.assertEqual(ui_pages_interface.VALUE, 2)\n")
        with patch("chat_interface.request_chat", side_effect=[
            dict(done=True, done_reason="length", message=dict(content='{"edits":[')),
            reply(self.path.name, "VALUE = 1", "VALUE = 2"), reply(test_path, "", test_code)
        ]) as send:
            page.develop("patch")
        payloads = [call.args[2] for call in send.call_args_list]
        self.assertEqual([body["model"] for body in payloads], ["qwen3:14b", "qwen3:14b", "qwen2.5-coder:7b"])
        self.assertIs(payloads[0]["think"], False)
        for payload, expected in zip(payloads, [self.path.name, self.path.name, test_path]):
            schema = payload["format"]["properties"]["edits"]["items"]
            self.assertEqual(schema["properties"]["path"]["enum"], [expected])
            self.assertFalse(any(m["role"] == "assistant" for m in payload["messages"]))
        self.assertIn("+VALUE = 2", page.patch_text)
        self.assertIn(test_path, page.patch_text)
        self.assertEqual(self.path.read_bytes(), b"VALUE = 1\n")
        # A synchronous completion arrives before any timer event.
        self.assertEqual(page.timeline.rows["coder"].text(2), "qwen3:14b")
        self.assertEqual(page.timeline.rows["coder"].text(3), "2")
        self.assertEqual(page.timeline.rows["tester"].text(2), "qwen2.5-coder:7b")
        self.assertEqual(page.timeline.rows["tester"].text(1), "Выполнено")
        self.assertIn("шаг 1/1", page.timeline.log.toPlainText())

    def test_review_requires_a_fresh_source_before_sending_a_verified_finding(self):
        page = self.page
        source = b"def read(x):\n    return x.strip()\n"
        self.path.write_bytes(source)
        item = dict(title="Protect integers", problem="int has no strip", location=f"{self.path.name}.read",
                    current="return x.strip()", failure_scenario="read(7) raises", test_strategy="Try read(7)")
        verdict = dict(index=1, confirmed=True, reason="Calling strip() on an integer raises AttributeError.",
                       evidence=item["current"])
        change = dict(index=1, proposed="return x.strip() if isinstance(x, str) else x", benefit="Supports integers")
        self.host.ask.side_effect = [json.dumps({"suggestions": [item]}), json.dumps({"verdicts": [verdict]}),
                                     json.dumps({"changes": [change]})]
        page.target.setCurrentIndex(1)
        page.develop("analysis")
        self.assertEqual(page.model.rowCount(), 1, page.error.toPlainText())
        page._use_entry()
        self.assertEqual(page.verified["verification_status"], "verified")
        self.path.write_bytes(b"# changed\n" + source)
        page.develop("patch")
        self.assertIn("Повтори анализ", page.error.toPlainText())
        self.assertEqual(self.host.ask.call_count, 3)

    def test_schedule_uses_local_model_without_unsent_task_text(self):
        page = self.page
        page.target.setCurrentIndex(1)
        page.prompt.setPlainText("unsubmitted draft")
        self.host.ask.return_value = '{"suggestions":[]}'
        page.develop("analysis", scheduled=True)
        self.host.ask.assert_called_once()
        self.assertTrue(self.host.ask.call_args.kwargs["local_only"])
        self.assertNotIn("unsubmitted draft", str(self.host.ask.call_args.args))
        self.assertEqual(page.tabs.currentWidget(), page.pages["task"])
        self.assertFalse(self.host.background_development_busy)

    def test_next_cycle_label_works_with_non_cyrillic_windows_locale(self):
        class AsciiDateTime(datetime):
            def __format__(self, spec):
                # Windows strftime may reject non-ASCII literals in its format.
                spec.encode("ascii")
                return super().__format__(spec)

        auto = self.page.autonomy
        auto.options["enabled"] = True
        with patch("qt_autonomy.datetime") as clock:
            clock.fromtimestamp.return_value = AsciiDateTime(2026, 12, 9, 7, 5)
            auto.refresh()
        self.assertEqual(auto.status.text(), "Следующий цикл 09.12 в 07:05")

    def test_manual_cycle_can_override_resources_once_and_schedule_cannot(self):
        auto = self.page.autonomy
        auto.flags["enabled"].setChecked(True)
        self.host.resource_governor.last_snapshot.throttled = True
        with patch("qt_autonomy.confirm", return_value=True) as consent, patch("qt_autonomy.cycle") as cycle:
            auto.start(scheduled=True)
            consent.assert_not_called()
            cycle.assert_not_called()
            auto.start()
            consent.assert_called_once()
            cycle.assert_called_once()
            auto.start(scheduled=True)
            self.assertEqual(cycle.call_count, 1)
            self.assertFalse(self.host.background_development_busy)

    def test_cancel_during_inference_drops_late_answer_and_keeps_progress(self):
        page = self.page
        page.target.setCurrentIndex(1)
        page.prompt.setPlainText("Измени значение на два")

        def delayed(messages, **opts):
            self.assertIs(opts["cancel_event"], page.stop)
            opts["progress"](dict(role="coder", model="qwen3:8b", attempt=1))
            page.cancel.click()
            self.assertTrue(opts["cancel_event"].is_set())
            return '{"edits":[]}'

        self.host.ask.side_effect = delayed
        page.develop("patch")
        self.host.ask.assert_called_once()
        self.assertEqual(page.timeline.rows["coder"].text(1), "Отменено")
        self.assertEqual(page.timeline.rows["tester"].text(1), "Не запускался")
        self.assertFalse(page.patch_text)
        self.assertFalse(self.host.background_development_busy)
        self.assertTrue(page.error.isHidden())
        self.assertTrue(page.cancel.isHidden())

    def test_comparison_uses_original_patch_and_cannot_apply_changes(self):
        page = self.page
        self.assertFalse(page.before_after.isEnabled())
        diff = self.patch_text.replace("+VALUE = 2", "+VALUE = 'a\u00a0b'")
        page._show_patch(diff)
        self.assertTrue(page.before_after.isEnabled())
        page.before_after.click()
        dialog = page.findChild(ComparisonDialog)
        self.assertIsNotNone(dialog)
        self.addCleanup(dialog.close)
        self.assertEqual(dialog.file.lines[1][0], "VALUE = 'a\u00a0b'\n")
        self.assertEqual(self.path.read_bytes(), b"VALUE = 1\n")
        page._show_patch("")
        self.assertFalse(page.before_after.isEnabled())

    def test_background_result_reports_review_and_preserves_task_in_history(self):
        page = self.page
        page.target.setCurrentIndex(1)
        page.prompt.setPlainText("Проверь значение")
        bundle = service.save_bundle(self.updates, self.patch_text, "Check")

        def background(*args, progress, **kwargs):
            progress("Тестировщик · выполняю проверки в Windows Sandbox")
            progress("Критик · сверяю изменения")
            progress("Оценщик · сравниваю результаты")
            progress("Координатор · сопоставляю оценку")
            return dict(bundle_path=str(bundle), passed=False, review_approved=False, tests_passed=True,
                        sandboxed=True, tests_run=3, tests_exit_code=0, failures=0, errors=0,
                        review_summary="Сценарий не покрыт тестами")

        with patch("qt_workshop.confirm", return_value=True), \
             patch("qt_workshop.run_background_development", side_effect=background):
            page.develop("background")
        self.assertEqual(page.patch_text, self.patch_text)
        self.assertEqual(page.timeline.rows["sandbox"].text(1), "Выполнено")
        self.assertEqual(page.timeline.rows["reviewer"].text(1), "Отклонено")
        self.assertIn("Сценарий не покрыт", page.report.toPlainText())
        self.assertIn(page.timeline.summary.text(), page.report.toPlainText())
        self.assertEqual(self.path.read_bytes(), b"VALUE = 1\n")
        page.section.setCurrentText("Опыт разработки")
        page.inspect()
        self.assertEqual(page.model.rowCount(), 1)
        self.assertIn("отклонила", page.detail.toPlainText())
        page._use_entry()
        self.assertEqual(page.prompt.toPlainText(), "Проверь значение")

    def test_cancel_after_bundle_save_does_not_launch_sandbox(self):
        page = self.page
        page._show_patch(self.patch_text)
        with patch("qt_workshop.confirm", return_value=True), \
             patch("workshop_service.save_bundle", side_effect=lambda *args: page._cancel()), \
             patch("qt_workshop.test_change_bundle") as sandbox:
            page._test()
            sandbox.assert_not_called()
        self.assertEqual(page.timeline.rows["sandbox"].text(1), "Не запускался")
        self.assertEqual(page.patch_text, self.patch_text)
        self.assertFalse(self.host.background_development_busy)

    def test_visible_patch_is_saved_for_testing_and_unverified_pr_is_blocked(self):
        page = self.page
        page._show_patch(self.patch_text)
        self.assertTrue(page.patch.isReadOnly())
        self.host.config["github_pr_token_plain"] = "mock"
        with patch("qt_workshop.confirm", return_value=True), \
             patch("qt_workshop.test_change_bundle", return_value={"passed": False}) as sandbox, \
             patch("qt_workshop.create_draft_pull_request_from_bundle") as send:
            page._test()
            sandbox.assert_called_once()
            self.assertEqual(page.timeline.rows["sandbox"].text(1), "Не пройдено")
            self.assertIn(page.timeline.summary.text(), page.report.toPlainText())
            bundle, root = sandbox.call_args.args
            self.assertEqual(root, self.project)
            self.assertEqual((bundle / "changes.patch").read_bytes(), self.patch_text.encode())
            self.assertNotIn("sandbox_executor", sandbox.call_args.kwargs)
            page._publish()
            send.assert_not_called()
            self.assertIn("Sandbox", page.error.toPlainText())
            self.report(bundle)
            send.return_value = dict(url="https://github.com/example/project/pull/42")
            page._publish()
            self.assertEqual(send.call_args.args[-1], bundle)
            self.assertIn("pull/42", page.status.text())

    def test_long_errors_are_selectable_and_roles_persist_without_plaintext_token(self):
        page = self.page
        detail = "Ошибка JSON " * 500
        page._error(detail)
        self.assertEqual(page.error.toPlainText(), detail)
        self.assertTrue(page.error.isReadOnly())
        self.assertFalse(page.error.isHidden())
        page.roles["coder"].setText("qwen2.5-coder:7b")
        page._save_roles()
        self.assertEqual(self.host.config["developer_coder_model"], "qwen2.5-coder:7b")
        page.token.setText("mock")
        with patch("qt_workshop.protect_api_key", return_value=("", "mock")):
            page._save_github()
        self.assertFalse(self.host.config["github_pr_token_plain"])
