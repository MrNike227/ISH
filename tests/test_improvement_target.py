"""Automatic workshop routing, proposal scope and exact source ranges."""
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from improvement_target import TargetChoice, find_improvement_target
from project_review import review_project
from self_improvement import build_model_source_context
from self_improvement_interface import SelfImprovementInterfaceMixin


OLD_TASK = (
    "В update_interface.py около 821 строк и 8 локальных импортов. "
    "Выдели одну группу связанных операций в модуль с узким интерфейсом. "
    "Проверь совместимость для прямых потребителей (5)."
)


class WorkshopTargetTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        env = patch.dict(os.environ, MOYA_PROJECT_DIR=str(self.root))
        env.start()
        self.addCleanup(env.stop)
        self.write("main.py", "from update_interface import progress\nprogress()\n")
        self.write("update_interface.py", "def progress():\n    return 'Загрузка обновления'\n")

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def test_old_report_points_to_owner_even_when_consumer_is_named(self):
        choice = find_improvement_target(OLD_TASK + " Потребитель main.py.")
        self.assertEqual(choice.path, "update_interface.py")

    def test_definitions_and_widget_captions_beat_calls_and_smoke_checks(self):
        self.write("main.py", "assert button.cget('text') == 'Папка моделей Ollama'\nprogress()\n")
        self.write("ui.py", "raise RuntimeError('must never import')\nButton(text='Папка моделей Ollama')\n")
        self.assertEqual(find_improvement_target("Исправь progress()").path, "update_interface.py")
        self.assertEqual(find_improvement_target("Сдвинь кнопку «Папка моделей Ollama»").path, "ui.py")
        self.assertEqual(find_improvement_target("Проверить загрузку обновлений").path, "update_interface.py")

    def test_ambiguous_names_and_vague_requests_never_default_to_main(self):
        self.write("pkg/other.py", "def progress(): pass\n")
        self.write("second/other.py", "class Other: pass\n")
        for task in ("Исправь progress", "other.py", "Измени main.py и update_interface.py"):
            with self.subTest(task=task):
                choice = find_improvement_target(task)
                self.assertFalse(choice.path)
                self.assertEqual(len(choice.alternatives), 2)
        self.assertEqual(find_improvement_target(r"Измени pkg\other.py").path, "pkg/other.py")
        self.assertFalse(find_improvement_target("Улучши код").path)

    def test_module_name_beats_generic_literal_in_a_consumer(self):
        self.write("windows_sandbox.py", "def virtualization(): pass\n")
        self.write("main.py", "print('Windows Sandbox')\n")
        result = find_improvement_target("Исправь проверку виртуализации Windows Sandbox")
        self.assertEqual(result.path, "windows_sandbox.py")

    def test_missing_and_ineligible_files_do_not_trigger_fallback(self):
        self.write("updater_helper.py", "def progress(): pass\n")
        self.write("tests/test_progress.py", "def progress(): pass\n")
        for name in ("../main.py", "absent.py", "tests/test_progress.py", "updater_helper.py"):
            with self.subTest(name=name):
                self.assertFalse(find_improvement_target(f"Измени {name} progress").path)
        self.assertEqual(find_improvement_target("Измени progress()").path, "update_interface.py")

    def test_bounded_context_keeps_matching_statement_and_exact_range(self):
        imports = "".join(f"import package_{i}\n" for i in range(250))
        source = (imports + "def draw():\n" + "    prepare()\n" * 800
                  + "    Button(\n        text='Выбрать каталог',\n    )\n" + "    refresh()\n" * 800)
        context = build_model_source_context(source, "Измени кнопку Выбрать каталог", max_chars=2200)
        self.assertLessEqual(len(context), 2200)
        self.assertIn("text='Выбрать каталог'", context)
        begin, end = map(int, re.search(r"Часть функции draw, исходные строки (\d+)-(\d+)", context).groups())
        self.assertIn("".join(source.splitlines(True)[begin-1:end]), context)
        self.assertIn("    Button(\n        text='Выбрать каталог',\n    )", context)

    def test_new_architecture_task_names_a_real_method_and_stays_in_one_file(self):
        source = "class App:\n    def start(self):\n" + "        self.reload()\n" * 900
        self.write("setup_ui.py", source)
        report = review_project(self.root, inventory={})
        task = next(item["task"] for item in report["suggestions"] if item["path"] == "setup_ui.py")
        self.assertIn("App.start", task)
        self.assertIn("в этом же файле", task)
        self.assertEqual(find_improvement_target(task).path, "setup_ui.py")
        context = build_model_source_context(source, task, max_chars=11880)
        self.assertIn("self.reload()", context)
        self.assertLessEqual(len(context), 11880)

    def test_immediate_submit_waits_for_selection_and_targets_the_paired_test(self):
        (self.root / "tests").mkdir()
        app = SelfImprovementInterfaceMixin()
        app.busy = False
        app._updates_directory = lambda: self.root / "Updates"
        app.improve_file_mode = Mock()
        app.improve_file_mode.get.return_value = "Авто"
        app.improve_target_var = Mock()
        app.improve_target_var.get.return_value = "main.py"
        app.improve_target_var.set.side_effect = lambda value: setattr(app.improve_target_var.get, "return_value", value)
        app.improve_prompt_box = Mock()
        app.improve_prompt_box.get.return_value = OLD_TASK
        app.improve_target_hint, app.improve_dependency_var = Mock(), Mock()
        app.improve_status_var, app.patch_preview, app.events = Mock(), Mock(), Mock()
        app.root = Mock()
        app._current_model_call = Mock(side_effect=[
            json.dumps({"edits": [{"path": "update_interface.py",
                                    "old": "    return 'Загрузка обновления'", "new": "    return 'Готово'"}]}),
            json.dumps({"edits": [{"path": "tests/test_update_interface.py", "old": "",
                                    "new": "import update_interface\nassert update_interface.progress() == 'Готово'\n"}]}),
        ])
        with (patch("self_improvement_interface.threading.Thread") as thread,
              patch("self_improvement_interface.messagebox.showerror") as error):
            app.generate_improvement_patch()
            app._current_model_call.assert_not_called()
            app.root.after.call_args.args[1]()
            thread.call_args.kwargs["target"]()
            event, result = app.events.put.call_args.args[0]
            self.assertEqual(event, "improvement_target")
            app._target_found(*result)
            error.assert_not_called()
            thread.call_args.kwargs["target"]()
        event, (diff, path) = app.events.put.call_args.args[0]
        self.assertEqual(event, "patch_generated", diff)
        self.assertEqual(path, "update_interface.py")
        self.assertIn("+++ b/tests/test_update_interface.py", diff)
        self.assertNotIn("+++ b/main.py", diff)
        self.assertIn("Файл программы: update_interface.py", app._current_model_call.call_args_list[0].args[0][1]["content"])

    def test_late_search_result_does_not_override_new_text_or_manual_choice(self):
        app = SelfImprovementInterfaceMixin()
        app.improve_file_mode = Mock()
        app.improve_file_mode.get.return_value = "Авто"
        app.improve_prompt_box = Mock()
        app.improve_prompt_box.get.return_value = "Новая задача"
        app.improve_target_var = Mock()
        app._target_request = OLD_TASK
        app._generate_after_search = True
        app.generate_improvement_patch = Mock()
        app._target_found(OLD_TASK, TargetChoice("update_interface.py", ""))
        app.improve_prompt_box.get.return_value = OLD_TASK
        app.improve_file_mode.get.return_value = "main.py"
        app._target_found(OLD_TASK, TargetChoice("update_interface.py", ""))
        app.improve_target_var.set.assert_not_called()
        app.generate_improvement_patch.assert_not_called()
