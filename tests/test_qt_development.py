"""Offline regression tests for bounded Qt proposals and sandbox evidence."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import qt_development as development
import workshop_service as service
from background_developer import run_background_development
from code_edits import make_unified_diff
from development_roles import message_role


MODULE = "feature.py"
TEST = "tests/test_feature.py"
ORIGINAL = "def first():\n    return 17\n" + "# filler\n" * 800 + "def second():\n    return 33\n"
FIRST = ("import feature\nimport unittest\nclass Checks(unittest.TestCase):\n"
         "    def test_first(self): self.assertEqual(feature.first(), 18)\n")
SECOND = "    def test_second(self): self.assertEqual(feature.second(), 34)\n"


def edit(path, old, new):
    return json.dumps({"edits": [dict(path=path, old=old, new=new)]})


def report(**changes):
    values = dict(sandboxed=True, passed=True, tests_run=3, tests_exit_code=0, failures=0, errors=0,
                  baseline=dict(passed=True, tests_run=2), performance=dict(count=2, percent=-10.1))
    return dict(values, **changes)


class DevelopmentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root / "source"
        self.updates = self.root / "Updates"
        (self.project / "tests").mkdir(parents=True)
        self.file = self.project / MODULE
        self.file.write_text(ORIGINAL, encoding="utf-8")
        env = patch.dict(os.environ, APPDATA=str(self.root), MOYA_PROJECT_DIR=str(self.project))
        env.start()
        self.addCleanup(env.stop)
        self.patch = make_unified_diff({MODULE: "x = 0\n", TEST: None},
                                       {MODULE: "x = 1\n", TEST: "assert x == 1\n"})

    def model(self, final=None):
        return Mock(side_effect=[
            edit(MODULE, "return 17", "value = 18\n    return value"), edit(TEST, "", FIRST),
            edit(MODULE, "return 33", "return 34"), final or edit(TEST, FIRST, FIRST + SECOND),
        ])

    def test_large_proposal_is_staged_and_replayed_once_as_a_single_patch(self):
        ask = self.model()
        progress = []
        proposal = service.generate_patch(MODULE, "Исправь first и second", self.updates, ask, progress.append)
        requests = [call.args[0] for call in ask.call_args_list]
        self.assertEqual(list(map(message_role, requests)), ["coder", "tester", "coder", "tester"])
        self.assertNotIn("# filler", requests[0][1]["content"])
        self.assertNotIn("return 33", requests[0][1]["content"])
        self.assertIn("return 33", requests[2][1]["content"])
        self.assertNotIn("value = 18", requests[1][1]["content"])
        self.assertNotIn("return 34", requests[3][1]["content"])
        self.assertEqual(json.loads(requests[3][1]["content"])["paired_test"], FIRST)
        self.assertTrue(any("Тестировщик · шаг 2/2" in line for line in progress))
        _, changes = service.validate_patch(proposal)
        self.assertIn("value = 18", changes[MODULE])
        self.assertIn("return 34", changes[MODULE])
        self.assertIn(FIRST + SECOND, changes[TEST])
        self.assertIn("ISHRegression_", changes[TEST])
        self.assertEqual(self.file.read_text(), ORIGINAL)
        self.assertFalse((self.project / TEST).exists())
        self.assertEqual(development.events(self.updates)[0]["steps"], 2)
        self.assertEqual(development.experience(self.updates, MODULE), "")
        service.record_outcome(self.updates, proposal, report())
        history = service.inspect_project("Опыт разработки", self.updates, "")
        self.assertEqual(history[0].module, MODULE)
        self.assertIn("шагов 2", history[0].detail)
        self.assertIn("−", service.assess_patch(proposal))
        with self.assertRaisesRegex(ValueError, "Sandbox"):
            service.tested_bundle(self.updates, proposal)

    def test_no_partial_output_when_later_step_weakens_a_check_or_goes_out_of_scope(self):
        erase = self.model(edit(TEST, FIRST, FIRST.split("    def")[0] + SECOND))
        with self.assertRaisesRegex(ValueError, "предыдущего"):
            service.generate_patch(MODULE, "Исправь first и second", self.updates, erase, Mock())
        wrong = Mock(return_value=edit(MODULE, "return 33", "return 888"))
        with self.assertRaisesRegex(ValueError, "пределы"):
            service.generate_patch(MODULE, "Исправь first и second", self.updates, wrong, Mock())
        self.assertEqual(wrong.call_count, 1)
        self.assertEqual(self.file.read_text(), ORIGINAL)
        self.assertFalse((self.project / TEST).exists())
        self.assertEqual([e["status"] for e in development.events(self.updates)], ["validation"] * 2)

    def test_cancel_does_not_count_as_failure_and_source_drift_discards_all_steps(self):
        with self.assertRaises(InterruptedError):
            service.generate_patch(MODULE, "Исправь first", self.updates, Mock(side_effect=InterruptedError), Mock())
        self.assertEqual(development.events(self.updates), [])
        model = self.model()

        def ask(messages, attempt):
            answer = model(messages, attempt)
            if model.call_count == 4:
                self.file.write_text("# user edit\n", encoding="utf-8")
            return answer

        with self.assertRaisesRegex(ValueError, "Исходники изменились"):
            service.generate_patch(MODULE, "Исправь first и second", self.updates, ask, Mock())
        self.assertEqual(self.file.read_text(), "# user edit\n")
        self.assertEqual(len(development.events(self.updates)), 1)

    def test_step_limits_disambiguation_and_large_operations(self):
        a = "1. Исправь first " + "a" * 900
        b = "2. Исправь second " + "b" * 900
        steps = development.plan_steps(ORIGINAL, "Сохрани API\n" + a + "\n" + b, 6000)
        self.assertEqual([s.goal for s in steps], ["Сохрани API\n" + a, "Сохрани API\n" + b])
        self.assertEqual([s.symbol for s in steps], ["first", "second"])
        with self.assertRaises(ValueError):
            development.plan_steps(ORIGINAL, "a" * 1601, 6000)
        with self.assertRaises(ValueError):
            development.plan_steps(ORIGINAL, "\n".join(f"{i}. " + "a" * 250 for i in range(7)), 6000)
        classes = "class A:\n    def run(self): pass\nclass B:\n    def run(self): pass\n"
        with self.assertRaisesRegex(ValueError, "класса"):
            development.plan_steps(classes, "Исправь run", 50)
        self.assertEqual(development.plan_steps(classes, "Исправь B.run", 50)[0].symbol, "B.run")
        large = "def process():\n" + "    x = 1\n" * 1600 + "    return result\n"
        step = development.plan_steps(large, "Исправь process result", 6000)[0]
        self.assertEqual(development.focused_source(large, step, 6000), "    return result\n")

    def test_evidence_does_not_expose_raw_input_or_claim_success_on_unconfirmed_reports(self):
        self.assertIn("Код +1 / −1 · изменено строк тестов 1", service.assess_patch(self.patch))
        for status, data in [
            ("sandbox", report(sandboxed=False)), ("sandbox", report(tests_run=0)),
            ("tests", report(passed=False, errors=1)), ("review", report(review_approved=False)),
            ("fewer", report(tests_run=1)), ("baseline", report(baseline=dict(passed=False, tests_run=2))),
            ("slower", report(performance=dict(count=2, percent=24.2))),
            ("more", report(performance={})), ("passed", report(baseline={})), ("faster", report()),
        ]:
            with self.subTest(status=status):
                text = service.record_outcome(self.updates, self.patch, dict(data, stdout="secret"))
                self.assertEqual(development.events(self.updates)[0]["status"], status)
                self.assertNotIn("secret", text)
        service.record_failure(self.updates, MODULE, ValueError('JSON edits "secret"'))
        history = (self.updates / "Analysis/development_evidence.json").read_text()
        self.assertNotIn("x = 1", history)
        self.assertNotIn("secret", history)
        self.assertNotIn(MODULE, history)
        self.assertEqual(development.experience(self.updates, "other.py"), "")
        model = self.model()
        service.generate_patch(MODULE, "Исправь first и second", self.updates, model, Mock())
        prompt = model.call_args_list[0].args[0][1]["content"]
        self.assertIn("Некорректный JSON", prompt)
        self.assertIn("Ранее в Sandbox", prompt)
        self.assertNotIn("secret", prompt)

    def test_corrupt_extra_or_unknown_fields_never_enter_requests(self):
        service.record_outcome(self.updates, self.patch, report())
        path = self.updates / "Analysis/development_evidence.json"
        row = development.events(self.updates)[0]
        path.write_text(json.dumps([dict(row, source="secret"), dict(row, digest=[]),
                                    dict(row, status="secret"), 42]), encoding="utf-8")
        self.assertEqual(development.events(self.updates), [])
        self.assertEqual(development.experience(self.updates, MODULE), "")

    def test_bounded_history_is_atomic_and_ignores_test_code_when_learning(self):
        proposal = make_unified_diff({MODULE: "x = 0\n", TEST: None},
                                     {MODULE: "x = 1\n", TEST: "def test_x():\n    assert x == 1\n"})
        service.record_outcome(self.updates, proposal, report())
        self.assertIn("Изменение логики", development.experience(self.updates, MODULE))
        with patch.object(development, "LIMIT", 2):
            for error in [ValueError("old не найден"), OSError("network")]:
                service.record_failure(self.updates, MODULE, error)
        self.assertEqual([e["status"] for e in development.events(self.updates)], ["connection", "overlap"])
        with patch.object(development.os, "replace", side_effect=OSError("read only")):
            text = service.record_outcome(self.updates, proposal, report())
        self.assertIn("Не удалось сохранить", text)
        self.assertEqual(len(list((self.updates / "Analysis").iterdir())), 1)
        self.assertEqual(len(development.events(self.updates)), 2)

    def test_background_result_preserves_sandbox_confirmation_and_timing(self):
        self.file.write_text("VALUE = 1\n", encoding="utf-8")
        ask = Mock(side_effect=[
            json.dumps(dict(suggestions=[dict(title="x", current="VALUE = 1", proposed="VALUE = 2")])),
            json.dumps(dict(proceed=True, plan="Set VALUE", contract="feature.VALUE equals 2")),
            edit(MODULE, "VALUE = 1", "VALUE = 2"),
            edit(TEST, "", "import feature\nassert feature.VALUE == 2\n"),
            json.dumps(dict(approved=True, findings=[])),
        ])
        service.record_failure(self.updates, MODULE, ValueError('JSON edits "secret"'))
        with patch("background_developer.test_change_bundle", return_value=report()) as sandbox:
            result = run_background_development(self.project, MODULE, self.updates, ask)
        sandbox.assert_called_once()
        self.assertIs(result["sandboxed"], True)
        learned = json.loads(ask.call_args_list[2].args[0][1]["content"])["experience"]
        self.assertIn("Некорректный JSON", learned)
        self.assertNotIn("secret", learned)
        proposal = service.read_patch(Path(result["bundle_path"]) / "changes.patch")
        benefit = service.record_outcome(self.updates, proposal, result)
        self.assertIn("Тестов 2 → 3", benefit)
        self.assertIn("-10.1%", benefit)
        self.assertEqual(development.events(self.updates)[0]["status"], "faster")
