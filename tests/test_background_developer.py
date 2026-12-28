import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from background_developer import (
    generate_test_patch, run_background_development, _load_recent_development_lessons, _has_explicit_reviewer_approval,
)
from development_roles import evaluate


def replacement(path, old, new):
    return json.dumps({"edits": [{"path": path, "old": old, "new": new}]})


def test_executor(project_dir: Path, result_dir: Path, timeout_seconds: int) -> dict:
    process = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py", "-v"],
        cwd=project_dir, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout_seconds,
    )
    output = process.stdout + "\n" + process.stderr
    match = re.search(r"Ran\s+(\d+)\s+tests?", output)
    tests_run = int(match.group(1)) if match else 0
    return {
        "passed": process.returncode == 0 and tests_run > 0,
        "tests_exit_code": process.returncode,
        "tests_run": tests_run,
        "failures": 0 if process.returncode == 0 else 1,
        "errors": 0,
        "stdout": output[-12000:],
        "stderr": "",
        "sandboxed": False,
    }


class BackgroundDeveloperTests(unittest.TestCase):
    def test_reviewer_approval_requires_json_boolean_true(self):
        self.assertTrue(_has_explicit_reviewer_approval({"approved": True, "findings": []}))
        self.assertFalse(_has_explicit_reviewer_approval({"approved": "true", "findings": []}))
        self.assertFalse(_has_explicit_reviewer_approval({"approved": "false", "findings": []}))
        self.assertFalse(_has_explicit_reviewer_approval({"approved": 1, "findings": []}))
        self.assertFalse(_has_explicit_reviewer_approval({"approved": True, "findings": ["Проблема"]}))
        self.assertFalse(_has_explicit_reviewer_approval({"approved": True, "findings": "нет"}))
        self.assertFalse(_has_explicit_reviewer_approval([]))

    def make_project(self, root: Path) -> None:
        (root / "tests").mkdir(parents=True)
        (root / "feature.py").write_text("VALUE = 1\n", encoding="utf-8")
        (root / "consumer.py").write_text("from feature import VALUE\nRESULT = VALUE\n", encoding="utf-8")
        (root / "tests" / "test_feature.py").write_text(
            "import unittest\nimport feature\n\n"
            "class FeatureTests(unittest.TestCase):\n"
            "    def test_old_value(self): self.assertEqual(feature.VALUE, 1)\n",
            encoding="utf-8",
        )

    def test_architect_can_stop_work_before_generation_or_testing(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.make_project(root)
            suggestion = json.dumps(dict(suggestions=[dict(title="x", current="VALUE = 1", proposed="VALUE = 2")]))
            with patch("background_developer.test_change_bundle") as test:
                model = Mock(side_effect=[suggestion, '{"proceed":false}'])
                result = run_background_development(root, "feature.py", root / "Updates", model)
                self.assertEqual(result["status"], "no_suggestions")
                self.assertIn("Архитектор", result["message"])
                self.assertEqual(model.call_count, 2)
                for invalid in ('{"proceed":"true"}', '{}', '[]', '{"proceed":true,"contract":"x"}'):
                    model = Mock(side_effect=[suggestion, invalid])
                    with self.assertRaisesRegex(ValueError, "Архитектор"):
                        run_background_development(root, "feature.py", root / "Updates", model)
                    self.assertEqual(model.call_count, 2)
                test.assert_not_called()

    def test_cancellation_between_roles_stops_without_recording_a_result(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.make_project(root)
            model = Mock(return_value='{"suggestions":[]}')
            with self.assertRaises(InterruptedError):
                run_background_development(root, "feature.py", root / "Updates", model,
                                           cancelled=lambda: model.called)
            self.assertEqual(model.call_count, 1)
            self.assertFalse((root / "Updates/Analysis/background_development_history.json").exists())

    def test_tester_cannot_change_program_even_on_retry(self):
        model = Mock(return_value=replacement("feature.py", "VALUE = 1", "VALUE = 2"))
        with self.assertRaises(ValueError):
            generate_test_patch({"tests/test_feature.py": None}, "feature.py", "contract", "original", "", model)
        self.assertEqual(model.call_count, 3)
        for call in model.call_args_list:
            self.assertTrue(call.args[0][0]["content"].startswith("РОЛЬ: ТЕСТИРОВЩИК."))

    def test_large_reference_keeps_signature_when_its_body_does_not_fit(self):
        source = "def serialise():\n    return '" + "x" * 8000 + "'\n"
        model = Mock(return_value=replacement("tests/test_feature.py", "",
                                              "import feature\nassert feature.serialise()\n"))
        patch_text = generate_test_patch({"tests/test_feature.py": None}, "feature.py",
                                         "serialise returns text", source, "", model)
        self.assertIn("--- /dev/null", patch_text)
        payload = json.loads(model.call_args.args[0][1]["content"])
        self.assertEqual(payload["original"], "def serialise():")

    def test_editing_only_an_optional_consumer_or_test_requests_a_correction(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.make_project(root)
            (root / "tests/test_consumer.py").write_text("import feature\nassert feature.VALUE == 1\n")
            model = Mock(side_effect=[
                json.dumps(dict(suggestions=[dict(title="x", current="VALUE = 1", proposed="VALUE = 2")])),
                json.dumps(dict(proceed=True, plan="Set VALUE", contract="feature.VALUE equals 2")),
                replacement("consumer.py", "RESULT = VALUE", "RESULT = 2"),
                replacement("feature.py", "VALUE = 1", "VALUE = 2"),
                replacement("tests/test_consumer.py", "feature.VALUE == 1", "feature.VALUE == 2"),
                replacement("tests/test_feature.py", "feature.VALUE, 1", "feature.VALUE, 2"),
                json.dumps(dict(approved=True, findings=[])),
            ])
            report = dict(sandboxed=True, passed=True, tests_run=1, tests_exit_code=0, failures=0, errors=0)
            with patch("background_developer.test_change_bundle", return_value=report) as sandbox:
                result = run_background_development(root, "feature.py", root / "Updates", model)
            sandbox.assert_called_once()
            self.assertTrue(result["passed"])
            self.assertEqual(result["files"], ["feature.py", "tests/test_feature.py"])
            self.assertEqual([call.args[1] for call in model.call_args_list], [0, 0, 0, 1, 0, 1, 0])
            self.assertIn("consumer.py", json.loads(model.call_args_list[2].args[0][1]["content"])["allowed"])
            self.assertIn("tests/test_consumer.py", json.loads(model.call_args_list[4].args[0][1]["content"])["allowed"])
            self.assertNotIn("RESULT = 2", json.loads(model.call_args_list[-1].args[0][1]["content"])["patch"])

    def test_large_background_requests_stay_focused_and_failed_edits_never_reach_sandbox(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.make_project(root)
            filler = "".join(f"def unrelated_{n}():\n    return {n}\n\n" for n in range(250))
            (root / "feature.py").write_text(filler + "def selected():\n    return 1001\n")
            (root / "consumer.py").write_text("from feature import selected\n" + filler
                                              + "def read():\n    return selected()\n")
            (root / "tests/test_feature.py").write_text("import feature\n" + filler
                                                        + "def test_selected():\n    assert feature.selected() == 1001\n")
            proposal = dict(title="Adjust selected", location="feature.selected", current="return 1001",
                            proposed="return 1002")
            invalid = replacement("tests/test_feature.py", "missing assertion", "invalid-answer-marker")
            model = Mock(side_effect=[
                json.dumps(dict(suggestions=[proposal])),
                json.dumps(dict(proceed=True, plan="Fix selected", contract="selected() returns 1002")),
                replacement("feature.py", "return 1001", "return 1002"),
                invalid, invalid, invalid,
            ])
            with patch("background_developer.test_change_bundle") as sandbox, self.assertRaises(ValueError):
                run_background_development(root, "feature.py", root / "Updates", model)
            sandbox.assert_not_called()
            calls = [call.args[0] for call in model.call_args_list]
            self.assertEqual(len(calls), 6)
            for prompt in calls:
                body = "\n".join(message["content"] for message in prompt)
                self.assertLess(len(body), 16000)
                self.assertNotIn("КАРТА ВСЕГО ПРОЕКТА", body)
                self.assertNotIn("invalid-answer-marker", body)
                self.assertNotIn("В заголовках @@", body)
            code = json.loads(calls[2][1]["content"])
            self.assertLessEqual(len(code["original"]), 6000)
            self.assertIn("    return 1001", code["original"])
            self.assertIn("    return selected()", code["consumers"]["consumer.py"])
            self.assertNotIn("assert feature.selected()", calls[2][1]["content"])
            tests = json.loads(calls[3][1]["content"])
            self.assertLessEqual(len(tests["original"]), 3200)
            self.assertLessEqual(len(tests["paired_test"]), 3600)
            self.assertIn("    assert feature.selected() == 1001", tests["paired_test"])
            self.assertNotIn("return 1002", calls[3][1]["content"])

    def test_evaluator_rejects_lost_tests_and_requires_comparison_for_autonomy(self):
        report = dict(passed=True, tests_run=3, tests_exit_code=0, failures=0, errors=0,
                      baseline=dict(passed=True, tests_run=4))
        self.assertFalse(evaluate(report, autonomous=False)[0])
        report.pop("baseline")
        self.assertTrue(evaluate(report, autonomous=False)[0])
        self.assertFalse(evaluate(report, autonomous=True)[0])
        for bad in [dict(tests_run=0), dict(failures=1), dict(errors=2), dict(tests_exit_code=1)]:
            self.assertFalse(evaluate(dict(report, **bad), autonomous=False)[0])

    def test_manual_generation_separates_developer_and_tester_and_creates_new_test(self):
        from self_improvement_interface import SelfImprovementInterfaceMixin
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "tests").mkdir()
            (root / "feature.py").write_text("VALUE = 1\n")
            app = SelfImprovementInterfaceMixin()
            app._updates_directory = lambda: root / "Updates"
            app.improve_target_var = Mock()
            app.improve_target_var.get.return_value = "feature.py"
            app.improve_prompt_box = Mock()
            app.improve_prompt_box.get.return_value = "VALUE должна стать равной двум"
            app.improve_status_var, app.patch_preview, app.events = Mock(), Mock(), Mock()
            app.busy = False
            app._current_model_call = Mock(side_effect=[
                replacement("feature.py", "VALUE = 1", "VALUE = 2"),
                replacement("tests/test_feature.py", "", "import feature\nassert feature.VALUE == 2\n"),
            ])
            with patch("self_improvement_interface.project_dir", return_value=root), \
                    patch("self_improvement_interface.threading.Thread") as thread, \
                    patch("self_improvement_interface.messagebox.showerror") as error:
                app.generate_improvement_patch()
                error.assert_not_called()
                thread.call_args.kwargs["target"]()
            event, payload = app.events.put.call_args.args[0]
            self.assertEqual(event, "patch_generated", payload)
            self.assertIn("--- /dev/null", payload[0])
            self.assertIn("+VALUE = 2", payload[0])
            code, tests = [call.args[0] for call in app._current_model_call.call_args_list]
            self.assertTrue(code[0]["content"].startswith("РОЛЬ: РАЗРАБОТЧИК."))
            self.assertTrue(tests[0]["content"].startswith("РОЛЬ: ТЕСТИРОВЩИК."))
            self.assertNotIn("VALUE = 2", tests[1]["content"])
            self.assertIsNone(json.loads(tests[1]["content"])["paired_test"])
            for prompt in (code, tests):
                self.assertIn('"edits"', prompt[0]["content"])
                self.assertNotIn("unified diff", prompt[0]["content"])
                self.assertNotIn("--- /dev/null", prompt[1]["content"])

    def test_background_developer_reuses_lessons_from_failed_attempts(self):
        with tempfile.TemporaryDirectory() as temp:
            updates = Path(temp) / "Updates"
            history = updates / "Analysis" / "background_development_history.json"
            history.parent.mkdir(parents=True)
            history.write_text(json.dumps({
                "schema": 1,
                "items": [
                    {"passed": False, "review_approved": False, "title": "Плохой diff",
                     "error": "Тесты не прошли", "review_findings": ["Нарушен контракт API"]},
                    {"passed": True, "review_approved": True, "title": "Успешное изменение"},
                ],
            }, ensure_ascii=False), encoding="utf-8")
            lessons = _load_recent_development_lessons(updates)
            self.assertEqual(len(lessons), 1)
            self.assertIn("Тесты не прошли", lessons[0])
            self.assertIn("Нарушен контракт API", lessons[0])

    @unittest.skipIf(getattr(sys, "frozen", False), "Requires Python CLI")
    def test_background_developer_generates_feature_and_matching_test_together(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "project"
            root.mkdir()
            self.make_project(root)
            responses = [
                json.dumps({
                    "suggestions": [{
                        "title": "Обновить значение функции",
                        "problem": "Используется старое значение",
                        "current": "VALUE = 1",
                        "proposed": "VALUE = 2",
                        "benefit": "Проверка нового поведения",
                    }]
                }, ensure_ascii=False),
                json.dumps(dict(proceed=True, plan="Сменить значение", contract="feature.VALUE должна быть равна 2")),
                replacement("feature.py", "VALUE = 1", "VALUE = 2"),
                replacement("tests/test_feature.py",
                            "    def test_old_value(self): self.assertEqual(feature.VALUE, 1)",
                            "    def test_new_value(self): self.assertEqual(feature.VALUE, 2)"),
                json.dumps({
                    "approved": True,
                    "summary": "Изменение локальное, API сохранён, тест проверяет новое поведение.",
                    "findings": [],
                }, ensure_ascii=False),
            ]
            calls = []
            progress = []

            def model_call(messages, attempt):
                calls.append(messages)
                return responses[len(calls) - 1]

            result = run_background_development(
                root,
                "feature.py",
                Path(temp) / "Updates",
                model_call,
                version="4.2.6",
                sandbox_executor=test_executor, progress=progress.append,
            )

            self.assertTrue(result["passed"], result)
            self.assertTrue(result["review_approved"], result)
            self.assertIn("API сохранён", result["review_summary"])
            self.assertEqual(result["files"], ["feature.py", "tests/test_feature.py"])
            self.assertEqual(result["tests_run"], 1)
            self.assertEqual([call[0]["content"].split(".")[0] for call in calls],
                             ["РОЛЬ: АНАЛИТИК", "РОЛЬ: АРХИТЕКТОР", "РОЛЬ: РАЗРАБОТЧИК",
                              "РОЛЬ: ТЕСТИРОВЩИК", "РОЛЬ: КРИТИК"])
            self.assertEqual(set(result["stages"]), {"Координатор", "Аналитик", "Архитектор",
                                                     "Разработчик", "Тестировщик", "Критик", "Оценщик"})
            self.assertEqual([item.split(" · ")[0] for item in progress], result["stages"])
            history = json.loads(Path(result["history_path"]).read_text(encoding="utf-8"))
            self.assertEqual(history["items"][-1]["stages"], result["stages"])
            self.assertIn("Тестов 1 → 1", result["evaluation"])
            code_input = json.loads(calls[2][-1]["content"])
            self.assertEqual(code_input["original"], "VALUE = 1\n")
            self.assertIn("RESULT = VALUE", code_input["consumers"]["consumer.py"])
            self.assertEqual(code_input["allowed"], ["feature.py", "consumer.py"])
            test_input = json.loads(calls[3][-1]["content"])
            self.assertEqual(test_input["allowed"], ["tests/test_feature.py"])
            self.assertEqual(test_input["original"], "VALUE = 1\n")
            self.assertNotIn("VALUE = 2", calls[3][-1]["content"])
            self.assertEqual(calls[3][-1]["content"].count("test_old_value"), 1)
            self.assertIn("feature.VALUE должна быть равна 2", calls[2][-1]["content"])
            self.assertIn("feature.VALUE должна быть равна 2", test_input["contract"])
            self.assertIn("+VALUE = 2", json.loads(calls[4][-1]["content"])["patch"])
            self.assertIn("consumer.py", calls[0][-1]["content"])
            self.assertIn("consumer.py", calls[1][-1]["content"])
            self.assertIn("consumer.py", result["dependency_report"])
            self.assertEqual((root / "feature.py").read_text(encoding="utf-8"), "VALUE = 1\n")
            self.assertIn(
                "test_old_value",
                (root / "tests" / "test_feature.py").read_text(encoding="utf-8"),
            )
            bundle = Path(result["bundle_path"])
            self.assertTrue((bundle / "files" / "tests" / "test_feature.py").is_file())
            self.assertTrue((bundle / "test_report.json").is_file())

            # An approving critic cannot override the measured automatic build limits.
            sink = Mock()
            report = dict(sandboxed=True, passed=True, tests_run=2, tests_exit_code=0, failures=0, errors=0,
                          baseline=dict(passed=True, tests_run=2), performance=dict(count=1, percent=21))
            with patch("background_developer.test_change_bundle", return_value=report):
                blocked = run_background_development(root, "feature.py", Path(temp) / "Rejected",
                                                     Mock(side_effect=responses), candidate_sink=sink)
            self.assertTrue(blocked["review_approved"])
            self.assertFalse(blocked["passed"])
            sink.assert_not_called()


if __name__ == "__main__":
    unittest.main()
