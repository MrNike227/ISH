"""Desktop stage timings, guest-only measurement, test identities and integrity."""
from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import improvement_testing as sandbox
import startup_probe as probe
from improvement_delivery import save_change_bundle


def sample(window_ms=450):
    return dict(imports=260, qt=100, config=150, window=window_ms, show=40)


def outcome(ids, window_ms=450):
    return dict(passed=True, sandboxed=True, tests_run=len(ids), tests_exit_code=0,
                failures=0, errors=0, ids_complete=True, successful_ids=ids,
                startup=sample(window_ms))


class StartupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_anonymous_measurements_identify_the_slowest_stage(self):
        self.assertEqual(probe.startup_hint(self.root), "")
        with patch("startup_probe.time.perf_counter_ns", side_effect=[
            value * 10**6 for value in [0, 260, 360, 510, 960, 1000]
        ]):
            timer = probe.StartupTimer()
            for key in probe.STAGES:
                timer.mark(key)
        timer.save(self.root)
        filename = self.root / "Diagnostics/qt_startup.json"
        self.assertEqual(json.loads(filename.read_text()), sample())
        hint = probe.startup_hint(self.root)
        self.assertIn("1000 мс", hint)
        self.assertIn("«создание окна и страниц» (450 мс)", hint)
        filename.write_text('{"private":"not a sample"}')
        self.assertFalse(probe.startup_hint(self.root))
        filename.write_text("invalid")
        self.assertFalse(probe.startup_hint(self.root))
        with patch("improvement_delivery._write_text_atomic", side_effect=PermissionError()):
            timer.save(self.root)

    def test_compare_does_not_infer_timings_from_missing_or_malformed_data(self):
        first = {"startup": sample()}
        for bad in (None, {}, [], sample(-1), sample(False), sample("450"), sample(float("inf")),
                    sample(float("nan")), sample(999999), dict(sample(), prompt="private")):
            with self.subTest(bad=bad):
                result = probe.compare_startups(first, {"startup": bad})
                self.assertFalse(result["available"])
                self.assertNotIn("percent", result)
                self.assertNotIn("private", result["summary"])
        result = probe.compare_startups(first, {"startup": sample(350)})
        self.assertTrue(result["available"])
        self.assertAlmostEqual(result["percent"], -10)
        self.assertEqual(result["stages"]["window"], dict(before_ms=450, after_ms=350))

    def test_runner_and_child_both_refuse_host_even_with_a_probe_marker(self):
        with patch.object(sandbox, "_is_windows_sandbox_guest", return_value=False), \
                patch.object(sys, "frozen", True, create=True), patch("subprocess.run") as runner, \
                patch.dict(os.environ, {probe.GUEST_MODE: "child", "MOYA_WINDOWS_SANDBOX": "1"}):
            self.assertFalse(probe.launch_guest_probe(self.root))
            self.assertEqual(sandbox._probe_child(self.root, self.root / "result"), 3)
            self.assertEqual(sandbox.run_proposal_tests_cli(self.root, self.root / "result"), 3)
            runner.assert_not_called()
        script = sandbox._guest_script(180, measure_startup=True)
        self.assertIn("ISH_GUEST_QT_PROBE'] = 'tests'", script)
        self.assertIn("WaitForExit(180000)", script)
        self.assertIn("startup = $testData.startup", script)
        self.assertNotIn("--self-test-startup", script)

    def test_guest_launch_is_disposable_and_uses_a_separate_profile(self):
        seen = []

        def observe(command, *, cwd, env, timeout, check):
            self.assertEqual(command[1:3], ["--run-proposal-tests", str(self.root)])
            self.assertNotIn("--self-test-startup", command)
            self.assertEqual(env[probe.GUEST_MODE], "child")
            profile = Path(env["APPDATA"])
            self.assertNotEqual(profile, self.root)
            self.assertTrue(json.loads((profile / "ISH/config.json").read_text())["offline_mode"])
            seen.append(profile)
            Path(command[-1]).write_text(json.dumps(sample()))
            return SimpleNamespace(returncode=0)

        with patch.object(sandbox, "_is_windows_sandbox_guest", return_value=True), \
                patch.object(sys, "frozen", True, create=True), patch("subprocess.run", side_effect=observe):
            self.assertEqual(probe.launch_guest_probe(self.root), sample())
        self.assertFalse(seen[0].exists())

    def test_single_guest_measurement_does_not_reenter_smoke_or_run_tests(self):
        app, window = Mock(), Mock()
        fake_qt = SimpleNamespace(__file__=str(self.root / "qt_app.py"),
                                  _startup=SimpleNamespace(stages=sample()), _smoke=Mock())
        real_smoke = fake_qt._smoke

        def run(*, smoke):
            self.assertTrue(smoke)
            fake_qt._smoke(app, window)

        fake_qt.run_qt = run
        output = self.root / "result"
        with patch.dict(sys.modules, {"qt_app": fake_qt}), \
                patch.object(sandbox, "_is_windows_sandbox_guest", return_value=True), \
                patch.dict(os.environ, {probe.GUEST_MODE: "child"}):
            self.assertEqual(sandbox._probe_child(self.root, output), 0)
            fake_qt.__file__ = str(self.root / "Runner/qt_app.py")
            self.assertEqual(sandbox._probe_child(self.root, output), 2)
        self.assertEqual(json.loads(output.read_text()), sample())
        real_smoke.assert_not_called()
        window.close.assert_called_once()
        app.processEvents.assert_called_once()

    def test_reports_never_put_exception_text_into_failed_test_identifiers(self):
        class Fixture(unittest.TestCase):
            def test_ok(self):
                pass

            def test_bad(self):
                self.fail("PRIVATE")

            def test_error(self):
                raise ValueError("PRIVATE")

        Fixture.__qualname__ = "Fixture"
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(Fixture)
        result = unittest.TextTestRunner(stream=io.StringIO(), resultclass=sandbox.TimedTestResult).run(suite)
        self.assertTrue(result.ids_complete)
        self.assertEqual(len(result.successful_ids), 1)
        self.assertTrue(result.successful_ids[0].endswith(".test_ok"))
        self.assertEqual({row["reason"] for row in result.failed_tests}, {"AssertionError", "ValueError"})
        self.assertNotIn("PRIVATE", str(result.failed_tests))
        self.assertFalse(sandbox._failed_tests([dict(name="../../secret", reason="Error")]))

    def test_guest_runner_excludes_skipped_cases_and_keeps_only_safe_skip_categories(self):
        class Fixture(unittest.TestCase):
            @unittest.skip("Requires Python CLI")
            def test_cli(self):
                self.fail()

            @unittest.skip("PRIVATE_USER_DATA")
            def test_private(self):
                self.fail()

            def test_completed(self):
                pass

        Fixture.__qualname__ = "Fixture"
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(Fixture)
        result = unittest.TextTestRunner(stream=io.StringIO(), resultclass=sandbox.TimedTestResult).run(suite)
        self.assertEqual(result.totals(), {"tests_run": 1, "skipped": 2, "requires_python_cli": 1})
        self.assertEqual(len(result.successful_ids), 1)
        self.assertTrue(result.successful_ids[0].endswith(".test_completed"))
        self.assertNotIn("PRIVATE_USER_DATA", str(sandbox._skip_counts(result.totals())))

        root, bundle = self._bundle()
        approved = dict(outcome(["test_completed"]), **result.totals())
        report = sandbox.test_change_bundle(bundle, root, sandbox_executor=Mock(return_value=approved))
        self.assertTrue(report["passed"], report)
        self.assertEqual(report["tests_run"], 1)
        self.assertEqual(report["baseline"]["skipped"], 2)
        self.assertEqual(report["requires_python_cli"], 1)
        self.assertIn("Python", report["skip_summary"])
        self.assertIn("skipped = [int]$testData.skipped", sandbox._guest_script(30))
        skipped = dict(outcome([]), skipped=3, requires_python_cli=2)
        report = sandbox.test_change_bundle(bundle, root, sandbox_executor=Mock(return_value=skipped))
        self.assertFalse(report["passed"])
        self.assertIn("Пропущено", report["skip_summary"])

    def _bundle(self):
        project = self.root / "project"
        project.mkdir()
        (project / "sample.py").write_text("VALUE = 1\n")
        bundle = save_change_bundle(
            self.root / "Updates", "sample.py", "VALUE = 1\n", "VALUE = 2\n",
            "--- a/sample.py\n+++ b/sample.py\n@@ -1 +1 @@\n-VALUE = 1\n+VALUE = 2\n",
        )
        return project, bundle

    def test_bundle_runs_paired_measurement_in_disjoint_copies_with_a_verified_report(self):
        root, bundle = self._bundle()
        copies = []

        def executor(project, result, timeout):
            copies.append((project, result))
            if len(copies) == 1:
                return outcome(["sample.test_old"])
            return outcome(["sample.test_old", "sample.test_new"], 350)

        report = sandbox.test_change_bundle(bundle, root, compare_performance=False, measure_startup=True,
                                            sandbox_executor=executor)
        self.assertTrue(report["passed"], report)
        self.assertNotEqual(*copies)
        self.assertEqual(len(copies), 2)
        self.assertAlmostEqual(report["startup"]["percent"], -10)
        self.assertEqual(report["regression"]["added"], ["sample.test_new"])
        self.assertEqual(report["regression"]["retained"], 1)
        saved = json.loads((bundle / "test_report.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["startup"], report["startup"])
        self.assertEqual(saved["patch_sha256"], hashlib.sha256((bundle / "changes.patch").read_bytes()).hexdigest())
        self.assertEqual(saved["checked_hashes"]["sample.py"],
                         [hashlib.sha256(code).hexdigest() for code in (b"VALUE = 1\n", b"VALUE = 2\n")])
        self.assertEqual((root / "sample.py").read_text(), "VALUE = 1\n")

    def test_missing_measurements_or_replaced_checks_prevent_approval(self):
        project, bundle = self._bundle()
        before = outcome(["test_ok"])
        for after in (outcome(["test_new"]), dict(before, startup=None)):
            report = sandbox.test_change_bundle(bundle, project, measure_startup=True,
                                                sandbox_executor=Mock(side_effect=[before, after]))
            self.assertFalse(report["passed"])
            self.assertTrue(report["error"])
        for invalid in (["twice", "twice"], ["incorrect/format"], ["x"] * 1801):
            self.assertFalse(sandbox.compare_successful_tests(before, outcome(invalid))["available"])

    def test_cancellation_between_baseline_and_candidate_never_runs_candidate(self):
        project, bundle = self._bundle()
        sandbox_executor = Mock(return_value=outcome(["ok"]))
        with self.assertRaises(InterruptedError):
            sandbox.test_change_bundle(bundle, project, measure_startup=True, sandbox_executor=sandbox_executor,
                                       cancelled=lambda: sandbox_executor.called)
        self.assertEqual(sandbox_executor.call_count, 1)
        self.assertFalse((bundle / "test_report.json").exists())
