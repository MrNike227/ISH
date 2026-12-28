"""Discord project and editor tests. No network, bot account or real token required."""
import gc
import io
import json
import os
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
from pathlib import Path
from tkinter import ttk
from unittest.mock import Mock, patch

from app_configuration import APP_VERSION
from discord_project import COMMANDS, DEFAULT_COMMANDS, BotProject, commands_text
from discord_runtime import BotRunner, child_env, dependencies
from discord_studio import DiscordStudio
from self_improvement_interface import SelfImprovementInterfaceMixin


APP_ID = "123456789012345678"
READY = dict(type="ready", application_id=APP_ID, owner_id="234567890123456789", name="ИШ")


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
                    self.runner.run("bot.py", "placeholder", "123456789012345678", publish, application_id=APP_ID)
                    env = popen.call_args.kwargs["env"]
                    self.assertEqual(env["DISCORD_TOKEN"], "placeholder")
                    self.assertEqual("ISH_DISCORD_SYNC" in env, publish)
                    self.assertNotIn("placeholder", str(popen.call_args.args[0]))
                    self.assertNotIn("placeholder", str(self.log))
                    self.assertIn("ready [скрыто]", self.log)
        self.assertIsNone(self.runner.process)

    @unittest.skipIf(getattr(sys, "frozen", False), "Requires Python CLI")
    def test_real_child_can_be_stopped_and_never_uses_discord(self):
        ready = threading.Event()
        self.bot.save("demo.py", "import time\nprint('READY', flush=True)\ntime.sleep(30)\n", None)
        self.runner.python = Path(sys.executable)
        self.runner.log = lambda line: ready.set() if line == "READY" else None
        thread = threading.Thread(target=self.runner.run, args=("demo.py", "placeholder"),
                                  kwargs={"application_id": APP_ID}, daemon=True)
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
                self.runner.run("bot.py", "", application_id=APP_ID)
            with self.assertRaises(ValueError):
                self.runner.run("bot.py", "placeholder", "invalid", True, application_id=APP_ID)
            self.runner.stop()
            self.runner.run("bot.py", "placeholder", application_id=APP_ID)
            popen.assert_not_called()


class DiscordUITests(unittest.TestCase):
    def setUp(self):
        # Release Tk objects of previous tests here, never in the worker thread.
        gc.collect()
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        self.addCleanup(root.destroy)
        self.app = SelfImprovementInterfaceMixin()
        self.app.root = root
        self.app.config = {"ollama_url": "http://localhost:11434", "ollama_model": "qwen3:8b"}
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch("discord_studio.DATA_DIR", self.base))
        self.view = DiscordStudio(self.app, ttk.Frame(root))
        self.assertIsNone(self.view.project)
        self.assertEqual(list(self.base.iterdir()), [])
        self.view.id_input.insert(0, APP_ID)
        self.view.bind_bot()

    def connect(self):
        runner = self.view.runner = Mock(cancelled=threading.Event())
        runner.send.return_value = True
        self.view._event(READY)
        return runner

    def test_program_reopens_only_its_own_bot_without_starting_or_restoring_token(self):
        view = self.view
        view.token.insert(0, "placeholder")
        view.editor.insert("end", "# changed")
        self.assertTrue(view.save())
        other = DiscordStudio(self.app, ttk.Frame(self.app.root))
        self.assertEqual(other.project.root, self.base / "DiscordBot")
        self.assertEqual(other.application_id, APP_ID)
        self.assertEqual(other.text(), view.text())
        self.assertEqual(other.token.get(), "")
        self.assertIsNone(other.runner)
        self.assertEqual(other.tabs.select(), str(other.link_tab))
        self.assertTrue(other.send_button.instate(["disabled"]))

    def test_rebinding_requires_confirmation_clears_session_and_keeps_code(self):
        view = self.view
        view.token.insert(0, "placeholder")
        view.outgoing.insert(0, "private")
        old_code = view.text()
        with patch("discord_studio.simpledialog.askstring", return_value="987654321098765432"), \
                patch("discord_studio.messagebox.askyesno", side_effect=[False, True]):
            view.change_id()
            self.assertEqual(view.application_id, APP_ID)
            view.change_id()
        self.assertEqual(view.application_id, "987654321098765432")
        self.assertEqual(view.token.get(), "")
        self.assertEqual(view.outgoing.get(), "")
        self.assertEqual(view.text(), old_code)

    def test_owner_dm_waits_for_matching_ack_and_preserves_input_on_failure(self):
        view = self.view
        view.outgoing.insert(0, "Привет")
        view.send_dm()
        runner = self.connect()
        runner.send.assert_not_called()
        view.send_dm()
        view.send_dm()
        runner.send.assert_called_once()
        message = runner.send.call_args.args[0]
        self.assertEqual(message, dict(type="send", text="Привет", id=message["id"]))
        view._event(dict(type="sent", id="incorrect"))
        self.assertTrue(view.send_button.instate(["disabled"]))
        self.assertNotIn("Привет", view.chat.get("1.0", "end"))
        view._event(dict(type="failed", id=message["id"]))
        self.assertIn("Не удалось", view.status.get())
        self.assertEqual(view.outgoing.get(), "Привет")
        view.send_dm()
        view._event(dict(type="sent", id=runner.send.call_args.args[0]["id"]))
        self.assertIn("Привет", view.chat.get("1.0", "end"))
        self.assertEqual(view.outgoing.get(), "")

    def test_status_uses_current_app_state_and_ask_does_not_use_remote_models(self):
        view = self.view
        runner = self.connect()
        self.app.busy = True
        self.app._call_ollama = Mock()
        view._event(dict(type="status", id="1", text=""))
        answer = runner.send.call_args.args[0]
        self.assertEqual((answer["type"], answer["id"]), ("answer", "1"))
        for text in (APP_VERSION, "занята", "qwen3:8b"):
            self.assertIn(text, answer["text"])
        self.app.busy = False
        self.app.config["ollama_url"] = "https://example.org"
        view._event(dict(type="ask", id="2", text="hello"))
        self.assertIn("Ollama", runner.send.call_args.args[0]["text"])
        self.app._call_ollama.assert_not_called()

    def test_disconnect_cancels_pending_job_and_discards_late_replies(self):
        view = self.view
        runner = self.connect()
        called, release = threading.Event(), threading.Event()

        def slow_model(settings, messages):
            called.set()
            release.wait(5)
            return "old reply"

        self.app._call_ollama = slow_model
        try:
            view._event(dict(type="ask", id="asked", text="вопрос"))
            job = view.answer_job
            self.assertTrue(called.wait(3))
            view._event(dict(type="offline"))
            self.assertTrue(job.cancel.is_set())
            self.assertTrue(view.send_button.instate(["disabled"]))
        finally:
            release.set()
        other = self.connect()
        view.messages.put(("answer", (job, "old reply")))
        view.messages.put(("event", (runner, dict(type="status", id="old", text=""))))
        view._poll()
        runner.send.assert_not_called()
        other.send.assert_not_called()
        self.assertNotIn("old reply", view.chat.get("1.0", "end"))

    @unittest.skipIf(getattr(sys, "frozen", False), "Requires Python CLI")
    def test_end_to_end_local_child_to_ollama_and_back_with_no_network(self):
        view = self.view
        before = view.project.read("bot.py")
        view.project.save("bot.py", f"""
import json, os, sys
assert os.environ["ISH_DISCORD_APPLICATION_ID"] == {APP_ID!r}
print("ISH_EVENT " + json.dumps({READY!r}))
print("ISH_EVENT " + json.dumps(dict(type="ask", id="question", text="вопрос")))
assert json.loads(sys.stdin.readline()) == dict(type="answer", id="question", text="ответ")
print("Успех")
""", before)

        def runner(*args, **kwargs):
            instance = BotRunner(*args, **kwargs)
            instance.python = Path(sys.executable)
            return instance

        self.app._call_ollama = Mock(return_value="ответ")
        view.token.insert(0, "test-placeholder")
        with patch("discord_studio.BotRunner", side_effect=runner), \
                patch("discord_studio.messagebox.askyesno", return_value=True):
            view.start()
        self.assertIsNotNone(view.runner)
        deadline = time.monotonic() + 10
        while view.runner and time.monotonic() < deadline:
            self.app.root.update()
            time.sleep(0.01)
        self.assertIsNone(view.runner)
        self.app._call_ollama.assert_called_once()
        self.assertEqual(self.app._call_ollama.call_args.args[1][-1]["content"], "вопрос")
        log = view.output.get("1.0", "end")
        self.assertIn("Успех", log)
        for text in ("вопрос", "ответ"):
            self.assertIn(text, view.chat.get("1.0", "end"))
            self.assertNotIn(text, log)
        self.assertTrue(view.send_button.instate(["disabled"]))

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

    def test_cancel_file_switch_keeps_edits(self):
        view = self.view
        view.editor.insert("end", "# changed")
        view.files.set("extensions/example.py")
        with patch("discord_studio.messagebox.askyesnocancel", return_value=None):
            view.switch_file()
        self.assertEqual(view.active, "bot.py")
        self.assertTrue(view.text().endswith("# changed"))

    def _suggest(self, replies):
        self.app._call_ollama = Mock(side_effect=replies)
        with patch("discord_studio.simpledialog.askstring", return_value="Измени make_command"), \
                patch("discord_studio.text_dialog", return_value="yes") as preview:
            self.view.suggest()
            deadline = time.monotonic() + 5
            while self.view.ai_busy and time.monotonic() < deadline:
                self.app.root.update()
                time.sleep(0.01)
            self.assertFalse(self.view.ai_busy)
        return preview

    def test_ai_edits_are_reviewed_and_never_save_or_run_automatically(self):
        view = self.view
        path, before = view.active, view.text()
        old, new = "Личные сообщения", "Личный чат"
        result = json.dumps({"edits": [dict(path=path, old=old, new=new)]})
        preview = self._suggest(["--- a/bot.py\n+++ b/bot.py\n@@ -1 +1 @@\n-original\n+wrong", result])
        self.assertEqual(self.app._call_ollama.call_count, 2)
        for call in self.app._call_ollama.call_args_list:
            settings, messages = call.args
            self.assertTrue(settings["local_only"])
            self.assertIn('"edits"', messages[0]["content"])
            self.assertIn(old, messages[1]["content"])
            self.assertLess(len(messages[1]["content"]), len(before))
            self.assertNotIn("wrong", str(messages))
        preview.assert_called_once()
        diff = preview.call_args.args[2]
        self.assertTrue(diff.startswith("--- a/bot.py\n+++ b/bot.py\n@@"))
        self.assertIn(new, diff)
        self.assertFalse(preview.call_args.kwargs["editable"])
        self.assertEqual(view.text(), before.replace(old, new))
        self.assertEqual(view.project.read(path), before)
        with patch("discord_studio.text_dialog") as stale:
            view._offer_edit(view.project, path, before, diff, "")
            stale.assert_not_called()
        self.assertIsNone(view.runner)

    def test_cross_file_or_ambiguous_edits_do_not_reach_editor(self):
        view = self.view
        before = view.text()
        replies = [json.dumps({"edits": [dict(path=path, old="import", new="from")]})
                   for path in ("extensions/example.py", "bot.py")]
        preview = self._suggest(replies)
        self.assertEqual(self.app._call_ollama.call_count, 2)
        preview.assert_not_called()
        self.assertEqual(view.text(), before)
        self.assertIn("Не удалось", view.status.get())

    def test_offline_mode_blocks_both_network_actions(self):
        self.app.config["offline_mode"] = True
        self.view._launch = Mock()
        self.view.install()
        self.view.start()
        self.view._launch.assert_not_called()
