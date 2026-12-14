"""Discord project and editor tests. No network, bot account or real token required."""
import io
import json
import os
import sys
import tempfile
import threading
import tkinter as tk
import unittest
from pathlib import Path
from tkinter import ttk
from unittest.mock import Mock, patch

from discord_project import COMMANDS, DEFAULT_COMMANDS, BotProject, commands_text
from discord_runtime import BotRunner, child_env, dependencies
from discord_studio import DiscordStudio
from self_improvement_interface import SelfImprovementInterfaceMixin


class DiscordProjectTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()
        self.bot = BotProject.create(self.base, "Бот")
        self.log = []
        self.runner = BotRunner(self.bot, self.base / "env", self.log.append)

    def test_scaffold_is_valid_and_does_not_replace_a_project(self):
        self.assertEqual(self.bot.check("bot.py"), 2)
        self.assertIn("extensions/example.py", self.bot.files())
        self.assertEqual(self.bot.commands(), DEFAULT_COMMANDS)
        self.assertIn('os.environ["DISCORD_TOKEN"]', self.bot.read("bot.py"))
        self.assertIn('if os.getenv("ISH_DISCORD_SYNC") == "1"', self.bot.read("bot.py"))
        with self.assertRaises(FileExistsError):
            BotProject.create(self.base, "Бот")

    def test_only_local_text_files_are_editable(self):
        for path in ("../outside.py", "/root.py", ".env", "x/.git/file.py", "C:\\bad.py", "name.py:alt.py", "run.exe"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.bot.save(path, "x", None)
        hidden = self.bot.root / ".venv"
        hidden.mkdir()
        (hidden / "external.py").write_text("value=1")
        self.assertNotIn(".venv/external.py", self.bot.files())
        self.assertFalse((self.base / "outside.py").exists())

    def test_links_outside_the_project_are_not_followed(self):
        link = self.bot.root / "linked"
        try:
            link.symlink_to(self.base, target_is_directory=True)
        except OSError as exc:
            self.skipTest(str(exc))
        with self.assertRaises(ValueError):
            self.bot.save("linked/new.py", "x", None)

    def test_editor_preserves_encoding_line_endings_and_external_edits(self):
        path = self.bot.root / "config.py"
        path.write_bytes(b"\xef\xbb\xbfA = 1\r\n")
        original = self.bot.read("config.py")
        self.bot.save("config.py", "A = 2\n", original)
        self.assertEqual(path.read_bytes(), b"\xef\xbb\xbfA = 2\r\n")
        with self.assertRaises(ValueError):
            self.bot.save("config.py", "A = 3", original)
        with self.assertRaises(FileExistsError):
            self.bot.save("config.py", "A = 3", None)

    def test_check_does_not_execute_module_and_identifies_syntax_error(self):
        self.bot.save("extensions/games.py", "raise RuntimeError('not executed')", None)
        self.assertEqual(self.bot.check("bot.py"), 3)
        self.bot.save("bad.py", "def badly(:", None)
        with self.assertRaisesRegex(ValueError, "bad.py, строка 1"):
            self.bot.check("bot.py")

    def test_commands_validation_including_custom_extension_collision(self):
        command = dict(name="новая", description="Пример", reply="Привет, {user}")
        self.assertEqual(json.loads(commands_text([command])), [command])
        for bad in ([command] * 2, [dict(command, name="has space")], [dict(command, reply="")],
                    [dict(command, description="a" * 101)], [dict(command, reply="a" * 2001)], [{}]):
            with self.assertRaises(ValueError):
                commands_text(bad)
        self.bot.save(COMMANDS, commands_text([dict(command, name="квадрат")]), self.bot.read(COMMANDS))
        with self.assertRaisesRegex(ValueError, "квадрат"):
            self.bot.check("bot.py")

    def test_dependencies_are_previewable_and_reject_pip_options_and_urls(self):
        path = self.bot.root / "requirements.txt"
        self.assertEqual(dependencies(self.bot), ["discord.py==2.7.1"])
        path.write_text("discord.py>=2.6,<3\nrequests==2.32.5 # test")
        self.assertEqual(dependencies(self.bot), ["discord.py>=2.6,<3", "requests==2.32.5"])
        for bad in ("-r other.txt", "https://example.org/a.whl", "--index-url example", "a; echo"):
            path.write_text(bad)
            with self.assertRaises(ValueError):
                dependencies(self.bot)

    def test_token_only_in_child_environment_and_publication_is_explicit(self):
        self.runner.python = Path(sys.executable)
        with patch.dict(os.environ, DISCORD_TOKEN="parent", ISH_DISCORD_SYNC="1", API_KEY="private"):
            self.assertNotIn("API_KEY", child_env())
            self.assertNotIn("DISCORD_TOKEN", child_env())
            for publish in (False, True):
                with patch("discord_runtime.subprocess.Popen") as popen:
                    popen.return_value.stdout = io.StringIO("ready placeholder\n")
                    popen.return_value.wait.return_value = 0
                    self.runner.run("bot.py", "placeholder", "123456789012345678", publish)
                    env = popen.call_args.kwargs["env"]
                    self.assertEqual(env["DISCORD_TOKEN"], "placeholder")
                    self.assertEqual("ISH_DISCORD_SYNC" in env, publish)
                    self.assertNotIn("placeholder", str(popen.call_args.args[0]))
                    self.assertNotIn("placeholder", str(self.log))
                    self.assertIn("ready [скрыто]", self.log)
        self.assertIsNone(self.runner.process)

    def test_real_child_can_be_stopped_and_never_uses_discord(self):
        ready = threading.Event()
        self.bot.save("demo.py", "import time\nprint('READY', flush=True)\ntime.sleep(30)\n", None)
        self.runner.python = Path(sys.executable)
        self.runner.log = lambda line: ready.set() if line == "READY" else None
        thread = threading.Thread(target=self.runner.run, args=("demo.py", "placeholder"), daemon=True)
        thread.start()
        try:
            self.assertTrue(ready.wait(8))
        finally:
            self.runner.stop()
            thread.join(6)
        self.assertFalse(thread.is_alive())
        self.assertIsNone(self.runner.process)

    def test_invalid_inputs_and_cancellation_never_launch(self):
        self.runner.python = Path(sys.executable)
        with patch("discord_runtime.subprocess.Popen") as popen:
            with self.assertRaises(ValueError):
                self.runner.run("bot.py", "")
            with self.assertRaises(ValueError):
                self.runner.run("bot.py", "placeholder", "invalid", True)
            self.runner.stop()
            self.runner.run("bot.py", "placeholder")
            popen.assert_not_called()


class DiscordUITests(unittest.TestCase):
    def setUp(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        self.addCleanup(root.destroy)
        self.app = SelfImprovementInterfaceMixin()
        self.app.root = root
        self.app.config = {"ollama_url": "http://localhost:11434"}
        self.view = DiscordStudio(self.app, ttk.Frame(root))
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.view.load(BotProject.create(self.base, "Sample"))

    def test_new_extension_starts_with_a_loadable_setup_hook(self):
        with patch("discord_studio.simpledialog.askstring", return_value="extensions/games.py"):
            self.view.add_file()
        self.assertIn("async def setup(bot):", self.view.text())
        self.assertEqual(self.view.project.check("bot.py"), 3)

    def test_edit_and_remove_command_saves_without_discord(self):
        view = self.view
        with patch("discord_studio.simpledialog.askstring", side_effect=["/новая", "Ответ"]), \
                patch("discord_studio.text_dialog", return_value="Привет, {user}!"):
            view.edit_command(new=True)
        self.assertEqual(view.project.commands()[-1]["name"], "новая")
        with patch("discord_studio.messagebox.showinfo") as preview:
            view.preview_command()
            self.assertIn("Аня", preview.call_args.args[1])
        with patch("discord_studio.messagebox.askyesno", return_value=True):
            view.remove_command()
        self.assertEqual(view.project.commands(), DEFAULT_COMMANDS)

    def test_cancel_file_switch_and_clear_token_on_import(self):
        view = self.view
        view.editor.insert("end", "# changed")
        view.files.set("extensions/example.py")
        with patch("discord_studio.messagebox.askyesnocancel", return_value=None):
            view.switch_file()
        self.assertEqual(view.active, "bot.py")
        self.assertTrue(view.text().endswith("# changed"))
        view.token.insert(0, "placeholder")
        imported = self.base / "Existing"
        imported.mkdir()
        (imported / "main.py").write_text("print(1)")
        view.load(BotProject(imported))
        self.assertEqual(view.token.get(), "")
        self.assertEqual(view.entry.get(), "main.py")
        self.assertEqual(str(view.tabs.tab(view.commands, "state")), "disabled")
        self.assertEqual(list(imported.iterdir()), [imported / "main.py"])

    def test_ai_edits_are_reviewed_and_never_save_or_run_automatically(self):
        view = self.view
        path, before = view.active, view.text()
        with patch("discord_studio.text_dialog", return_value="yes") as preview:
            view._offer_edit(view.project, path, before, "# proposed\n", "")
            self.assertEqual(view.text(), "# proposed\n")
            self.assertEqual(view.project.read(path), before)
            view._offer_edit(view.project, path, before, "# stale\n", "")
            preview.assert_called_once()
        self.assertIsNone(view.runner)

    def test_offline_mode_blocks_both_network_actions(self):
        self.app.config["offline_mode"] = True
        self.view._launch = Mock()
        self.view.install()
        self.view.start()
        self.view._launch.assert_not_called()
