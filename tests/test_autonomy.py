"""Offline regression tests. No real network, model, installer or generated Python is run."""
from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import autonomous_build as builds
import autonomous_development as dev
import autonomous_skills as skills
import evolution_memory as memory
from autonomy_interface import AutonomyController, busy, interval_label
from update_interface import UpdateInterfaceMixin
from workspace_store import Workspace

REVIEW = dict(modules={"context_engine.py": {}, "main.py": {}}, duplicates=[], suggestions=[
    dict(path="main.py", task="Защищённое ядро"),
    dict(path="context_engine.py", task="Оптимизировать отбор контекста"),
])


class AutonomyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "state.json"
        self.state = dev.fresh()
        self.options = dict(enabled=True, goal="", web_search_enabled=True)
        self.review = patch("autonomous_development.review_project", return_value=REVIEW).start()
        self.addCleanup(patch.stopall)

    def cycle(self, **kwargs):
        options = dict(self.options, **kwargs)
        dev.cycle(self.state, options, self.root, self.root / "Builds", self.root / "Updates", lambda: False)

    def test_attempts_ignore_old_journal_text_and_only_keep_recent_events(self):
        old = dict(self.state, history=["Старое сообщение"])
        del old["attempts"]
        self.path.write_text(json.dumps(old), encoding="utf-8")
        self.state = dev.load_state(self.path)
        self.assertIn("пока пуста", memory.memory_text(self.state))
        self.assertEqual(self.state["history"], old["history"])
        memory.remember(self.state, "csv", "manual")
        for _ in range(memory.LIMIT):
            memory.remember(self.state, "excel", "skill", steps=["excel"])
        dev.commit(self.path, self.state, lambda: False)
        loaded = dev.load_state(self.path)
        self.assertEqual(len(loaded["attempts"]), memory.LIMIT)
        self.assertTrue(all(e["key"] == "excel" for e in loaded["attempts"]))

    def test_invalid_attempts_rejected_before_use(self):
        memory.remember(self.state, "слова", "skill", steps=["frequency"])
        event = self.state["attempts"][0]
        for invalid in [dict(steps=["exec"]), dict(result="unknown"), dict(key="внешний текст"),
                        dict(text="unexpected"), dict(time=True), dict(digest="not a hash")]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.path.write_text(json.dumps(dict(self.state, attempts=[dict(event, **invalid)])), encoding="utf-8")
                dev.load_state(self.path)

    def test_lessons_are_bounded_distinct_and_exclude_exception_text(self):
        with patch("autonomous_development.develop", side_effect=RuntimeError("private details")):
            self.cycle(code=True)
        target = "context_engine.py"
        self.assertEqual(memory.lessons(self.state, target), [memory.FAILURE["error"]])
        self.assertNotIn("private details", json.dumps(self.state["attempts"]))
        for reason in ["quality", "review", "tests", "review"]:
            memory.remember(self.state, target, reason)
        self.assertEqual(memory.lessons(self.state, target),
                         [memory.FAILURE[k] for k in ("review", "tests", "quality")])

    def test_exhausted_local_search_waits_for_change_or_explicit_retry(self):
        goal = "секрет => xyz"
        self.cycle(goal=goal)
        event = self.state["attempts"][0]
        self.assertEqual(event["result"], "examples")
        self.assertNotIn("секрет", json.dumps(self.state["attempts"], ensure_ascii=False))
        dev.commit(self.path, self.state, lambda: False)
        self.state = dev.load_state(self.path)
        key = event["key"]
        now = self.state["failures"][key]["retry"]

        def first(**kwargs):
            return dev.plan(self.state, dict(self.options, **kwargs), REVIEW, now)[0][1]

        self.assertNotEqual(first(goal=goal), key)
        self.assertTrue(first(goal="a => A").startswith("текст-"))
        self.assertEqual(first(goal=goal, model=True), key)
        controller = AutonomyController.__new__(AutonomyController)
        controller.running = False
        controller.state, controller.path = self.state, self.path
        controller.refresh = Mock()
        controller.retry()
        self.state = dev.load_state(self.path)
        self.assertEqual(first(goal=goal), key)
        self.assertEqual(self.state["attempts"], [event])

    def test_model_gets_only_same_task_lessons_and_checks_stay_blind(self):
        goal = "Заглавные символы"
        proposal = dict(title="тест", contract="Все буквы заглавные")
        checks = json.dumps(dict(checks=[["b", "B"], ["c", "C"], ["", ""]]))
        with patch("autonomous_development.local_model", side_effect=[
                json.dumps(proposal), '{"steps":["lower"]}', checks]):
            self.cycle(goal=goal, model=True)
        event = self.state["attempts"][0]
        self.assertEqual((event["result"], event["steps"]), ("mismatch", ["lower"]))
        memory.remember(self.state, "excel", "slow")
        dev.commit(self.path, self.state, lambda: False)
        self.state = dev.load_state(self.path)
        with patch("autonomous_development.time.time", return_value=self.state["next_run"]), \
                patch("autonomous_development.local_model", side_effect=[
                    json.dumps(proposal), '{"steps":["upper"]}', checks, '{"approved":true,"findings":[]}']) as model:
            self.cycle(goal=goal, model=True)
        draft, implementation, blind, review = [json.loads(call.args[1][-1]["content"]) for call in model.call_args_list]
        self.assertEqual(len(draft["previous"]), 1)
        self.assertIn("lower", draft["previous"][0])
        self.assertEqual(implementation["previous"], draft["previous"])
        self.assertEqual(review["steps"], ["upper"])
        self.assertEqual(set(blind), {"goal", "description"})
        self.assertEqual(memory.lessons(self.state, event["key"]), [])
        self.assertNotIn(event["key"], self.state["failures"])
        self.assertEqual(self.state["attempts"][0]["steps"], ["upper"])
        self.assertNotIn(goal, memory.memory_text(self.state))

    def test_no_attempt_for_cancellation_or_idle_cycle(self):
        self.state["blocked"] = list(skills.GOALS)
        self.cycle()
        self.assertFalse(self.state["attempts"])
        self.state["blocked"] = []
        with patch("autonomous_development.develop", return_value=("b" * 64, "ok")):
            cancelled = Mock(side_effect=[False, False, False, True])
            dev.cycle(self.state, dict(self.options, code=True), self.root, self.root, self.root, cancelled)
        self.assertFalse(self.state["attempts"])
        self.assertFalse(self.state["builds"])

    def test_sandbox_memory_distinguishes_rejection_no_change_and_rollback(self):
        digest = "d" * 64
        with patch("autonomous_development.develop", side_effect=[
                builds.BuildRejected("review"), ("", "нет"), (digest, "готово")]) as develop:
            for n in range(3):
                with patch("autonomous_development.time.time", return_value=1_800_000_000 + n * 86400):
                    self.cycle(code=True)
            self.assertIn(memory.FAILURE["review"], develop.call_args_list[1].args[4])
        dev.rollback(self.state, "Python")
        events = self.state["attempts"]
        self.assertEqual([e["result"] for e in events], ["manual", "build", "unchanged", "review"])
        self.assertEqual(events[0]["key"], "context_engine.py")
        self.assertEqual(events[0]["digest"], digest)
        self.assertIn("Успешно 1 · ошибок 1 · без изменений 1 · откатов 1", memory.memory_text(self.state))

    def test_schedule_range_and_default(self):
        self.assertEqual(list(dev.INTERVALS_MINUTES), list(range(30, 1441, 30)))
        self.assertEqual([interval_label(m) for m in (30, 60, 90, 1440)], ["30 мин", "1 ч", "1 ч 30 мин", "24 ч"])
        for invalid in (None, -30, 0, 29, 45, 1500, True, "30"):
            self.assertEqual(dev.interval_minutes(invalid), 60)
        now = 1_800_000_000
        with patch("autonomous_development.time.time", return_value=now):
            self.cycle()
            self.assertEqual(self.state["next_run"], now + 3600)
            for minutes in (30, 90, 1440):
                self.cycle(interval_minutes=minutes)
                self.assertEqual(self.state["next_run"], now + minutes * 60)
                dev.commit(self.path, self.state, lambda: False)
                self.assertEqual(dev.load_state(self.path), self.state)

    def test_six_hour_profile_keeps_history_and_recalculates_deadline_once(self):
        now = 1_800_000_000
        started = now - 900
        legacy = dict(self.state, next_run=started + 6 * 3600, history=["first"])
        legacy.pop("interval_minutes")
        self.path.write_text(json.dumps(legacy), encoding="utf-8")
        with patch("autonomous_development.time.time", return_value=now):
            migrated = dev.load_state(self.path)
            self.assertEqual(migrated["next_run"], started + 3600)
            self.assertEqual(migrated["history"], ["first"])
            dev.commit(self.path, migrated, lambda: False)
            self.assertEqual(dev.load_state(self.path), migrated)

    def test_change_interval_replaces_timer_and_handles_overdue_cycle(self):
        now = 1_800_000_000
        controller = AutonomyController.__new__(AutonomyController)
        controller.app = Mock()
        controller.timer = "old_timer"
        controller.running = controller.closed = False
        controller.preferences = self.root / "options.json"
        controller.options = dict(self.options, interval_minutes=60)
        controller.interval = Mock()
        controller.refresh_schedule = Mock()
        controller.state = dict(self.state, next_run=now + 600)
        with patch("autonomy_interface.time.time", return_value=now):
            controller.interval.current.return_value = dev.INTERVALS_MINUTES.index(1440)
            controller.change_interval()
            controller.app.root.after_cancel.assert_called_once_with("old_timer")
            controller.app.root.after.assert_called_once_with((86400 - 3000) * 1000, controller.tick)
            self.assertEqual(json.loads(controller.preferences.read_text(encoding="utf-8"))["interval_minutes"], 1440)
            controller.interval.current.return_value = 0
            controller.change_interval()
            self.assertEqual(controller.state["next_run"], now - 1200)
            controller.app.root.after.assert_called_with(1000, controller.tick)
            controller.start = Mock()
            controller.tick()
            controller.start.assert_called_once_with(scheduled=True)

    def test_retries_follow_interval_and_keep_separate_daily_code_limit(self):
        now = 1_800_000_000
        with patch("autonomous_development.time.time", return_value=now), \
                patch("autonomous_development.build", side_effect=ValueError("test")):
            self.cycle(goal="Excel", interval_minutes=30)
        self.assertEqual(self.state["failures"]["excel"]["retry"], now + 1800)
        self.state["last_code"] = now
        tasks = dev.plan(self.state, dict(self.options, code=True), REVIEW, now + 1800)
        self.assertNotIn("context_engine.py", [key for _, key, _, _ in tasks])

    def test_explicit_opt_in_resource_pressure_and_cancel_before_commit(self):
        self.cycle(enabled=False)
        self.review.assert_not_called()
        governor = SimpleNamespace(gaming=False, last_snapshot=SimpleNamespace(throttled=False))
        app = SimpleNamespace(resource_governor=governor)
        self.assertFalse(busy(app))
        governor.last_snapshot.throttled = True
        self.assertTrue(busy(app))
        governor.last_snapshot.throttled = False
        app._database_restore_in_progress = True
        self.assertTrue(busy(app))
        self.cycle()
        self.assertFalse(dev.commit(self.path, self.state, lambda: True))
        self.assertFalse(self.path.exists())

    def test_prioritize_repeated_request_without_storing_dialog(self):
        for _ in range(2):
            dev.observe(self.state, "Посчитай частоту слов в секретном письме")
        self.assertNotIn("секрет", json.dumps(self.state, ensure_ascii=False))
        self.cycle()
        self.assertEqual(list(self.state["skills"]), ["слова"])
        self.assertTrue(self.state["plan"])
        self.cycle(goal="Добавь сводку Excel")
        self.assertEqual(list(self.state["skills"]), ["слова", "excel"])
        self.assertIn("Модулей 2", self.state["last_check"])

    def test_offline_synthesis_generalizes_to_unseen_input_and_restores(self):
        self.cycle(goal="б,а => А, Б || в,я,г => В, Г, Я")
        key = next(iter(self.state["skills"]))
        self.assertEqual(dev.use_skill(self.state, key, "г,ж,а"), "А, Г, Ж")
        dev.commit(self.path, self.state, lambda: False)
        self.assertEqual(dev.load_state(self.path), self.state)
        self.assertEqual(self.state["uses"][key]["count"], 1)

    def test_disallowed_generated_operation_never_executes(self):
        for program in ([], ["exec"], ["sort", "excel"], ["lower"] * 7, ["open"], ["import"], [123]):
            with self.assertRaises(ValueError):
                skills.execute(program, "sample")
        with patch("autonomous_development.local_model", return_value='{"steps":["exec"]}'):
            self.cycle(goal="hello => HELLO", model=True)
        self.assertEqual(next(iter(self.state["skills"].values()))["program"]["steps"], ["upper"])

    def test_model_invents_new_skill_with_separate_blind_checks(self):
        proposal = json.dumps(dict(title="Список слов", contract="Слова по алфавиту заглавными буквами"))
        code = json.dumps(dict(steps=["words", "upper", "sort"]))
        checks = json.dumps(dict(checks=[["b a", "A\nB"], ["abc", "ABC"], ["", ""]]))
        with patch("autonomous_development.local_model", side_effect=[
                proposal, code, checks, '{"approved":true,"findings":[]}']) as model:
            self.cycle(goal="Слова заглавными буквами по алфавиту", model=True)
            self.assertNotIn("steps", model.call_args_list[2].args[1][-1]["content"])
            self.assertEqual([call.args[1][0]["content"].split(".")[0] for call in model.call_args_list],
                             ["РОЛЬ: АРХИТЕКТОР", "РОЛЬ: РАЗРАБОТЧИК", "РОЛЬ: ТЕСТИРОВЩИК", "РОЛЬ: КРИТИК"])
        key = next(iter(self.state["skills"]))
        self.assertEqual(dev.use_skill(self.state, key, "lime apple"), "APPLE\nLIME")
        with patch("autonomous_development.local_model", side_effect=[
                proposal, code.replace('"upper"', '"lower"'), checks]):
            self.cycle(goal="Ещё один навык", model=True)
        self.assertEqual(len(self.state["skills"]), 1)
        self.assertTrue(self.state["failures"])

    def test_reviewer_must_explicitly_approve_a_model_designed_skill(self):
        replies = [json.dumps(dict(title="Регистр", contract="Все буквы заглавные")),
                   '{"steps":["upper"]}', '{"checks":[["a","A"],["b","B"],["",""]]}',
                   '{"approved":"true","findings":[]}']
        with patch("autonomous_development.local_model", side_effect=replies):
            self.cycle(goal="Заглавные символы", model=True)
        self.assertEqual(self.state["skills"], {})
        self.assertEqual(self.state["attempts"][0]["result"], "critic")

    def test_role_models_selected_only_by_system_header_and_local_restrictions_preserved(self):
        from development_roles import MODEL_ROLES, role_prompt
        from self_improvement_interface import SelfImprovementInterfaceMixin
        app = SelfImprovementInterfaceMixin()
        app.api_key = ""
        app.config = dict(mode="Только локально", ollama_model="base", ollama_url="http://localhost:11434")
        app.resource_governor, app.improve_status_var, app._call_ollama = Mock(), Mock(), Mock()
        app.developer_model_vars = {key: Mock() for key in MODEL_ROLES}
        for key, var in app.developer_model_vars.items():
            var.get.return_value = key + "-model"
        with patch("self_improvement_interface.CONFIG_PATH", self.root / "settings.json"):
            app.save_developer_models()
        for key in MODEL_ROLES:
            messages = [dict(role="system", content=role_prompt(key, "Задача"))]
            app._current_model_call(messages)
            self.assertEqual(app._call_ollama.call_args.args[0]["ollama_model"], key + "-model")
        app._current_model_call([dict(role="user", content=role_prompt("coder", "Текст"))])
        self.assertEqual(app._call_ollama.call_args.args[0]["ollama_model"], "base")
        messages = [dict(role="system", content=role_prompt("tester", "Проверка"))]
        with patch("autonomous_build.http.client.HTTPConnection") as conn:
            conn.return_value.getresponse.return_value.status = 200
            conn.return_value.getresponse.return_value.read.return_value = b'{"message":{"content":"ok"}}'
            for model, expected in [("tester-model", "tester-model"), ("", "base")]:
                app.config["developer_tester_model"] = model
                builds.local_model(app.config, messages)
                body = conn.return_value.request.call_args.args[2]
                self.assertEqual(json.loads(body)["model"], expected)
            app.config["developer_tester_model"] = "remote:cloud"
            with self.assertRaises(ValueError):
                builds.local_model(app.config, messages)
            self.assertEqual(conn.call_count, 2)

    def test_docs_fixed_url_cached_and_offline_override(self):
        with patch("autonomous_development.fetch_page", return_value={"content": "dict.fromkeys"}) as fetch:
            self.cycle(goal="Сводка CSV", docs=True, offline_mode=True)
            self.cycle(goal="Сводка Excel", docs=True, web_search_enabled=False)
            fetch.assert_not_called()
            self.cycle(goal="дубликаты строк из письма", docs=True)
            dev.study(self.state, "stdtypes", self.options, self.state["next_run"])
            fetch.assert_called_once_with("https://docs.python.org/3/library/stdtypes.html", timeout=8)
        self.assertEqual(self.state["knowledge"]["stdtypes"]["excerpt"], "dict.fromkeys")

    def test_persistent_rollback_blocks_automatic_reinstallation(self):
        self.cycle()
        self.cycle(goal="Excel")
        self.state["skills"]["excel"]["program"]["steps"] = ["open"]
        dev.commit(self.path, self.state, lambda: False)
        self.state = dev.load_state(self.path)
        self.assertEqual(list(self.state["skills"]), ["список"])
        self.assertIn("Автооткат", self.state["history"][0])
        self.assertEqual(self.state["attempts"][0]["result"], "verification")
        self.assertNotIn("open", memory.memory_text(self.state))
        dev.rollback(self.state, "список")
        self.cycle(goal="Excel")
        self.assertEqual(list(self.state["skills"]), ["csv"])

    def test_bad_input_is_not_a_regression_but_repeated_slow_runs_are(self):
        self.cycle(goal="Excel")
        with self.assertRaises(skills.InputError):
            dev.use_skill(self.state, "excel", b"broken")
        self.assertIn("excel", self.state["skills"])
        self.cycle(goal="CSV")
        with patch("autonomous_development.time.monotonic", side_effect=[1, 3, 4, 6, 7, 9]):
            for _ in range(3):
                dev.use_skill(self.state, "csv", "x\n1")
        self.assertNotIn("csv", self.state["skills"])
        self.assertEqual([e["result"] for e in self.state["attempts"]], ["slow", "skill", "skill"])
        self.assertIn("excel", self.state["skills"])

    def test_excel_shared_strings_sparse_columns_no_formulas_or_dtd(self):
        with io.BytesIO() as raw:
            with zipfile.ZipFile(raw, "w") as archive:
                archive.writestr("xl/sharedStrings.xml", '<sst xmlns="urn:x"><si><t>10</t></si></sst>')
                archive.writestr("xl/worksheets/sheet1.xml", '<worksheet xmlns="urn:x"><sheetData>'
                                 '<row><c r="B1" t="s"><v>0</v></c></row>'
                                 '<row><c r="B2"><v>20</v></c><c r="D2"><f>1+2</f></c></row>'
                                 '</sheetData></worksheet>')
            value = skills.execute(["excel"], raw.getvalue())
            self.assertIn("B · чисел 2, сумма 30, среднее 15", value)
            self.assertNotIn("D ·", value)
        raw = io.BytesIO()
        with zipfile.ZipFile(raw, "w") as archive:
            archive.writestr("xl/worksheets/sheet1.xml", '<!DOCTYPE xml><worksheet/>')
        with self.assertRaises(skills.InputError):
            skills.execute(["excel"], raw.getvalue())

    def test_weekly_report_is_project_scoped_and_idempotent(self):
        connection = sqlite3.connect(":memory:")
        self.addCleanup(connection.close)
        connection.row_factory = sqlite3.Row
        workspace = Workspace(connection)
        now = 1764872745
        workspace.schedule(1, "Напоминание", "Встреча", now + 42, 0)
        workspace.schedule(1, "Напоминание", "Позже", now + 8 * 86400, 0)
        workspace.schedule(workspace.add_project("Другой"), "Напоминание", "Чужая задача", now + 60, 0)
        self.cycle(weekly=True)
        self.assertTrue(dev.publish_week(self.state, workspace, 1, now))
        self.assertFalse(dev.publish_week(self.state, workspace, 1, now + 60))
        report = workspace.material(1)["content"]
        self.assertIn("Встреча", report)
        self.assertNotIn("Позже", report)
        self.assertNotIn("Чужая", report)

    def test_planner_protects_core_and_limits_retries(self):
        with patch("autonomous_development.develop", side_effect=ValueError("отклонено")) as develop:
            for n in range(4):
                with patch("autonomous_development.time.time", return_value=1_800_000_000 + n * 86400):
                    self.cycle(code=True)
            self.assertEqual(develop.call_count, 3)
            self.assertEqual(develop.call_args.args[3], "context_engine.py")
            self.assertIn("Оптимизировать", develop.call_args.args[4])
            self.assertEqual(self.state["builds"], [])
            self.assertEqual(self.state["failures"]["context_engine.py"]["count"], 3)

    def test_loopback_only_and_no_cloud_model(self):
        with patch("autonomous_build.http.client.HTTPConnection") as conn:
            for url, model in (("http://example.org", "local"), ("http://127.0.0.1", "model:cloud"),
                               ("http://localhost@elsewhere", "model")):
                with self.assertRaises(ValueError):
                    builds.local_model(dict(ollama_url=url, ollama_model=model), [])
            conn.assert_not_called()

    def test_quality_gate_requires_sandbox_baseline_and_comparable_performance(self):
        report = dict(passed=True, sandboxed=True, failures=0, errors=0, tests_exit_code=0, tests_run=3,
                      performance=dict(count=2, percent=4), baseline=dict(passed=True, tests_run=2))
        self.assertTrue(builds.quality_gate(report))
        for bad in [dict(sandboxed=False), dict(tests_run=1), dict(errors=1), dict(baseline={}),
                    dict(performance=dict(count=0)), dict(performance=dict(count=1, percent=21))]:
            self.assertFalse(builds.quality_gate(dict(report, **bad)))

    def test_isolated_rebuild_uses_only_allowed_overlays_and_checks_digest(self):
        project = self.root / "Project"
        (project / "tests").mkdir(parents=True)
        (project / "main.py").write_text("CORE = 1")
        with self.assertRaises(ValueError):
            builds.rebuild(project, self.root, "main.py", {"main.py": "", "tests/test_core.py": ""})
        changes = {"context_engine.py": "VALUE = 2", "tests/test_context_engine.py": "# example"}
        digest = builds.rebuild(project, self.root, "context_engine.py", changes)
        (project / "main.py").write_text("CORE = 3")
        (project / "context_engine.py").write_text("VALUE = 1")
        builds.restore_overlay(project, self.root, digest)
        self.assertEqual((project / "context_engine.py").read_text(), "VALUE = 2")
        self.assertEqual((project / "main.py").read_text(), "CORE = 3")
        builds.archive_path(self.root, digest).write_bytes(b"corrupt")
        with self.assertRaises(ValueError):
            builds.restore_overlay(project, self.root, digest)
        self.state["builds"] = [digest]
        with patch("autonomous_development.develop") as develop:
            self.cycle(code=True)
            self.assertFalse(self.state["builds"])
            develop.assert_not_called()

    def test_official_install_only_on_opt_in_clean_exit_and_intact_manifest(self):
        app = UpdateInterfaceMixin()
        app.config = dict(auto_update_check=True, install_root_dir=str(self.root), update_repo="MrNike227/ISH")
        app.autonomy = SimpleNamespace(options=dict(enabled=True, updates=True), running=False)
        app._database_restore_in_progress = False
        app._apply_staged_update = Mock()
        app.on_close = Mock()
        app.staged_update_path = self.root / "staging" / "ISH.exe"
        app.staged_update_version = "4.4.3"
        app.staged_update_path.parent.mkdir()
        manifest = app.staged_update_path.parent / "build_manifest.json"
        manifest.write_bytes(b"ok")
        url = "https://github.com/MrNike227/ISH/releases/download/v4.4.3/ISH.zip"
        info = dict(version="4.4.3", package_url=url, checksum_url=url + ".sha256")
        self.assertTrue(app._official_package(info))
        self.assertFalse(app._official_package(dict(info, package_url=url.replace("MrNike227", "Unknown"))))
        pending = app.staged_update_path, app.staged_update_version, hashlib.sha256(b"ok").hexdigest()
        with patch.object(sys, "frozen", True, create=True), patch.object(sys, "executable", str(self.root / "App/ISH.exe")):
            for disabled in [dict(offline_mode=True), dict(update_repo="Other/ISH"), dict(auto_update_check=False)]:
                with patch.dict(app.config, disabled):
                    self.assertFalse(app._allow_unattended_update())
            app._install_on_exit = pending
            app.autonomy.options["enabled"] = False
            app.close_from_window()
            app._install_on_exit = pending
            app.autonomy.options["enabled"] = True
            manifest.write_bytes(b"changed")
            app.close_from_window()
            app._apply_staged_update.assert_not_called()
            manifest.write_bytes(b"ok")
            app._install_on_exit = pending
            app.close_from_window()
            app._apply_staged_update.assert_called_once_with(self.root.resolve() / "App")

    def test_isolated_development_connects_planner_coder_reviewer_and_new_base(self):
        target = "context_engine.py"
        paired = "tests/test_context_engine.py"
        source = self.root / "source_project"
        (source / "tests").mkdir(parents=True)
        (source / target).write_text("VALUE = 1\n")
        (source / paired).write_text("EXPECTED = 1\n")
        (source / "main.py").write_text("from context_engine import VALUE\n")
        proposal = json.dumps(dict(suggestions=[dict(title="Скорректировать значение", problem="Неверная константа",
                                                      current="VALUE = 1", proposed="VALUE = 2", benefit="Верный результат")]))
        plan = json.dumps(dict(proceed=True, plan="Обновить константу", contract="VALUE равна 2"))
        code = json.dumps({"edits": [{"path": target, "old": "VALUE = 1", "new": "VALUE = 2"}]})
        tests = json.dumps({"edits": [{"path": paired, "old": "EXPECTED = 1", "new": "EXPECTED = 2"}]})
        review = json.dumps(dict(approved=True, findings=[], summary="ok"))
        report = dict(sandboxed=True, passed=True, tests_run=3, tests_exit_code=0, failures=0, errors=0,
                      baseline=dict(passed=True, tests_run=3), performance=dict(count=2, percent=4, summary="ok"))
        folder = self.root / "Builds"
        with patch.object(sys, "frozen", True, create=True), patch.object(builds, "resource_path", return_value=source), \
                patch.object(builds, "get_windows_sandbox_status", return_value={"ready": True}), \
                patch.object(builds, "local_model", side_effect=[proposal, plan, code, tests, review]) as model, \
                patch("background_developer.test_change_bundle", return_value=report) as test:
            result, _ = builds.develop(folder, "", self.root / "Updates", target, "Проверить константу", {}, lambda: False)
        self.assertIn("Проверить константу", model.call_args_list[0].args[1][-1]["content"])
        self.assertEqual(json.loads(model.call_args_list[2].args[1][-1]["content"])["allowed"], [target])
        self.assertEqual(json.loads(model.call_args_list[3].args[1][-1]["content"])["allowed"], [paired])
        self.assertTrue(test.call_args.kwargs["compare_performance"])
        with zipfile.ZipFile(builds.archive_path(folder, result)) as archive:
            self.assertEqual(archive.read(target).strip(), b"VALUE = 2")
            self.assertEqual(archive.read(paired).strip(), b"EXPECTED = 2")
        self.assertEqual((source / target).read_text(), "VALUE = 1\n")

    def test_auto_download_has_explicit_defer_and_falls_back_to_manual(self):
        app = UpdateInterfaceMixin()
        app._silent_official_check = True
        app._update_window = Mock(busy=False)
        app.config = dict(auto_update_check=True, install_root_dir=str(self.root), update_repo="MrNike227/ISH")
        app.autonomy = SimpleNamespace(options=dict(enabled=True, updates=True), running=False)
        app.update_status_var = Mock()
        url = "https://github.com/MrNike227/ISH/releases/download/v4.4.3/ISH.zip"
        info = dict(available=True, version="4.4.3", package_url=url, checksum_url=url + ".sha256")
        with patch.object(sys, "frozen", True, create=True), patch.object(sys, "executable", str(self.root / "App/ISH.exe")), \
                patch("update_interface.threading.Thread") as thread:
            app._on_update_check(info)
            self.assertTrue(thread.call_args.kwargs["args"][0]["install_on_exit"])
            app._on_update_downloaded(dict(path=str(self.root / "staging" / "ISH.exe"),
                                           version="4.4.3", manifest_digest="c" * 64))
            self.assertTrue(app._install_on_exit)
            app._update_window.display.call_args.kwargs["command"]()
            self.assertIsNone(app._install_on_exit)
            app._on_update_check(info)
            self.assertEqual(thread.call_count, 1)
            self.assertEqual(app._update_window.display.call_args.kwargs["action"], "Скачать обновление")

    def test_local_commands_stop_before_chat_storage_and_plugins(self):
        from chat_interface import ChatInterfaceMixin
        app = Mock(busy=False, attachment_processing=False, pending_attachment=None, drafts={}, config={})
        app.input_box.get.return_value = "/иш список\nб\nа"
        app.store.is_temporary.return_value = True
        ChatInterfaceMixin.send_message(app)
        app.autonomy.command.assert_called_once()
        app.store.add_message.assert_not_called()
        app.plugin_manager.try_handle_command.assert_not_called()
        app._begin_reply.assert_not_called()
