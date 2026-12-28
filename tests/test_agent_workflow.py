"""Plan, generate and verify with a disposable project and an inert VM test double."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import agent_workflow as agent
import improvement_testing
import workshop_service
from code_edits import EditRequest
from development_roles import message_role
from qt_development import experience


SOURCES = {
    "feature.py": "from helper import increment\n\ndef compute():\n    return increment(1)\n",
    "helper.py": "def increment(value):\n    return value + 1\n",
    "unused.py": "flag = False\n",
}
DEFAULT_PLAN = json.dumps(dict(proceed=True, plan="Correct output", contract="Keep existing API"))
ACCEPT = json.dumps(dict(approved=True, findings=[], summary="Соответствует"))
OLD_ID = "test_existing.Baseline.test_contract"
FEATURE_ID = "test_feature.Cases.test_compute"
HELPER_ID = "test_helper.Cases.test_increment"


def edit(path, old, new):
    return json.dumps(dict(edits=[dict(path=path, old=old, new=new)]))


def checks(module, name, args, expected):
    return (f"import {module}\nimport unittest\nclass Cases(unittest.TestCase):\n"
            f"    def test_{name}(self): self.assertEqual({module}.{name}({args}), {expected})\n")


def candidate(multi=False):
    responses = [
        DEFAULT_PLAN,
        edit("feature.py", "increment(1)", "increment(2)"),
        edit("tests/test_feature.py", "", checks("feature", "compute", "", 4 if multi else 3)),
    ]
    if multi:
        responses.extend([
            edit("helper.py", "value + 1", "value + 2"),
            edit("tests/test_helper.py", "", checks("helper", "increment", "1", 3)),
        ])
    return responses


def guest(*added, success=True, failure=FEATURE_ID, duration=100, **kw):
    ids = [OLD_ID, *added]
    result = dict(
        passed=success, sandboxed=True, failures=int(not success), errors=0, tests_exit_code=int(not success),
        tests_run=len(ids) + int(not success), successful_ids=ids, ids_complete=True,
        failed_tests=[] if success else [dict(name=failure, reason="AssertionError")],
        timings=[dict(name=OLD_ID, code="stable", ns=duration)], stdout="PRIVATE-GUEST-OUTPUT",
        startup=dict(imports=100., qt=50., config=300., window=duration, show=64.),
    )
    return dict(result, **kw)


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source, self.updates = self.root / "source", self.root / "Updates"
        (self.source / "tests").mkdir(parents=True)
        for name, text in SOURCES.items():
            (self.source / name).write_text(text, encoding="utf-8")
        env = patch.dict(os.environ, MOYA_PROJECT_DIR=str(self.source), APPDATA=str(self.root))
        env.start()
        self.addCleanup(env.stop)

    def simulate(self, plan, answers, reports, *, stop=None):
        self.model = Mock(side_effect=answers)
        self.executor = Mock(side_effect=reports)
        self.progress = []

        def trial(bundle, root, **kwargs):
            self.trial_options = kwargs
            return improvement_testing.test_change_bundle(
                bundle, root, sandbox_executor=self.executor, **kwargs)

        with patch.object(agent, "test_change_bundle", side_effect=trial):
            return agent.run(plan, self.updates, self.model, self.progress.append, cancelled=stop)

    def test_static_plan_finds_related_owners_without_importing_files(self):
        sentinel = self.root / "unsafe"
        with (self.source / "feature.py").open("a") as out:
            out.write(f"\nopen({str(sentinel)!r}, 'w').close()\n")
        task = agent.plan("Исправь compute и increment вместе")
        self.assertEqual(task.modules, ("feature.py", "helper.py"))
        self.assertEqual(task.tests, ("tests/test_feature.py", "tests/test_helper.py"))
        self.assertIn("feature.py → helper.py", task.links)
        self.assertIn("Windows Sandbox", task.summary)
        self.assertFalse(sentinel.exists())
        self.assertFalse(self.updates.exists())

    def test_invalid_or_unrelated_targets_are_rejected(self):
        for text in ("", "x" * 1201, "Нет такого модуля missing.py", "helper.py ../feature.py",
                     "feature.py unused.py", "tests/test_core.py", "updater_helper.py"):
            with self.subTest(text=text[:50]), self.assertRaises(ValueError):
                agent.plan(text)
        with self.assertRaises(InterruptedError):
            agent.plan("feature.py", cancelled=lambda: True)

    def test_all_modules_and_independent_tests_arrive_in_one_replayable_bundle(self):
        task = agent.plan("Согласуй feature.py и helper.py")
        result = self.simulate(task, [*candidate(True), ACCEPT], [guest(), guest(FEATURE_ID, HELPER_ID)])
        self.assertTrue(result["passed"], result["message"])
        self.assertTrue(self.trial_options["compare_performance"])
        self.assertFalse(self.trial_options["measure_startup"])
        self.assertEqual(self.executor.call_count, 2)
        calls = [call.args[0] for call in self.model.call_args_list]
        self.assertEqual(list(map(message_role, calls)), ["architect", "coder", "tester", "coder", "tester", "reviewer"])
        self.assertTrue(all(isinstance(req, EditRequest) for req in calls[1:5]))
        self.assertNotIn("PRIVATE-GUEST-OUTPUT", json.dumps(calls))
        bundle = workshop_service.tested_bundle(self.updates, result["patch"])
        self.assertEqual(set(bundle["files"]), set((*task.modules, *task.tests)))
        for name in task.modules:
            self.assertEqual((self.source / name).read_text(), SOURCES[name])
            self.assertIn("прошли проверки", experience(self.updates, name))
        self.assertFalse(list((self.source / "tests").iterdir()))

    def test_one_repair_changes_only_code_and_uses_actual_failed_id(self):
        answer = edit("feature.py", "increment(2)", "increment(3)")
        result = self.simulate(agent.plan("Исправь feature.py"), [*candidate(), answer, ACCEPT],
                               [guest(), guest(success=False), guest(), guest(FEATURE_ID)])
        self.assertEqual(self.executor.call_count, 4)
        self.assertTrue(result["passed"])
        self.assertEqual(result["attempts"], 2)
        self.assertIn("+    return increment(3)", result["patch"])
        request = self.model.call_args_list[3].args[0]
        self.assertIsInstance(request, EditRequest)
        self.assertEqual(request.schema["properties"]["edits"]["items"]["properties"]["path"]["enum"], ["feature.py"])
        self.assertIn(FEATURE_ID, request[1]["content"])
        self.assertNotIn("PRIVATE-GUEST-OUTPUT", request[1]["content"])
        manifests = [json.loads(p.read_text(encoding="utf-8")) for p in self.updates.glob("Proposals/*/manifest.json")]
        self.assertCountEqual([m["agent"]["status"] for m in manifests], ["rejected", "approved"])

    def test_second_failure_stops_and_never_weakens_test(self):
        task = agent.plan("feature.py")
        wrong = edit("tests/test_feature.py", "4", "3")
        with self.assertRaises(ValueError):
            self.simulate(task, [*candidate(), wrong], [guest(), guest(success=False)])
        self.assertEqual(self.executor.call_count, 2)
        second = edit("feature.py", "increment(2)", "increment(3)")
        result = self.simulate(task, [*candidate(), second], [guest(), guest(success=False)] * 2)
        self.assertEqual(self.executor.call_count, 4)
        self.assertEqual(result["attempts"], 2)
        self.assertFalse(result["passed"])

    def test_rejects_lost_tests_missing_baseline_unverified_guest_and_regressions(self):
        task = agent.plan("feature.py")
        for before, after in [
            (guest(), guest(FEATURE_ID, ids_complete=False)),
            (guest(), guest(FEATURE_ID, successful_ids=[FEATURE_ID])),
            (guest(), guest("test_feature.ISHRegression_1.test_placeholder")),
            (guest(success=False), guest(FEATURE_ID)),
            (guest(), guest(FEATURE_ID, sandboxed=False)),
            (guest(), guest(FEATURE_ID, duration=125)),
        ]:
            with self.subTest(after=after["successful_ids"]):
                result = self.simulate(task, candidate(), [before, after])
                self.assertFalse(result["passed"])
                self.assertEqual(result["attempts"], 1)
                self.assertEqual(self.model.call_count, 3)
                with self.assertRaises(ValueError):
                    workshop_service.tested_bundle(self.updates, result["patch"])

    def test_startup_goal_requires_actual_improvement_in_prior_and_updated_guest(self):
        task = agent.plan("Исправь медленную загрузку программы в feature.py")
        self.assertTrue(task.startup)
        self.assertFalse(agent.plan("Ускорь загрузку модели в feature.py").startup)
        with patch("startup_probe.startup_hint", return_value="Последний запуск 1550 мс"):
            result = self.simulate(task, candidate(), [guest(), guest(FEATURE_ID, duration=110)])
        self.assertTrue(self.trial_options["measure_startup"])
        self.assertFalse(result["passed"])
        self.assertIn("1550", self.model.call_args_list[0].args[0][1]["content"])
        self.assertIn("запуска", result["message"])
        success = self.simulate(task, [*candidate(), ACCEPT], [guest(), guest(FEATURE_ID, duration=70)])
        self.assertTrue(success["passed"])
        self.assertIn("Запуск Qt", success["measured_benefit"])

    def test_critic_and_architect_can_stop_unfounded_changes(self):
        task = agent.plan("feature.py")
        declined = self.simulate(task, ['{"proceed":false}'], [])
        self.assertEqual(declined["status"], "declined")
        self.assertFalse(declined["patch"])
        self.executor.assert_not_called()
        for rejected in ('{"approved":false,"findings":[]}', '{"approved":true,"findings":["ошибка"]}', "bad JSON"):
            result = self.simulate(task, [*candidate(), rejected], [guest(), guest(FEATURE_ID)])
            self.assertFalse(result["passed"])
            self.assertFalse(result["review_approved"])
            with self.assertRaises(ValueError):
                workshop_service.tested_bundle(self.updates, result["patch"])

    def test_scope_and_cancellation_rechecked_before_trial_and_approval(self):
        task = agent.plan("feature.py")
        file = self.source / "feature.py"
        file.write_text("changed = 1\n")
        with self.assertRaisesRegex(ValueError, "изменились"):
            self.simulate(task, [], [])
        self.model.assert_not_called()
        file.write_text(SOURCES["feature.py"])
        stop = False

        def late_review(*_):
            nonlocal stop
            stop = True
            return ACCEPT

        def ask(messages, attempt):
            if message_role(messages) == "reviewer":
                return late_review()
            return answers.pop(0)

        answers = candidate()
        with self.assertRaises(InterruptedError):
            self.simulate(task, ask, [guest(), guest(FEATURE_ID)], stop=lambda: stop)
        manifest = next(self.updates.glob("Proposals/*/manifest.json"))
        self.assertEqual(json.loads(manifest.read_text(encoding="utf-8"))["agent"]["status"], "pending")
        with self.assertRaises(ValueError):
            workshop_service.tested_bundle(self.updates, manifest.with_name("changes.patch").read_text())
