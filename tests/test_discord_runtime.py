"""Offline checks for the private ISH ↔ bot pipes, using the current interpreter."""
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from discord_project import BotProject
from discord_runtime import BotRunner, _BotChannel


APP_ID = "123456789012345678"
TOKEN = "placeholder-token"
READY = dict(type="ready", application_id=APP_ID, owner_id="987654321098765432", name="ИШ")
SEND = dict(type="send", id="a-1_b", text="Личное сообщение")
ASK = dict(type="ask", id="m-1", text="Личный вопрос?")
OFFLINE = dict(type="offline")


def frame(event):
    return "ISH_EVENT " + json.dumps(event, ensure_ascii=False) + "\n"


class BotRuntimeTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.script = root / "bot.py"
        self.script.write_text("", encoding="utf-8")
        self.log = []
        self.events = []
        self.runner = BotRunner(BotProject(root), root / "venv", self.log.append, emit=self.events.append)
        self.runner.python = Path(sys.executable)

    def launch(self):
        self.runner.run("bot.py", TOKEN, application_id=APP_ID)

    def start_child(self, code):
        self.script.write_text(code, encoding="utf-8")
        self.errors = []

        def run():
            try:
                self.launch()
            except Exception as exc:
                self.errors.append(exc)

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 6)
        self.addCleanup(self.runner.stop)
        return worker

    @unittest.skipIf(getattr(sys, "frozen", False), "Requires Python CLI")
    def test_round_trip_with_child_process(self):
        def receive(event):
            self.events.append(event)
            if event["type"] == "ask":
                self.assertTrue(self.runner.send(dict(type="answer", id=event["id"], text="Ответ\nИШ 🌙")))
                self.assertTrue(self.runner.send(SEND))

        self.runner.emit = receive
        self.assertFalse(self.runner.send(SEND))
        worker = self.start_child(f"""
import json, os, sys
assert os.environ["ISH_DISCORD_APPLICATION_ID"] == {APP_ID!r}
print("Подключён", os.environ["DISCORD_TOKEN"])
print({frame(READY)!r}, end="")
print({frame(ASK)!r}, file=sys.stderr)
print("Диагностика", os.environ["DISCORD_TOKEN"], file=sys.stderr)
print({frame(ASK)!r}, end="")
answer = json.loads(sys.stdin.readline())
assert answer == dict(type="answer", id="m-1", text="Ответ\\nИШ 🌙")
assert json.loads(sys.stdin.readline()) == {SEND!r}
print('ISH_EVENT {{"type":"sent","id":"a-1_b"}}')
print('ISH_EVENT {{"type":"offline"}}')
""")
        worker.join(8)
        self.assertFalse(worker.is_alive())
        self.assertEqual(self.errors, [], self.log)
        self.assertEqual(self.events, [READY, ASK, dict(type="sent", id=SEND["id"]), OFFLINE])
        self.assertIn("Подключён [скрыто]", self.log)
        self.assertIn("Диагностика [скрыто]", self.log)
        for private in (TOKEN, ASK["text"], SEND["text"], "Ответ"):
            self.assertNotIn(private, str(self.log))
        self.assertFalse(self.runner.send(SEND))
        self.assertIsNone(self.runner.process)

    def test_untrusted_or_unbound_messages_are_ignored_and_never_logged(self):
        status = dict(type="status", id="s", text="")
        failed = dict(type="failed", id="a-1_b")
        events = [ASK, dict(READY, owner_id=4), dict(READY, name=""), READY, SEND, None,
                  dict(ASK, id=1), dict(ASK, id="a" * 65), dict(ASK, id=".."), dict(ASK, type="run"),
                  dict(ASK, text=""), dict(ASK, text="a" * 2001), dict(ASK, text=TOKEN),
                  dict(ASK, extra=True), status, failed, OFFLINE, ASK, READY, ASK]
        malformed = ("ISH_EVENT {" + ASK["text"] + "\n"
                     + "ISH_EVENT " + "x" * 40000 + ASK["text"] + "\n"
                     + "noise " + frame(ASK))
        with patch("discord_runtime.subprocess.Popen") as popen:
            popen.return_value.stdout = io.StringIO(malformed + "".join(map(frame, events)))
            popen.return_value.wait.return_value = 0
            self.launch()
        self.assertEqual(self.events, [READY, status, failed, OFFLINE, READY, ASK])
        self.assertEqual(self.log, ["Запускаю bot.py…"])

    @unittest.skipIf(getattr(sys, "frozen", False), "Requires Python CLI")
    def test_wrong_application_kills_process_and_refuses_messages(self):
        wrong = dict(READY, application_id="1" * 18)
        worker = self.start_child(f"import time\nprint({frame(wrong)!r})\ntime.sleep(30)\n")
        worker.join(8)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(self.errors), 1)
        self.assertIsInstance(self.errors[0], ValueError)
        self.assertIn("ID приложения", str(self.errors[0]))
        self.assertFalse(self.events)
        self.assertIsNone(self.runner.process)
        self.assertFalse(self.runner.send(SEND))

    def test_rejects_bad_binding_before_launch(self):
        with patch("discord_runtime.subprocess.Popen") as popen:
            for bad in (int(APP_ID), "", "0" * 18, "1" * 14, "1" * 21, "١" * 18, APP_ID + "\n"):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    self.runner.run("bot.py", TOKEN, application_id=bad)
            popen.assert_not_called()

    def test_setup_has_no_access_to_bot_or_events(self):
        with patch.dict(os.environ, ISH_DISCORD_APPLICATION_ID=APP_ID, DISCORD_TOKEN=TOKEN), \
                patch("discord_runtime.subprocess.Popen") as popen:
            popen.return_value.stdout = io.StringIO(frame(READY) + frame(ASK))
            popen.return_value.wait.return_value = 0
            self.runner.prepare([])
        self.assertNotIn("ISH_DISCORD_APPLICATION_ID", popen.call_args.kwargs["env"])
        self.assertNotIn("DISCORD_TOKEN", popen.call_args.kwargs["env"])
        self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertFalse(self.events)
        self.assertNotIn(ASK["text"], str(self.log))

    def test_invalid_outbound_and_offline_messages_are_rejected(self):
        def receive(event):
            self.events.append(event)
            if event == OFFLINE:
                self.assertFalse(self.runner.send(SEND))
                return
            for bad in (None, {}, ASK, dict(SEND, id=""), dict(SEND, id="ñ"), dict(SEND, id=1),
                        dict(SEND, text=TOKEN), dict(SEND, text=""), dict(SEND, text="я" * 2001),
                        dict(SEND, text="\ud800"), dict(SEND, user_id="123")):
                with self.subTest(bad=bad):
                    self.assertFalse(self.runner.send(bad))
            self.assertTrue(self.runner.send(SEND))

        self.runner.emit = receive
        with patch("discord_runtime.subprocess.Popen") as popen:
            popen.return_value.stdout = io.StringIO(frame(READY) + frame(OFFLINE))
            popen.return_value.wait.return_value = 0
            self.launch()
        self.assertEqual(self.events, [READY, OFFLINE])

    @unittest.skipIf(getattr(sys, "frozen", False), "Requires Python CLI")
    def test_full_pipe_cannot_block_sender_or_stop(self):
        online = threading.Event()
        self.runner.emit = lambda event: online.set()
        worker = self.start_child(f"import time\nprint({frame(READY)!r})\ntime.sleep(30)\n")
        self.assertTrue(online.wait(8))
        results = []

        def fill():
            message = dict(SEND, text="🌙" * 2000)
            for _ in range(256):
                results.append(self.runner.send(message))

        sender = threading.Thread(target=fill, daemon=True)
        sender.start()
        sender.join(3)
        self.assertFalse(sender.is_alive())
        self.assertTrue(results[0])
        self.assertIn(False, results)
        self.runner.stop()
        worker.join(6)
        self.assertFalse(worker.is_alive())
        self.assertFalse(self.runner.send(SEND))
        self.assertEqual(self.errors, [])
        self.assertIsNone(self.runner.process)

    def test_queued_messages_do_not_cross_reconnects(self):
        channel = _BotChannel(APP_ID, TOKEN, None)
        channel.receive(json.dumps(READY))
        self.assertTrue(channel.send(SEND))
        channel.receive(json.dumps(OFFLINE))
        channel.receive(json.dumps(READY))
        fresh = dict(SEND, id="after", text="Новое сообщение")
        self.assertTrue(channel.send(fresh))
        stream = MagicMock()
        stream.flush.side_effect = channel.close
        channel.write(stream)
        self.assertEqual(json.loads(stream.write.call_args.args[0]), fresh)
        self.assertFalse(channel.send(SEND))
