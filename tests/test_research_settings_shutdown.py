# -*- coding: utf-8 -*-
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

import main  # Initialize the production feature-module dependency bindings.
import app_lifecycle_interface
import research_interface


class _Value:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value


class _Text:
    def __init__(self, value):
        self.value = value

    def get(self, _start, _end):
        return self.value


class ResearchSettingsShutdownTests(unittest.TestCase):
    def _research_app(self):
        class ResearchApp(research_interface.ResearchInterfaceMixin):
            pass

        app = ResearchApp()
        app.config = {"preserved_setting": "keep"}
        app.web_enabled_var = _Value(True)
        app.auto_search_current_var = _Value(False)
        app.use_research_library_var = _Value(True)
        app.research_auto_var = _Value(True)
        app.research_topics_box = _Text("  Python updates  \n")
        app.research_interval_var = _Value("96")
        app.research_results_var = _Value("99")
        app.research_fetch_var = _Value("-2")
        return app

    def test_shutdown_save_persists_current_controls_and_normalizes_limits(self):
        app = self._research_app()
        with mock.patch.object(research_interface, "atomic_json_save") as save:
            self.assertTrue(research_interface.ResearchInterfaceMixin.save_research_settings_on_close(app))

        self.assertEqual(app.config["preserved_setting"], "keep")
        self.assertTrue(app.config["web_search_enabled"])
        self.assertFalse(app.config["auto_search_current"])
        self.assertTrue(app.config["use_research_library"])
        self.assertTrue(app.config["research_auto_enabled"])
        self.assertTrue(app.config["research_auto_user_configured"])
        self.assertTrue(app.config["research_limits_user_configured"])
        self.assertEqual(app.config["research_topics"], "Python updates")
        self.assertEqual(app.config["research_interval_hours"], 48)
        self.assertEqual(app.config["research_results_limit"], 10)
        self.assertEqual(app.config["research_fetch_pages"], 0)
        self.assertTrue(app.config["cloud_modified_at"])
        save.assert_called_once_with(research_interface.CONFIG_PATH, app.config)
        self.assertTrue(app._research_settings_shutdown_saved)
        self.assertEqual(app._research_settings_shutdown_error, "")

    def test_invalid_shutdown_values_do_not_write_or_raise(self):
        app = self._research_app()
        app.research_interval_var = _Value("not-a-number")
        with mock.patch.object(research_interface, "atomic_json_save") as save:
            self.assertFalse(research_interface.ResearchInterfaceMixin.save_research_settings_on_close(app))

        save.assert_not_called()
        self.assertEqual(app.config, {"preserved_setting": "keep"})
        self.assertFalse(app._research_settings_shutdown_saved)
        self.assertIn("not-a-number", app._research_settings_shutdown_error)

    def test_window_close_saves_research_settings_before_destroying_root(self):
        events = []
        app = self._research_app()
        app.resource_governor = SimpleNamespace(stop=lambda: events.append("governor_stopped"))
        app.voice_cancel_event = None
        app._auto_improvement_after_id = None
        app._auto_research_after_id = None
        app.cloud_sync_after_id = None
        app.cloud_sync_periodic_id = None
        app.store = SimpleNamespace(close=lambda: events.append("store_closed"))
        app.avatar = None
        app.root = SimpleNamespace(
            after_cancel=mock.Mock(),
            destroy=lambda: events.append("root_destroyed"),
        )

        def record_save(path, config):
            events.append("settings_saved")
            self.assertEqual(config["research_topics"], "Python updates")

        with mock.patch.object(research_interface, "atomic_json_save", side_effect=record_save):
            # Invoke the real lifecycle implementation on an object that also has
            # the research mixin method, as the production ISHApp does.
            class ClosableResearchApp(
                research_interface.ResearchInterfaceMixin,
                app_lifecycle_interface.AppLifecycleMixin,
            ):
                pass

            real_app = ClosableResearchApp()
            real_app.__dict__.update(app.__dict__)
            app_lifecycle_interface.AppLifecycleMixin.on_close(real_app)

        self.assertLess(events.index("settings_saved"), events.index("store_closed"))
        self.assertLess(events.index("settings_saved"), events.index("root_destroyed"))
        self.assertEqual(events[-1], "root_destroyed")
        self.assertTrue(real_app._research_settings_shutdown_saved)


if __name__ == "__main__":
    unittest.main()
