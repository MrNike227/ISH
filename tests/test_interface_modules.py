# -*- coding: utf-8 -*-
from __future__ import annotations

import queue
import tkinter as tk
from tkinter import ttk
import unittest
import unittest.mock

import main
import app_configuration
import app_helpers
import app_startup
import app_initialization_interface
import app_lifecycle_interface
import backup_interface
import chat_interface
import cloud_interface
import memory_interface
import model_settings_interface
import plugin_interface
import research_interface
import self_improvement_interface
import settings_interface
import ui_components
import ui_dialogs
import ui_pages_interface
import ui_theme_interface
import update_interface
import voice_interface
import app_runtime
import subprocess
import sys
import types
from pathlib import Path


class InterfaceModuleTests(unittest.TestCase):
    def test_main_app_inherits_every_extracted_feature_mixin(self):
        mixins = (
            app_initialization_interface.ApplicationInitializationMixin,
            app_lifecycle_interface.AppLifecycleMixin,
            backup_interface.BackupInterfaceMixin,
            chat_interface.ChatInterfaceMixin,
            cloud_interface.CloudInterfaceMixin,
            memory_interface.MemoryInterfaceMixin,
            model_settings_interface.ModelSettingsMixin,
            plugin_interface.PluginInterfaceMixin,
            research_interface.ResearchInterfaceMixin,
            self_improvement_interface.SelfImprovementInterfaceMixin,
            settings_interface.SettingsInterfaceMixin,
            ui_pages_interface.UIPageMixin,
            ui_theme_interface.UIThemeMixin,
            update_interface.UpdateInterfaceMixin,
            voice_interface.VoiceInterfaceMixin,
        )
        for mixin in mixins:
            with self.subTest(mixin=mixin.__name__):
                self.assertTrue(issubclass(main.ISHApp, mixin))

    def test_remaining_ui_and_lifecycle_methods_are_owned_by_modules(self):
        self.assertIn("__init__", app_initialization_interface.ApplicationInitializationMixin.__dict__)
        self.assertIn("_build_windows_page", ui_pages_interface.UIPageMixin.__dict__)
        self.assertIn("_apply_theme", ui_theme_interface.UIThemeMixin.__dict__)
        self.assertIn("test_online", model_settings_interface.ModelSettingsMixin.__dict__)
        self.assertIn("on_close", app_lifecycle_interface.AppLifecycleMixin.__dict__)
        self.assertIn("save_resource_settings", settings_interface.SettingsInterfaceMixin.__dict__)

    def test_previous_feature_methods_remain_owned_by_their_modules(self):
        self.assertIn("_cloud_sync_worker", cloud_interface.CloudInterfaceMixin.__dict__)
        self.assertIn("_restore_backup_worker", backup_interface.BackupInterfaceMixin.__dict__)
        self.assertIn("_reply_worker", chat_interface.ChatInterfaceMixin.__dict__)
        self.assertIn("_research_worker", research_interface.ResearchInterfaceMixin.__dict__)
        self.assertIn("analyze_improvements", self_improvement_interface.SelfImprovementInterfaceMixin.__dict__)
        self.assertIn("check_for_updates", update_interface.UpdateInterfaceMixin.__dict__)
        self.assertIn("start_voice_input", voice_interface.VoiceInterfaceMixin.__dict__)
        self.assertIn("add_memory", memory_interface.MemoryInterfaceMixin.__dict__)
        self.assertIn("create_skill", plugin_interface.PluginInterfaceMixin.__dict__)
        self.assertIn("save_settings", settings_interface.SettingsInterfaceMixin.__dict__)

    def test_runtime_globals_are_selectively_bound_in_new_modules(self):
        self.assertIs(app_initialization_interface.APP_NAME, main.APP_NAME)
        self.assertNotIn("APP_VERSION", app_initialization_interface.__dict__)
        init_report = main._FEATURE_MODULE_BINDING_REPORT["app_initialization_interface"]
        self.assertEqual(init_report["required"], ())
        self.assertIs(app_initialization_interface.APP_NAME, app_configuration.APP_NAME)
        self.assertNotIn("APP_VERSION", init_report["bound"])
        self.assertIs(ui_pages_interface.tk, main.tk)
        self.assertIs(model_settings_interface.normalize_url, main.normalize_url)
        self.assertIs(app_lifecycle_interface.DATA_DIR, main.DATA_DIR)

    def test_application_support_modules_are_reexported_by_main(self):
        self.assertIs(main.DEFAULT_CONFIG, app_configuration.DEFAULT_CONFIG)
        self.assertIs(main.user_data_dir, app_configuration.user_data_dir)
        self.assertIs(main.read_attachment, app_helpers.read_attachment)
        self.assertIs(main.prepare_source_workspace, app_helpers.prepare_source_workspace)
        self.assertIs(main.main, app_startup.main)

    def test_feature_mixin_inheritance_order_is_explicit_and_stable(self):
        expected_bases = (
            app_initialization_interface.ApplicationInitializationMixin,
            ui_theme_interface.UIThemeMixin,
            ui_pages_interface.UIPageMixin,
            chat_interface.ChatInterfaceMixin,
            research_interface.ResearchInterfaceMixin,
            cloud_interface.CloudInterfaceMixin,
            settings_interface.SettingsInterfaceMixin,
            backup_interface.BackupInterfaceMixin,
            voice_interface.VoiceInterfaceMixin,
            memory_interface.MemoryInterfaceMixin,
            plugin_interface.PluginInterfaceMixin,
            self_improvement_interface.SelfImprovementInterfaceMixin,
            update_interface.UpdateInterfaceMixin,
            model_settings_interface.ModelSettingsMixin,
            app_lifecycle_interface.AppLifecycleMixin,
        )
        self.assertEqual(main.ISHApp.__bases__, expected_bases)
        self.assertEqual(len(main.ISHApp.__mro__), len(set(main.ISHApp.__mro__)))

    def test_runtime_binds_only_globals_referenced_by_each_feature_module(self):
        module = types.ModuleType("contract_test_feature")
        exec("def read_value(): return REQUIRED_VALUE", module.__dict__)
        report = app_runtime.bind_main_globals(
            {"REQUIRED_VALUE": 42, "UNUSED_VALUE": "must not leak"},
            module,
        )
        self.assertEqual(module.read_value(), 42)
        self.assertNotIn("UNUSED_VALUE", module.__dict__)
        self.assertEqual(report[module.__name__]["required"], ("REQUIRED_VALUE",))
        self.assertEqual(report[module.__name__]["bound"], ("REQUIRED_VALUE",))
        self.assertEqual(report[module.__name__]["missing"], ())

    def test_runtime_rejects_missing_feature_dependency_with_actionable_error(self):
        module = types.ModuleType("broken_contract_test_feature")
        exec("def run(): return MISSING_FEATURE_SERVICE", module.__dict__)
        with self.assertRaises(app_runtime.FeatureModuleDependencyError) as raised:
            app_runtime.bind_main_globals({}, module)
        self.assertEqual(raised.exception.module_name, module.__name__)
        self.assertEqual(raised.exception.missing, ("MISSING_FEATURE_SERVICE",))
        self.assertIn("MISSING_FEATURE_SERVICE", str(raised.exception))

    def test_all_production_feature_dependencies_are_reported_and_bound(self):
        report = main._FEATURE_MODULE_BINDING_REPORT
        modules = (
            app_configuration, app_helpers, app_initialization_interface,
            app_lifecycle_interface, app_startup, backup_interface,
            chat_interface, cloud_interface, memory_interface,
            model_settings_interface, plugin_interface, research_interface,
            self_improvement_interface, settings_interface,
            ui_pages_interface, ui_theme_interface, update_interface,
            voice_interface,
        )
        self.assertEqual(set(report), {module.__name__ for module in modules})
        for module in modules:
            with self.subTest(module=module.__name__):
                entry = report[module.__name__]
                audit = app_runtime.inspect_feature_module_dependencies(vars(main), module)
                self.assertEqual(audit["missing"], ())
                self.assertEqual(audit["required"], ())
                expected = ("ISHApp", "_NATIVE_CRASH_LOG_HANDLE") if module is app_startup else ()
                self.assertEqual(entry["bound"], expected)
                self.assertEqual(entry["missing"], ())
                self.assertEqual(entry["required"], entry["bound"])
                self.assertTrue(set(entry["bound"]).issubset(vars(main)))

        total_bound = sum(len(item["bound"]) for item in report.values())
        self.assertLess(total_bound, len(vars(main)) * len(modules))

    def test_runtime_audit_finds_globals_in_nested_functions_and_comprehensions(self):
        module = types.ModuleType("nested_contract_test_feature")
        source = "\n".join((
            "class Feature:",
            "    def read(self):",
            "        def nested():",
            "            return NESTED_REQUIRED_VALUE",
            "        return [nested() for _ in range(1)]",
        ))
        exec(source, module.__dict__)
        report = app_runtime.inspect_feature_module_dependencies(
            {"NESTED_REQUIRED_VALUE": 7},
            module,
        )
        self.assertEqual(report["required"], ("NESTED_REQUIRED_VALUE",))
        self.assertEqual(report["missing"], ())
        app_runtime.bind_main_globals({"NESTED_REQUIRED_VALUE": 7}, module)
        self.assertEqual(module.Feature().read(), [7])

    @unittest.skipIf(getattr(sys, "frozen", False), "Requires Python CLI")
    def test_feature_modules_can_be_imported_without_importing_main(self):
        module_names = (
            "app_initialization_interface", "app_lifecycle_interface",
            "backup_interface", "chat_interface", "cloud_interface",
            "memory_interface", "model_settings_interface", "plugin_interface",
            "research_interface", "self_improvement_interface",
            "settings_interface", "ui_pages_interface", "ui_theme_interface",
            "update_interface", "voice_interface",
        )
        script = (
            "import importlib; "
            + "; ".join(f"importlib.import_module({name!r})" for name in module_names)
        )
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(Path(main.__file__).resolve().parent),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_custom_checkbox_is_reexported_from_main(self):
        self.assertIs(main.PurpleCheckbox, ui_components.PurpleCheckbox)

    def test_rounded_card_geometry_stays_inside_canvas_bounds(self):
        points = ui_components.RoundedCard._rounded_points(120, 80, 12)
        self.assertTrue(points)
        self.assertEqual(len(points) % 2, 0)
        self.assertGreaterEqual(min(points[0::2]), 0)
        self.assertGreaterEqual(min(points[1::2]), 0)
        self.assertLessEqual(max(points[0::2]), 120)
        self.assertLessEqual(max(points[1::2]), 80)

    def test_mousewheel_over_chat_text_scrolls_text_not_rounded_card_canvas(self):
        class FakeRoot:
            def __init__(self, widget):
                self.widget = widget
            def winfo_containing(self, _x, _y):
                return self.widget

        class FakeCanvas:
            def __init__(self, master=None):
                self.master = master
                self.scrolls = []
            def yview_scroll(self, steps, units):
                self.scrolls.append((steps, units))

        class FakeText:
            def __init__(self, master=None):
                self.master = master
                self.scrolls = []
            def yview_scroll(self, steps, units):
                self.scrolls.append((steps, units))

        class FakeListbox:
            pass

        class FakeTreeview:
            pass

        card = types.SimpleNamespace(content=object())
        card_canvas = FakeCanvas(card)
        card.canvas = card_canvas
        text = FakeText(card_canvas)
        app = object.__new__(chat_interface.ChatInterfaceMixin)
        app.root = FakeRoot(text)
        event = types.SimpleNamespace(x_root=10, y_root=10, delta=-120, num=0)
        with unittest.mock.patch.object(chat_interface.tk, "Canvas", FakeCanvas), \
             unittest.mock.patch.object(chat_interface.tk, "Text", FakeText), \
             unittest.mock.patch.object(chat_interface.tk, "Listbox", FakeListbox), \
             unittest.mock.patch.object(chat_interface.ttk, "Treeview", FakeTreeview):
            result = app._on_global_mousewheel(event)
        self.assertEqual(result, "break")
        self.assertEqual(text.scrolls, [(1, "units")])
        self.assertEqual(card_canvas.scrolls, [])

    def test_mousewheel_over_recent_dialogs_scrolls_the_list_canvas(self):
        canvas = unittest.mock.Mock(spec=ui_components.ScrollCanvas)
        canvas.scroll_wheel.return_value = "break"
        card = types.SimpleNamespace(master=canvas)
        app = object.__new__(chat_interface.ChatInterfaceMixin)
        app.root = unittest.mock.Mock()
        app.root.winfo_containing.return_value = card
        event = types.SimpleNamespace(x_root=10, y_root=10, delta=120, num=0)
        self.assertEqual(app._on_global_mousewheel(event), "break")
        canvas.scroll_wheel.assert_called_once_with(event)

    def test_clipboard_menu_keeps_field_commands_and_pointer_position(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        self.addCleanup(root.destroy)
        app = main.ISHApp.__new__(main.ISHApp)
        app._form_entry(root, "Модель", tk.StringVar(master=root))
        entry = next(child for child in root.winfo_children() if isinstance(child, ttk.Entry))
        prompt, preview = tk.Text(root, height=2), tk.Text(root, height=2, state="disabled")
        for field in (prompt, preview):
            field.pack()
            app._install_text_clipboard_menu(field, readonly=field is preview)
        root.update()
        for field in (entry, prompt, preview):
            with self.subTest(field=str(field)):
                menu = field._moya_clipboard_menu
                labels = [menu.entrycget(i, "label") for i in range(menu.index("end") + 1)
                          if menu.type(i) == "command"]
                expected = ["Копировать", "Выделить всё"] if field is preview else [
                    "Вырезать", "Копировать", "Вставить", "Выделить всё",
                ]
                self.assertEqual(labels, expected)
                with (
                    unittest.mock.patch.object(menu, "tk_popup") as popup,
                    unittest.mock.patch.object(menu, "grab_release") as release,
                    unittest.mock.patch.object(field, "focus_set") as focus,
                ):
                    field.event_generate("<Button-3>", x=5, y=8)
                    focus.assert_called_once_with()
                    popup.assert_called_once_with(field.winfo_rootx() + 5, field.winfo_rooty() + 8)
                    release.assert_called_once_with()

    def test_clipboard_menu_releases_grab_if_popup_fails(self):
        field, menu = unittest.mock.Mock(), unittest.mock.Mock()
        ui_components.bind_clipboard_menu(field, menu)
        show = field.bind.call_args.args[1]
        event = types.SimpleNamespace(widget=field, x_root=17, y_root=25)
        menu.tk_popup.side_effect = tk.TclError("menu unavailable")
        with self.assertRaises(tk.TclError):
            show(event)
        menu.grab_release.assert_called_once_with()

    def test_rollback_warning_fits_scaled_dialog_and_scrolls_to_end_of_long_paths(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        self.addCleanup(root.destroy)
        self.addCleanup(root.tk.call, "tk", "scaling", root.tk.call("tk", "scaling"))
        root.update()
        title = "Обновление отменено — восстановлена предыдущая версия"
        reason = "Новая версия завершилась до подтверждения (код -1073741819)."

        def widgets(parent):
            for child in parent.winfo_children():
                yield child
                yield from widgets(child)

        def inspect_dialog(dialog):
            dialog.update()
            controls = list(widgets(dialog))
            heading = next(w for w in controls if isinstance(w, tk.Label) and w.cget("text") == title)
            button = next(w for w in controls if isinstance(w, tk.Button))
            body = next(w for w in controls if isinstance(w, tk.Text))
            self.assertLessEqual(dialog.winfo_width(), width)
            self.assertLessEqual(dialog.winfo_height(), height)
            for control in (heading, button, body):
                self.assertTrue(control.winfo_ismapped())
                self.assertGreater(control.winfo_height(), 1)
                self.assertLessEqual(control.winfo_reqwidth(), control.winfo_width())
                self.assertLessEqual(control.winfo_rootx() + control.winfo_width(),
                                     dialog.winfo_rootx() + dialog.winfo_width())
            self.assertLessEqual(heading.winfo_reqheight(), heading.winfo_height())
            self.assertLessEqual(button.winfo_reqheight(), button.winfo_height())
            self.assertLessEqual(body.winfo_rooty() + body.winfo_height(), button.winfo_rooty())
            self.assertEqual(body.get("1.0", "end-1c"), message)
            self.assertEqual(str(body.cget("state")), "disabled")
            self.assertEqual(str(body.cget("wrap")), "word")
            # A fallback font may also make the ordinary receipt taller than 12 rows.
            if long_path or body.bbox("end-2c") is None:
                scrollbar = next(w for w in controls if isinstance(w, tk.Scrollbar))
                self.assertTrue(scrollbar.winfo_ismapped())
                self.assertGreater(scrollbar.winfo_width(), 1)
                self.assertLess(body.yview()[1], 1)
                body.see("end-2c")
                dialog.update()
            self.assertIsNotNone(body.bbox("end-2c"))
            self.assertEqual(button.cget("text"), "Понятно")
            button.invoke()

        for width, height, scale, long_path in (
            (1280, 900, 1.33, False), (1280, 900, 2.0, False),
            (460, 520, 1.67, True), (1280, 900, 1.33, True),
        ):
            with self.subTest(width=width, scale=scale, long_path=long_path):
                root.tk.call("tk", "scaling", scale)
                folder = ("длинное_имя_папки" * 45) if long_path else "Пользователь"
                message = (
                    "Новая версия не прошла проверку. Предыдущая версия восстановлена.\n\n"
                    f"Причина: {reason}\n\nЖурнал установки:\n"
                    rf"C:\Users\{folder}\AppData\Roaming\ISH\update.log"
                )
                with (
                    unittest.mock.patch.object(tk.Toplevel, "winfo_screenwidth", return_value=width),
                    unittest.mock.patch.object(tk.Toplevel, "winfo_screenheight", return_value=height),
                    unittest.mock.patch.object(root, "wait_window", side_effect=inspect_dialog),
                ):
                    self.assertEqual(ui_dialogs.messagebox.showwarning(title, message, parent=root), "ok")

    def test_rollback_receipt_preserves_reason_and_available_log_paths(self):
        import tempfile

        reason = "Новая версия завершилась до подтверждения запуска.\nКод завершения -1073741819 (0xC0000005)."
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            root = unittest.mock.Mock()
            receipt = folder / "update_confirmation.json"
            for with_crash_log in (False, True):
                if with_crash_log:
                    (folder / "startup_crash.log").touch()
                app_helpers.atomic_json_save(receipt, {"confirmed": False, "message": reason})
                with (
                    unittest.mock.patch.object(app_startup, "DATA_DIR", folder),
                    unittest.mock.patch.object(app_startup, "get_temp_directory", return_value=folder),
                    unittest.mock.patch.object(app_startup.messagebox, "showwarning") as warn,
                    unittest.mock.patch.object(sys, "argv", ["ISH.exe"]),
                    unittest.mock.patch.dict(app_startup.os.environ, {"MOYA_UPDATE_RECEIPT": ""}),
                ):
                    app_startup._handle_update_confirmation_args(root)
                    root.after.call_args.args[1]()
                    title, text = warn.call_args.args
                    self.assertEqual(title, "Обновление отменено")
                    self.assertIn("Предыдущая версия восстановлена", text)
                    self.assertIn(reason, text)
                    self.assertIn(str(folder / "update.log"), text)
                    self.assertEqual(str(folder / "startup_crash.log") in text, with_crash_log)
                    self.assertFalse(receipt.exists())

    def test_dialog_buttons_and_window_close_return_the_right_value(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        self.addCleanup(root.destroy)
        root.update()

        def buttons(widget):
            for child in widget.winfo_children():
                if isinstance(child, tk.Button):
                    yield child
                else:
                    yield from buttons(child)

        def respond(dialog):
            if choice is None:
                dialog.tk.call(dialog.protocol("WM_DELETE_WINDOW"))
            else:
                next(btn for btn in buttons(dialog) if btn.cget("text") == choice).invoke()
            self.assertFalse(dialog.winfo_exists())
            self.assertIsNone(root.grab_current())

        with unittest.mock.patch.object(root, "wait_window", side_effect=respond):
            for choice, expected in (("Да", True), ("Нет", False), (None, None)):
                self.assertIs(ui_dialogs.messagebox.askyesnocancel("ИШ", "Продолжить?", parent=root), expected)
            for choice, expected in (("Сохранить", "текст"), ("Отмена", None), (None, None)):
                value = ui_dialogs.simpledialog.askstring("ИШ", "Название", initialvalue="текст", parent=root)
                self.assertEqual(value, expected)

    def test_dialog_still_closes_if_releasing_the_grab_fails(self):
        dialog = unittest.mock.Mock()
        dialog.grab_release.side_effect = tk.TclError("grab already released")
        result = {}
        ui_dialogs._close_modal(dialog, result, False)
        self.assertIs(result["value"], False)
        dialog.destroy.assert_called_once_with()

    def test_update_window_keeps_original_import_and_close_behavior(self):
        from update_window import UpdateWindow
        self.assertIs(update_interface.UpdateWindow, UpdateWindow)
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        self.addCleanup(root.destroy)
        app = main.ISHApp.__new__(main.ISHApp)
        app.root, app._update_window = root, None
        window = app._get_update_window()
        window.display("ИШ", "Загрузка", busy=True)
        window.progress("download", 1, 4)
        self.assertEqual(float(window.bar.cget("value")), 25)
        window.close()
        self.assertEqual(window.window.state(), "withdrawn")
        self.assertIs(app._get_update_window(), window)
        install = unittest.mock.Mock()
        window.display("ИШ", "Готово", action="Установить", command=install)
        window.primary.invoke()
        install.assert_called_once_with()
        window.close()
        self.assertFalse(window.window.winfo_exists())
        self.assertIsNone(app._update_window)

    def test_workshop_has_one_task_field_and_separate_readonly_results(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        self.addCleanup(root.destroy)
        root.geometry("780x600")
        app = main.ISHApp.__new__(main.ISHApp)
        app.root = root
        app.pages = {"workshop": ttk.Frame(root)}
        app.pages["workshop"].pack(fill="both", expand=True)
        app._section_cards, app.purple_checkboxes = [], []
        app.config = dict(app_configuration.DEFAULT_CONFIG)
        app.colors = app._palette_for_name("Тёмная")
        app.font_family = "Segoe UI"
        app._refresh_skill_list = unittest.mock.Mock()
        with unittest.mock.patch("ui_pages_interface.AutonomyController"):
            app._build_workshop_page()
        root.update()

        def visible_fields(parent):
            for child in parent.winfo_children():
                if child.winfo_ismapped():
                    if isinstance(child, (tk.Text, tk.Entry, ttk.Entry)) and str(child.cget("state")) == "normal":
                        yield child
                    yield from visible_fields(child)

        self.assertEqual(list(visible_fields(root)), [app.improve_prompt_box])
        self.assertEqual(app.improve_prompt_box.get("1.0", "end-1c"), "")
        self.assertEqual(app.improve_file_mode.get(), "Авто")
        self.assertFalse(app.improve_target_var.get())
        app._assign_workshop_task("update_interface.py", "Проверь совместимость с main.py")
        for tab in ("analysis", "changes"):
            app.workshop_buttons[tab].invoke()
            root.update()
            self.assertFalse(list(visible_fields(root)))
        self.assertFalse(app.patch_preview.winfo_ismapped())
        app._set_patch_preview("diff", "update_interface.py")
        root.update()
        self.assertTrue(app.patch_preview.winfo_ismapped())
        self.assertEqual(str(app.patch_preview.cget("state")), "disabled")
        app.patch_edit.set(True)
        app._toggle_patch_editor()
        self.assertEqual(list(visible_fields(root)), [app.patch_preview])
        app.workshop_buttons["task"].invoke()
        root.update()
        self.assertEqual(app.improve_target_var.get(), "update_interface.py")
        self.assertIn("main.py", app.improve_prompt_box.get("1.0", "end"))
        app.improve_file_mode.set("main.py")
        app._file_mode_changed()
        self.assertEqual(app.improve_target_var.get(), "main.py")

    def test_tab_groups_remember_edits_and_scroll_independently(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        self.addCleanup(root.destroy)
        root.geometry("770x460")
        app = main.ISHApp.__new__(main.ISHApp)
        app.root = root
        app.pages = {"settings": ttk.Frame(root)}
        app.pages["settings"].pack(fill="both", expand=True)
        app._section_cards = []
        app.config = dict(app_configuration.DEFAULT_CONFIG)
        app.colors = app._palette_for_name("Тёмная")
        app.font_family = "Segoe UI"
        app.purple_checkboxes = []
        app._backup_directory = lambda: Path.cwd()
        app._monitor_resources = lambda: None
        app.google_drive_session_ready = app.cloud_session_ready = False
        app.api_key = ""
        app._build_settings_page()
        root.update()
        self.assertEqual(set(app.settings_tabs), {"profile", "models", "ollama", "cloud", "resources", "appearance"})
        app.name_var.set("Новый профиль")
        app.ollama_model_var.set("local-test")
        for tab in app.settings_tabs:
            app.settings_nav_buttons[tab].invoke()
            root.update()
            self.assertEqual([k for k, host in app.settings_tabs.items() if host.winfo_viewable()], [tab])
            if tab == "ollama":
                canvas = app.settings_canvases[tab]
                canvas.yview_moveto(0.25)
                root.update()
                position = canvas.yview()[0]
                self.assertGreater(position, 0)
            if tab == "cloud":
                for index, key in enumerate(("drive", "supabase", "backups")):
                    app.cloud_tabs.select(index)
                    root.update()
                    self.assertTrue(app.settings_canvases[key].winfo_viewable())
                app.cloud_email_var.set("user@example.test")
        app.settings_nav_buttons["ollama"].invoke()
        root.update()
        self.assertAlmostEqual(canvas.yview()[0], position, places=2)
        self.assertEqual(app.name_var.get(), "Новый профиль")
        self.assertEqual(app.ollama_model_var.get(), "local-test")
        self.assertEqual(app.cloud_email_var.get(), "user@example.test")
        self.assertNotEqual(app.config["ollama_model"], "local-test")
        self.assertEqual(app.cloud_tabs.index("current"), 2)

    def test_touchpad_fraction_is_accumulated_per_text_target(self):
        event = types.SimpleNamespace(delta=-30, num="??")
        first, second = types.SimpleNamespace(), types.SimpleNamespace()
        self.assertEqual([ui_components.wheel_steps(event, first) for _ in range(3)], [0, 0, 0])
        self.assertEqual(ui_components.wheel_steps(event, second), 0)
        self.assertEqual(ui_components.wheel_steps(event, first), 1)
        event.delta = 120
        self.assertEqual(ui_components.wheel_steps(event, second), -1)

    def test_wheel_burst_batches_one_move_and_does_not_change_combo(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        self.addCleanup(root.destroy)
        root.geometry("400x250")
        canvas = ui_components.ScrollCanvas(root, highlightthickness=0)
        canvas.pack(fill="both", expand=True)
        body = ttk.Frame(canvas, width=350, height=1800)
        canvas.create_window((0, 0), window=body, anchor="nw")
        body.bind("<Configure>", canvas.sync_region)
        selector = ttk.Combobox(body, state="readonly", values=("one", "two"))
        selector.current(0)
        selector.place(x=20, y=20)
        canvas.protect_controls()
        root.update()
        self.assertEqual(canvas.yview()[0], 0)
        with unittest.mock.patch.object(canvas, "after", return_value="queued") as after, \
                unittest.mock.patch.object(canvas, "yview_moveto", wraps=canvas.yview_moveto) as move:
            for _ in range(4):
                selector.event_generate("<MouseWheel>", delta=-30)
            self.assertEqual(selector.current(), 0)
            after.assert_called_once()
            canvas._flush_wheel()
            move.assert_called_once()
        root.update()
        self.assertAlmostEqual(canvas.yview()[0] * body.winfo_height(), canvas._pixels_per_notch, delta=1)
        event = types.SimpleNamespace(num=5, delta=0)
        canvas.scroll_wheel(event)
        canvas.pack_forget()
        root.update()
        self.assertIsNone(canvas._wheel_timer)
        self.assertEqual(canvas._pending_pixels, 0)

    def test_redesigned_palette_has_distinct_chat_surfaces_and_clear_accent(self):
        dark = ui_theme_interface.UIThemeMixin._palette_for_name("Тёмная")
        light = ui_theme_interface.UIThemeMixin._palette_for_name("Светлая")
        self.assertIn("user_bubble", dark)
        self.assertIn("assistant_bubble", dark)
        self.assertNotEqual(dark["user_bubble"], dark["assistant_bubble"])
        self.assertNotEqual(dark["accent"], dark["sidebar"])
        self.assertNotEqual(light["accent"], light["sidebar"])

    def test_redesigned_workspace_uses_product_brand_and_fixed_composer_row(self):
        source = Path(ui_pages_interface.__file__).read_text(encoding="utf-8")
        self.assertIn('text="ISH"', source)
        self.assertIn('text="ISH / ДИАЛОГИ"', source)
        self.assertIn('brand_text, text="ISH"', source)
        self.assertIn('page.rowconfigure(2, weight=0)', source)
        self.assertIn('text="НОВЫЙ ЗАПРОС"', source)

    def test_chat_messages_receive_separate_bubble_backgrounds(self):
        source = Path(ui_theme_interface.__file__).read_text(encoding="utf-8")
        self.assertIn('background=colors["user_bubble"]', source)
        self.assertIn('background=colors["assistant_bubble"]', source)

    def test_all_workspace_surfaces_follow_the_active_ish_theme(self):
        pages = Path(ui_pages_interface.__file__).read_text(encoding="utf-8")
        theme = Path(ui_theme_interface.__file__).read_text(encoding="utf-8")
        avatar = Path(main.__file__).resolve().parent.joinpath("avatar_widget.py").read_text(encoding="utf-8")
        self.assertIn('bg=self.colors["topbar"]', pages)
        self.assertIn('self.topbar.configure(bg=colors["topbar"])', theme)
        self.assertIn('"research_page_canvas"', theme)
        self.assertIn('"Treeview.Heading"', theme)
        self.assertNotIn('bg="#171326"', pages)
        self.assertIn('palette=self.colors', Path(voice_interface.__file__).read_text(encoding="utf-8"))
        self.assertIn("def set_theme(self, palette", avatar)
        self.assertIn('text=f"ISH · {self.name}"', avatar)

    def test_long_text_and_lists_have_independent_scrollbars(self):
        pages = Path(ui_pages_interface.__file__).read_text(encoding="utf-8")
        self.assertIn("self.instructions_scrollbar = instructions_scroll", pages)
        self.assertIn("self.input_scrollbar = input_scroll", pages)
        self.assertIn("research_topics_scroll", pages)
        self.assertIn("research_preview_scroll", pages)
        self.assertIn("skill_scroll", pages)
        self.assertIn("improvement_list_scroll", pages)
        self.assertIn("self._bind_nested_text_scrolling(self.instructions_box, canvas)", pages)
        self.assertIn("self._bind_nested_text_scrolling(self.research_list, canvas)", pages)
        backup = Path(backup_interface.__file__).read_text(encoding="utf-8")
        theme = Path(ui_theme_interface.__file__).read_text(encoding="utf-8")
        self.assertIn("cloud_list_scroll", backup)
        self.assertIn("supabase_list_scroll", backup)
        self.assertIn('"cloud_backup_listbox"', theme)
        self.assertIn('"supabase_backup_listbox"', theme)


    def test_full_workspace_redesign_uses_modern_sections_and_settings_navigation(self):
        components = Path(ui_components.__file__).read_text(encoding="utf-8")
        pages = Path(ui_pages_interface.__file__).read_text(encoding="utf-8")
        theme = Path(ui_theme_interface.__file__).read_text(encoding="utf-8")
        self.assertIn("class ModernSection(tk.Frame)", components)
        self.assertIn("from ui_components import ModernSection, RoundedCard", pages)
        self.assertIn("def _make_section(", pages)
        self.assertNotIn("ttk.LabelFrame(", pages)
        self.assertIn("def _jump_settings_to(", pages)
        self.assertIn("self.settings_nav_buttons", pages)
        self.assertIn('"Резервные копии"', pages)
        self.assertIn("section.set_palette(colors)", theme)
        self.assertIn('"SectionNav.Active.TButton"', theme)

    def test_modern_section_never_mixes_child_geometry_managers(self):
        components = Path(ui_components.__file__).read_text(encoding="utf-8")
        modern_section = components.split("class ModernSection(tk.Frame):", 1)[1].split(
            "class PurpleCheckbox(tk.Frame):", 1
        )[0]
        self.assertIn("self.accent_mark.place(", modern_section)
        self.assertIn("self.title_label.place(", modern_section)
        self.assertIn("pady=self._content_padding + 20", modern_section)
        self.assertNotIn("tk.Canvas(", modern_section)
        self.assertNotIn("self.tk.call(", modern_section)
        self.assertNotIn(".pack(", modern_section)
        self.assertNotIn(".grid(", modern_section)
        self.assertIn("either pack()", modern_section)
        self.assertIn("or grid()", modern_section)

    def test_packaged_ui_smoke_test_is_available_from_exe_entrypoint(self):
        source = Path(main.__file__).read_text(encoding="utf-8")
        self.assertIn('sys.argv[1] == "--self-test-ui"', source)
        self.assertIn("_packaged_ui_smoke_test()", source)
        self.assertIn("grid_section.grid(", source)
        self.assertIn("pack_section.pack(", source)

    def test_packaged_startup_smoke_test_exercises_full_application(self):
        source = Path(main.__file__).read_text(encoding="utf-8")
        self.assertIn('sys.argv[1] == "--self-test-startup"', source)
        self.assertIn("_packaged_startup_smoke_test()", source)
        self.assertIn("app = ISHApp(root)", source)
        self.assertIn("root.mainloop()", source)

    def test_update_handshake_logs_whether_parent_environment_was_received(self):
        source = Path(app_startup.__file__).read_text(encoding="utf-8")
        self.assertIn("checking update confirmation arguments and environment", source)
        self.assertIn("update confirmation environment received", source)
        self.assertIn("update confirmation environment is missing", source)

    def test_windows_titlebar_apis_use_pointer_sized_signatures(self):
        source = Path(ui_theme_interface.__file__).read_text(encoding="utf-8")
        self.assertIn("user32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]", source)
        self.assertIn("user32.GetAncestor.restype = ctypes.c_void_p", source)
        self.assertIn("dwmapi.DwmSetWindowAttribute.argtypes", source)
        self.assertIn("dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long", source)
        self.assertIn("target_hwnd = ctypes.c_void_p(int(target.winfo_id()))", source)

    def test_ish_dialog_service_and_global_window_theming_cover_all_dialogs(self):
        main_source = Path(main.__file__).resolve().read_text(encoding="utf-8")
        dialogs = Path(ui_dialogs.__file__).read_text(encoding="utf-8")
        theme = Path(ui_theme_interface.__file__).read_text(encoding="utf-8")
        self.assertIn("from ui_dialogs import messagebox, simpledialog", main_source)
        self.assertNotIn("from tkinter import filedialog, messagebox, simpledialog, ttk", main_source)
        self.assertIsInstance(main.messagebox, ui_dialogs.ThemedMessageBox)
        self.assertIsInstance(main.simpledialog, ui_dialogs.ThemedSimpleDialog)
        self.assertIn("def _run_message_dialog", dialogs)
        self.assertIn("def _run_input_dialog", dialogs)
        self.assertIn('message_text.count("\\n")', dialogs)
        self.assertIn("def _apply_theme_to_open_windows(", theme)
        self.assertIn("def _apply_classic_widget_theme(", theme)
        self.assertIn('"Toplevel", "<Map>", self._schedule_theme_window_scan', theme)
        self.assertIn('"TProgressbar"', theme)
        self.assertIn('"TSpinbox"', theme)
        self.assertIn('"Treeview.Heading"', theme)

    def test_all_app_owned_toplevels_are_in_audited_theme_paths(self):
        root = Path(main.__file__).resolve().parent
        owners = {
            path.name for path in root.glob("*.py")
            if "tk.Toplevel(" in path.read_text(encoding="utf-8")
        }
        self.assertEqual(
            owners,
            {"attachments.py", "avatar_widget.py", "backup_interface.py", "chat_tools.py", "project_review_ui.py", "ui_dialogs.py", "update_interface.py", "update_window.py"},
        )
        theme = Path(ui_theme_interface.__file__).read_text(encoding="utf-8")
        self.assertIn("def _apply_theme_to_open_windows(", theme)
        self.assertIn("def _apply_classic_widget_theme(", theme)
        self.assertIn('elif widget_class == "Scrollbar":', theme)
        self.assertIn('self.style.map("TCheckbutton"', theme)
        self.assertIn('self.style.map("TRadiobutton"', theme)

    def test_dark_and_light_themes_cover_chat_sidebar_avatar_and_controls(self):
        pages = Path(ui_pages_interface.__file__).read_text(encoding="utf-8")
        theme = Path(ui_theme_interface.__file__).read_text(encoding="utf-8")
        avatar = Path(main.__file__).resolve().parent.joinpath("avatar_widget.py").read_text(encoding="utf-8")
        for palette_name in ("Тёмная", "Светлая"):
            palette = ui_theme_interface.UIThemeMixin._palette_for_name(palette_name)
            for key in ("bg", "sidebar", "surface", "panel", "input", "text", "muted", "accent", "select", "border"):
                self.assertIn(key, palette)
        self.assertIn('tags=("sidebar_brand_mark",)', pages)
        self.assertIn('tags=("sidebar_brand_icon",)', pages)
        self.assertIn('itemconfigure("sidebar_brand_mark"', theme)
        self.assertIn('itemconfigure("sidebar_brand_icon"', theme)
        self.assertIn("self.chat_context.configure(", theme)
        self.assertIn("def set_theme(self, palette", avatar)

    def test_ui_audit_rejects_legacy_section_frames_and_direct_native_dialog_imports(self):
        root = Path(main.__file__).resolve().parent
        ui_sources = (
            "ui_pages_interface.py", "chat_interface.py", "backup_interface.py",
            "cloud_interface.py", "memory_interface.py", "model_settings_interface.py",
            "plugin_interface.py", "research_interface.py", "self_improvement_interface.py",
            "settings_interface.py", "update_interface.py", "update_window.py", "voice_interface.py",
        )
        for name in ui_sources:
            source = (root / name).read_text(encoding="utf-8")
            with self.subTest(module=name):
                self.assertNotIn("ttk.LabelFrame(", source)
                self.assertNotIn("from tkinter import messagebox", source)
                self.assertNotIn("from tkinter import simpledialog", source)
        version = (root / "version_info.txt").read_text(encoding="utf-8")
        self.assertIn("filevers=(4, 4, 5, 0)", version)
        self.assertIn("prodvers=(4, 4, 5, 0)", version)
        self.assertIn("APP_VERSION = \"4.4.5\"", (root / "app_configuration.py").read_text(encoding="utf-8"))

    def test_assistant_name_fallbacks_use_ish(self):
        settings = Path(settings_interface.__file__).read_text(encoding="utf-8")
        voice = Path(voice_interface.__file__).read_text(encoding="utf-8")
        self.assertIn('"assistant_name": self.name_var.get().strip() or "ISH"', settings)
        self.assertIn('self.config.get("assistant_name", "ISH")', voice)

    def test_rounded_card_reuses_canvas_shape_instead_of_recreating_it(self):
        class FakeCanvas:
            def __init__(self):
                self.width = 120
                self.height = 72
                self.created = 0
                self.coords_calls = 0
                self.config_calls = 0
            def winfo_width(self):
                return self.width
            def winfo_height(self):
                return self.height
            def create_polygon(self, *points, **kwargs):
                self.created += 1
                return 41
            def coords(self, item, *points):
                self.coords_calls += 1
            def itemconfigure(self, item, **kwargs):
                self.config_calls += 1
            def tag_lower(self, item):
                pass

        card = object.__new__(ui_components.RoundedCard)
        card.canvas = FakeCanvas()
        card._shape_item = None
        card._radius = 14
        card._fill = "#18243A"
        card._border = "#30415A"
        card.winfo_exists = lambda: True
        ui_components.RoundedCard._draw_card(card)
        card.canvas.width = 180
        ui_components.RoundedCard._draw_card(card)
        self.assertEqual(card.canvas.created, 1)
        self.assertEqual(card.canvas.coords_calls, 1)
        self.assertEqual(card.canvas.config_calls, 1)
        source = Path(ui_components.__file__).read_text(encoding="utf-8")
        self.assertIn("self._radius = max(4, min(int(radius), self._inset))", source)

    def test_page_navigation_switches_immediately_without_reloading_data(self):
        app = chat_interface.ChatInterfaceMixin()
        keys = ("chat", "workspace", "memory", "workshop", "research")
        app.pages = {key: unittest.mock.Mock() for key in keys}
        app.nav_buttons = {key: unittest.mock.Mock() for key in keys}
        app.root = unittest.mock.Mock()
        app.style = unittest.mock.Mock()
        app.config = {"ui_animations": True}
        app.workspace = unittest.mock.Mock()
        app._refresh_memory_list = unittest.mock.Mock()
        app._refresh_skill_list = unittest.mock.Mock()
        app._refresh_research_list = unittest.mock.Mock()

        for key in keys:
            app.show_page(key)
            app.show_page(key)
            self.assertEqual(app.active_page, key)
            app.pages[key].place.assert_called_once_with(x=0, y=0, relwidth=1, relheight=1)
            app.pages[key].tkraise.assert_called_once_with()
            app.nav_buttons[key].state.assert_called_once_with(["selected"])

        app.show_page("unknown")
        self.assertEqual(app.active_page, "research")
        for key in keys[:-1]:
            app.pages[key].place_forget.assert_called_once_with()
            app.nav_buttons[key].state.assert_called_with(["!selected"])
        app.pages["research"].place_forget.assert_not_called()
        app.workspace.refresh.assert_not_called()
        app._refresh_memory_list.assert_not_called()
        app._refresh_skill_list.assert_not_called()
        app._refresh_research_list.assert_not_called()
        app.root.after.assert_not_called()
        app.style.configure.assert_not_called()

    def test_ready_sandbox_does_not_offer_installation(self):
        app = unittest.mock.Mock(_database_restore_in_progress=False, windows_sandbox_install_busy=False)
        app.events = queue.Queue()
        app.events.put(("windows_sandbox_status", dict(supported=True, installed=True, ready=True)))
        chat_interface.ChatInterfaceMixin._process_events(app)
        self.assertIn("Windows Sandbox готова", app.windows_sandbox_status_var.set.call_args.args[0])
        app.sandbox_install_button.configure.assert_any_call(text="Проверить / восстановить Windows Sandbox")

    def test_section_titles_and_controls_fit_after_resizing(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        self.addCleanup(root.destroy)
        outer = ui_components.ModernSection(root, text="Голосовой помощник")
        outer.pack(fill="x")
        inner = ui_components.ModernSection(outer, text="Голоса озвучивания ответов")
        inner.pack(fill="x")
        inner.columnconfigure(0, weight=1)
        inner.title_label.configure(font=("TkDefaultFont", 18, "bold"))
        description = ttk.Label(inner, text="Выбери голос. " * 12, wraplength=720)
        description.grid(row=0, column=0, sticky="w")
        ui_components.fit_page_labels(inner)
        actions = ui_components.WrappingRow(inner)
        actions.grid(row=1, column=0, sticky="ew")
        buttons = [ttk.Button(actions, text=f"Button {i}", width=12) for i in range(4)]

        for width in (960, 320, 960):
            with self.subTest(width=width):
                root.geometry(f"{width}x700")
                # Windows sends Map/Configure through the native message loop.
                root.update()
                for section, first in ((outer, inner), (inner, description)):
                    title = section.title_label
                    geometry = (section.winfo_geometry(), title.winfo_geometry(), first.winfo_geometry())
                    self.assertTrue(title.winfo_ismapped() and first.winfo_ismapped(), geometry)
                    self.assertLess(title.winfo_rooty() + title.winfo_height(), first.winfo_rooty(), geometry)
                    self.assertGreaterEqual(title.winfo_height(), title.winfo_reqheight())
                self.assertGreaterEqual(description.winfo_width(), description.winfo_reqwidth())
                for button in buttons:
                    self.assertTrue(button.winfo_ismapped())
                    self.assertLessEqual(button.winfo_x() + button.winfo_reqwidth(), actions.winfo_width())
                wrapped = buttons[-1].winfo_y() > buttons[0].winfo_y()
                self.assertEqual(wrapped, width == 320)

    def test_modern_section_and_workspace_use_compact_spacing(self):
        components = Path(ui_components.__file__).read_text(encoding="utf-8")
        pages = Path(ui_pages_interface.__file__).read_text(encoding="utf-8")
        self.assertIn("pady=self._content_padding + 20", components)
        self.assertIn("self._content_padding = max(6, min(10, int(padding)))", components)
        self.assertIn("self.main_area = ttk.Frame(self.shell, padding=(12, 10)", pages)
        self.assertIn("padding=(2, 2, 6, 8)", pages)
        self.assertIn("radius=14, inset=9", pages)
        self.assertIn("self.page_host = ttk.Frame(self.main_area", pages)

    def test_modern_workspace_features_are_part_of_existing_mixins(self):
        self.assertIn("RoundedCard", chat_interface.__dict__)
        self.assertIn("RoundedCard", ui_pages_interface.__dict__)
        self.assertIn("ModernSection", ui_pages_interface.__dict__)
        self.assertIn("_apply_responsive_layout", ui_pages_interface.UIPageMixin.__dict__)
        self.assertIn("show_page", chat_interface.ChatInterfaceMixin.__dict__)

if __name__ == "__main__":
    unittest.main(verbosity=2)
