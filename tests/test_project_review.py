"""End-to-end fixtures for the 4.3.8 workshop. No model or network required."""
import difflib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

from change_history import list_changes, rollback_change
from improvement_delivery import save_change_bundle
from improvement_testing import TimedTestResult, compare_timings, test_change_bundle as run_bundle
from project_review import check_dependencies, review_project
from project_review_ui import history_rows, review_rows
from regression_tests import add_regression_tests, generate_regression_tests
from self_improvement import apply_multi_file_unified_diff, apply_patch_with_backup


class WorkshopTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "project"
        self.root.mkdir()
        (self.root / "tests").mkdir()
        self.updates = self.base / "Updates"
        environment = patch.dict(os.environ, APPDATA=str(self.base / "profile"), MOYA_PROJECT_DIR=str(self.root))
        environment.start()
        self.addCleanup(environment.stop)

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="")
        return path

    def test_graph_cycles_duplicates_suggestions_and_limits_without_execution(self):
        body = "def first(items):\n    result = []\n    for x in items:\n        if x > 0:\n            result.append(x * 2)\n    return result\n"
        self.write("pkg/__init__.py", "")
        self.write("pkg/a.py", "from .b import second\nraise RuntimeError('must never import')\n" + body)
        self.write("pkg/b.py", "import pkg.a\n" + body.replace("first", "second").replace("result = []", '"doc"\n    result = []'))
        self.write("consumer.py", "import pkg.a\n" + body.replace("* 2", "* 3"))
        self.write("tests/test_a.py", "import consumer\n" + body)
        self.write("bad.py", "def (")
        self.write("build/temp.py", body)
        review = review_project(self.root, inventory={})
        self.assertEqual(review["cycles"], [["pkg/a.py", "pkg/b.py"]])
        self.assertEqual(review["modules"]["pkg/a.py"]["consumers"], ["consumer.py", "pkg/b.py"])
        self.assertNotIn("build/temp.py", review["modules"])
        self.assertTrue(any("bad.py" in warning for warning in review["warnings"]))
        self.assertEqual(len(review["duplicates"]), 1)
        self.assertEqual([d["name"] for d in review["duplicates"][0]], ["first", "second"])
        rows = review_rows(review, {"pkg/a.py"})
        self.assertEqual(rows["Архитектура"][0].action, "В задание")
        self.assertIn("pkg/b.py", rows["Архитектура"][0].detail)
        self.assertIn("pkg/a.py", rows["Дубликаты"][0].detail)

    def test_requirements_cover_markers_python_nested_constraints_and_missing(self):
        self.write("requirements.txt", "My_Pkg[fast]>=2.0  # pin\nmissing\nignored; python_version < '2'\n-r nested.txt\n")
        inventory = {
            "my-pkg": {"version": "2.1", "python": ">=99", "requires": [
                'lib>=3; extra == "fast"', 'skipped; extra == "other"']},
            "lib": {"version": "2.9", "requires": ["my-pkg"]},
        }
        warnings = []
        rows = check_dependencies(self.root, warnings, inventory)
        self.assertEqual({row["package"] for row in rows}, {"My_Pkg", "my-pkg", "missing", "lib", "Python"})
        self.assertEqual({row["package"] for row in rows if row["status"] == "конфликт версии"}, {"lib", "Python"})
        self.assertEqual(next(r for r in rows if r["package"] == "missing")["status"], "не установлен")
        self.assertIn("requirements.txt:4", warnings[0])

    def test_exe_checks_the_build_inventory_without_access_to_system_packages(self):
        self.write("requirements.txt", "package>=2\n")
        self.write("build_dependencies.json", json.dumps({"package": {"version": "1.0"}}))
        with patch.object(sys, "frozen", True, create=True), patch.object(sys, "_MEIPASS", str(self.root), create=True), \
                patch("project_review.build_inventory", side_effect=AssertionError):
            rows = check_dependencies(self.root, [])
        self.assertEqual(rows[0]["status"], "конфликт версии")

    def test_generated_cases_detect_removed_keywords_and_changed_boundary_result(self):
        old = ("def lookup(value):\n    if value is None:\n        return 0\n    return value\n"
               "class Sample:\n    @classmethod\n    def make(cls, /, a, *, option=None): return a\n"
               "    async def work(self, /, x=1, *args, **kwargs): return x\n")
        cases = generate_regression_tests("sample.py", old)
        self.assertIn("fn(None)", cases)
        self.assertIn("option=None", cases)
        # No external interpreter is needed in the packaged test runner.
        suite_module = ModuleType("test_sample")
        exec(compile(cases, "test_sample.py", "exec"), vars(suite_module))
        for source, success in ((old, True), (old.replace("return 0", "return 3"), False),
                                (old.replace("option=None", "other=None"), False)):
            sample = ModuleType("sample")
            exec(compile(source, "sample.py", "exec"), vars(sample))
            result = unittest.TestResult()
            with patch.dict(sys.modules, sample=sample):
                unittest.defaultTestLoader.loadTestsFromModule(suite_module).run(result)
            self.assertEqual(result.testsRun, 3)
            self.assertEqual(result.wasSuccessful(), success, result.errors)
        self.assertFalse(generate_regression_tests("sample.py", old, old))

    def test_regression_cases_are_merged_into_the_paired_diff(self):
        old = "def public(x):\n    return x+x\n"
        new = old.replace("x+x", "2*x")
        for prior in (None, "import unittest\n"):
            tests = "import unittest\nclass Test(unittest.TestCase):\n    def test_two(self):\n        from sample import public\n        self.assertEqual(public(2), 4)\n"
            sources = {"sample.py": old, "tests/test_sample.py": prior}
            patch_text = "".join(
                "".join(difflib.unified_diff((src or "").splitlines(True), dst.splitlines(True),
                                             "a/" + path if src else "/dev/null", "b/" + path))
                for (path, src), dst in zip(sources.items(), [new, tests])
            )
            combined = add_regression_tests(sources, patch_text, "sample.py")
            result = apply_multi_file_unified_diff(sources, combined)
            self.assertEqual(result["sample.py"], new)
            self.assertIn("test_two", result["tests/test_sample.py"])
            self.assertIn("signature.bind(x=None)", result["tests/test_sample.py"])
            self.assertEqual(add_regression_tests(sources, combined, "sample.py"), combined)

    def test_timing_only_matches_identical_successful_cases(self):
        class Fixture(unittest.TestCase):
            def test_fast(self):
                self.assertEqual(4, 2 + 2)

            @unittest.skip("unavailable")
            def test_unavailable(self):
                pass

        result = unittest.TextTestRunner(stream=io.StringIO(), resultclass=TimedTestResult).run(
            unittest.defaultTestLoader.loadTestsFromTestCase(Fixture))
        self.assertEqual(len(result.timings), 1)
        self.assertIn("test_fast", result.timings[0]["name"])
        before = {"timings": [dict(name="same", code="a", ns=10000), dict(name="edited", code="b", ns=1)]}
        after = {"timings": [dict(name="same", code="a", ns=8000), dict(name="edited", code="c", ns=99999)]}
        self.assertEqual(compare_timings(before, after)["percent"], -20)
        self.assertEqual(compare_timings(before, {})["count"], 0)

    def test_sandbox_comparison_uses_independent_copies_and_records_report(self):
        live = self.write("sample.py", "x = 1\n")
        bundle = save_change_bundle(self.updates, "sample.py", "x = 1\n", "x = 2\n",
                                    "--- a/sample.py\n+++ b/sample.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n")
        seen = []

        def executor(project, result, _timeout):
            self.assertNotEqual(project, self.root)
            self.assertFalse((result / "prior").exists())
            (result / "prior").touch()
            seen.append((project / "sample.py").read_text())
            return dict(passed=True, tests_run=1, errors=0, failures=0, tests_exit_code=0,
                        timings=[dict(name="case", code="stable", ns=len(seen) * 1000000)])

        report = run_bundle(bundle, self.root, sandbox_executor=executor)
        self.assertTrue(report["passed"], report)
        self.assertEqual(seen, ["x = 1\n", "x = 2\n"])
        self.assertEqual(live.read_text(), "x = 1\n")
        self.assertEqual(report["performance"]["percent"], 100)
        row = history_rows(self.root, self.updates)[0]
        self.assertIn("case", row.detail)
        self.assertFalse(row.action)
        seen.clear()
        report = run_bundle(bundle, self.root, sandbox_executor=executor, compare_performance=False)
        self.assertEqual(len(seen), 1)
        self.assertNotIn("performance", report)

    def apply_edit(self, run_tests=False):
        self.write("sample.py", "x = 1\r\n")
        return apply_patch_with_backup(
            "sample.py", "--- a/sample.py\n+++ b/sample.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n",
            run_tests=run_tests,
        )

    def test_rollback_restores_exact_bytes_and_can_itself_be_undone(self):
        backup = self.apply_edit()
        self.assertEqual(backup.read_bytes(), b"x = 1\r\n")
        entry = list_changes(self.root)[0]
        other = self.base / "other"
        other.mkdir()
        self.assertFalse(list_changes(other))
        rollback_change(self.root, entry["id"])
        target = self.root / "sample.py"
        self.assertEqual(target.read_bytes(), b"x = 1\r\n")
        restore = list_changes(self.root)[0]
        self.assertEqual(restore["undo_of"], entry["id"])
        rollback_change(self.root, restore["id"])
        self.assertEqual(target.read_bytes(), b"x = 2\r\n")
        self.assertEqual(len(history_rows(self.root, self.updates)), 3)

    def test_equal_windows_timestamps_keep_undo_chain_in_reverse_commit_order(self):
        with patch("change_history.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 1, tzinfo=timezone.utc)
            backup = self.apply_edit()
            first = list_changes(self.root)[0]
            # Entries written by earlier builds have no secondary ordering field.
            first.pop("order", None)
            backup.with_suffix(".json").write_text(json.dumps(first), encoding="utf-8")
            second = rollback_change(self.root, first["id"])
            third = rollback_change(self.root, second.stem)
        changes = list_changes(self.root)
        self.assertEqual(len({entry["date"] for entry in changes}), 1)
        self.assertEqual([entry["id"] for entry in changes], [third.stem, second.stem, first["id"]])
        self.assertGreater(changes[0]["order"], changes[1]["order"])
        self.assertEqual(history_rows(self.root, self.updates)[0].target, third.stem)

    def test_changed_target_and_corrupted_or_traversing_backup_are_refused(self):
        backup = self.apply_edit()
        entry = list_changes(self.root)[0]
        target = self.root / "sample.py"
        post = target.read_bytes()
        target.write_bytes(b"x = 3\n")
        with self.assertRaisesRegex(ValueError, "изменился"):
            rollback_change(self.root, entry["id"])
        self.assertEqual(target.read_bytes(), b"x = 3\n")
        target.write_bytes(post)
        backup.write_bytes(b"x = -1\n")
        with self.assertRaisesRegex(ValueError, "Контрольная сумма"):
            rollback_change(self.root, entry["id"])
        with self.assertRaises(ValueError):
            rollback_change(self.root, "../" + entry["id"])
        backup.with_suffix(".json").write_text(json.dumps({**entry, "path": "../sample.py"}), encoding="utf-8")
        with self.assertRaises(ValueError):
            rollback_change(self.root, entry["id"])
        self.assertEqual(target.read_bytes(), post)

    def test_rejected_local_edit_restores_original_and_is_not_reported_as_applied(self):
        with patch("self_improvement.subprocess.run", side_effect=OSError("test failure")):
            with self.assertRaisesRegex(RuntimeError, "восстановлена"):
                self.apply_edit(run_tests=True)
        self.assertEqual((self.root / "sample.py").read_bytes(), b"x = 1\r\n")
        self.assertFalse(list_changes(self.root))
