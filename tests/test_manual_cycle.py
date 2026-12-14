"""One-cycle consent under resource pressure, with the Tk event queue simulated."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import autonomy_interface as ui


class ManualCycleTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.governor = SimpleNamespace(
            gaming=False, last_snapshot=SimpleNamespace(throttled=True, reason="Свободно 800 МБ ОЗУ"),
        )
        self.app = SimpleNamespace(
            root=Mock(), config={}, workspace=SimpleNamespace(project=1), resource_governor=self.governor,
            _updates_directory=lambda: self.root / "Updates", _database_restore_in_progress=False,
        )
        with patch.object(ui, "DATA_DIR", self.root), patch.object(ui.tk, "StringVar", side_effect=Mock), \
                patch.object(ui.AutonomyController, "_layout"), patch.object(ui.AutonomyController, "refresh"):
            self.controller = ui.AutonomyController(self.app, None, None)
        control = self.controller
        control.refresh = Mock()
        control.options["enabled"] = True
        enabled = control.flags["enabled"] = Mock()
        enabled.get.return_value = True
        enabled.set.side_effect = lambda value: setattr(enabled.get, "return_value", value)
        control.goal.get.return_value = "Excel"
        self.question = self.mock("autonomy_interface.messagebox.askokcancel", return_value=True)
        self.thread = self.mock("autonomy_interface.threading.Thread")
        self.cycle = self.mock("autonomy_interface.cycle", return_value=None)

    def mock(self, target, **kwargs):
        replacement = patch(target, **kwargs)
        self.addCleanup(replacement.stop)
        return replacement.start()

    def poll(self):
        _, callback, *args = self.app.root.after.call_args.args
        self.assertEqual(callback, self.controller.poll)
        callback(*args)

    def finish(self):
        self.thread.call_args.kwargs["target"]()
        self.poll()
        self.assertFalse(self.controller.running)
        self.assertFalse(self.app.background_development_busy)

    def test_confirm_runs_once_without_changing_resource_policy(self):
        control = self.controller
        control.start()
        self.assertIn("800 МБ", self.question.call_args.args[1])
        self.assertTrue(control.running)
        self.assertTrue(self.app.background_development_busy)
        self.finish()
        self.assertTrue(control.path.exists())
        self.cycle.assert_called_once()
        self.assertEqual(self.cycle.call_args.args[1]["goal"], "Excel")
        self.assertTrue(self.governor.last_snapshot.throttled)
        options = json.loads(control.preferences.read_text(encoding="utf-8"))
        self.assertEqual(set(options), {"enabled", "goal", "project", "interval_minutes"})
        control.start(scheduled=True)
        self.app.root.after.assert_called_with(60000, control.tick)
        self.thread.assert_called_once()
        self.question.assert_called_once()

    def test_decline_keeps_pending_timer_and_does_not_save_settings(self):
        self.question.return_value = False
        control = self.controller
        control.timer = "pending"
        control.start()
        self.thread.assert_not_called()
        self.assertFalse(control.preferences.exists())
        self.assertEqual(control.timer, "pending")
        self.app.root.after_cancel.assert_not_called()

    def test_automatic_cycle_waits_without_prompting(self):
        self.controller.tick()
        self.question.assert_not_called()
        self.thread.assert_not_called()
        self.app.root.after.assert_called_once_with(60000, self.controller.tick)

    def test_active_task_and_disabled_development_never_prompt_or_start(self):
        control = self.controller
        for key in ("busy", "_database_restore_in_progress", "improvement_test_busy", "background_development_busy"):
            with self.subTest(key=key), patch.object(self.app, key, True, create=True):
                control.start()
        control.options["enabled"] = False
        control.start()
        self.question.assert_not_called()
        self.thread.assert_not_called()

    def test_timer_and_second_click_during_prompt_cannot_start_a_parallel_cycle(self):
        def confirm(*args, **kwargs):
            self.governor.last_snapshot.throttled = False
            self.controller.tick()
            self.controller.start()
            return True

        self.question.side_effect = confirm
        self.controller.start()
        self.question.assert_called_once()
        self.thread.assert_called_once()
        self.finish()

    def test_database_restore_started_in_modal_prevents_launch(self):
        def confirm(*args, **kwargs):
            self.app._database_restore_in_progress = True
            return True

        self.question.side_effect = confirm
        self.controller.start()
        self.thread.assert_not_called()
        self.assertFalse(self.controller.confirming)

    def test_game_override_survives_poll_and_expires_after_one_cycle(self):
        self.governor.last_snapshot.throttled = False
        self.governor.gaming = True
        self.controller.start()
        self.assertIn("игровой режим", self.question.call_args.args[1])
        self.poll()
        self.assertFalse(self.controller.cancel.is_set())
        self.finish()
        self.assertTrue(self.controller.path.exists())
        self.controller.start(scheduled=True)
        self.thread.assert_called_once()

    def test_normal_start_skips_prompt_and_still_stops_if_game_starts(self):
        self.governor.last_snapshot.throttled = False
        self.controller.start()
        self.question.assert_not_called()
        self.governor.gaming = True
        self.finish()
        self.assertTrue(self.controller.cancel.is_set())
        self.assertFalse(self.controller.path.exists())

    def test_manual_stop_prevents_commit_even_with_consent(self):
        self.controller.start()
        self.controller.stop()
        self.finish()
        self.assertFalse(self.controller.options["enabled"])
        self.assertTrue(self.controller.cancel.is_set())
        self.assertFalse(self.controller.path.exists())

    def test_database_restore_prevents_commit_even_with_game_consent(self):
        self.governor.gaming = True
        self.controller.start()
        self.app._database_restore_in_progress = True
        self.finish()
        self.assertTrue(self.controller.cancel.is_set())
        self.assertFalse(self.controller.path.exists())
