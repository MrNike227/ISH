"""Exercise the generated bot offline, without discord.py, credentials or a gateway."""
import asyncio
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch, sentinel

from discord_project import COMMANDS, BotProject, commands_text


APP_ID = 123456789012345678
OWNER_ID = 987654321098765432


def interaction(user_id=OWNER_ID):
    return SimpleNamespace(
        user=SimpleNamespace(id=user_id, display_name="Пользователь"),
        guild=None,
        response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )


class DiscordBotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.project = BotProject.create(root, "ИШ")
        self.enterContext(patch.dict(os.environ, ISH_DISCORD_APPLICATION_ID=str(APP_ID),
                                     ISH_DISCORD_SYNC="0", ISH_DISCORD_GUILD=""))
        discord = SimpleNamespace(
            Interaction=object,
            app_commands=SimpleNamespace(Command=SimpleNamespace),
            AllowedMentions=SimpleNamespace(none=lambda: sentinel.no_mentions),
            DiscordException=OSError,
        )
        ext = SimpleNamespace(commands=SimpleNamespace(Bot=object))
        spec = importlib.util.spec_from_file_location("ish_bot", self.project.root / "bot.py")
        self.module = importlib.util.module_from_spec(spec)
        modules = {"discord": discord, "discord.ext": ext, "aiohttp": SimpleNamespace(ClientError=OSError)}
        with patch.dict(sys.modules, modules):
            spec.loader.exec_module(self.module)
        self.emit = self.module.emit
        self.module.emit = Mock()
        self.owner = SimpleNamespace(id=OWNER_ID, send=AsyncMock())
        self.commands = {}
        bot = self.bot = self.module.Bot()
        bot.user = "ИШ"
        bot.guilds = []
        self.app = SimpleNamespace(id=APP_ID, owner=self.owner, team=None)
        bot.application_info = AsyncMock(return_value=self.app)
        bot.load_extension = AsyncMock()
        bot.start_reader = Mock()
        bot.tree = SimpleNamespace(add_command=lambda cmd: self.commands.update({cmd.name: cmd.callback}),
                                   sync=AsyncMock(return_value=[]))

    async def connect(self):
        await self.bot.setup_hook()
        await self.bot.on_ready()
        self.module.emit.assert_called_once_with("ready", application_id=str(APP_ID),
                                                 owner_id=str(OWNER_ID), name="ИШ")
        self.module.emit.reset_mock()

    def test_reserved_names(self):
        for name in ("иш", "статус_иш"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                commands_text([dict(name=name, description="Команда", reply="Ответ")])

    def test_command_limit_includes_builtins_and_example(self):
        items = [dict(name=f"x{i}", description="Команда", reply="Ответ") for i in range(99)]
        with self.assertRaises(ValueError):
            commands_text(items)
        self.project.save(COMMANDS, commands_text(items[:97]), self.project.read(COMMANDS))
        self.assertEqual(self.project.check("bot.py"), 2)
        self.project.save(COMMANDS, commands_text(items[:98]), self.project.read(COMMANDS))
        with self.assertRaisesRegex(ValueError, "квадрат"):
            self.project.check("bot.py")

    async def test_missing_or_wrong_app_id_blocks_extensions_and_publication(self):
        os.environ["ISH_DISCORD_SYNC"] = "1"
        for expected in (None, "0", str(APP_ID + 1)):
            if expected is None:
                del os.environ["ISH_DISCORD_APPLICATION_ID"]
            else:
                os.environ["ISH_DISCORD_APPLICATION_ID"] = expected
            with self.subTest(expected=expected), self.assertRaises(ValueError):
                await self.bot.setup_hook()
            self.bot.load_extension.assert_not_awaited()
            self.bot.tree.sync.assert_not_awaited()
            self.bot.start_reader.assert_not_called()
            self.module.emit.assert_not_called()

    async def test_missing_owner_blocks_extensions_and_publication(self):
        os.environ["ISH_DISCORD_SYNC"] = "1"
        self.app.owner = None
        with self.assertRaises(ValueError):
            await self.bot.setup_hook()
        self.bot.load_extension.assert_not_awaited()
        self.bot.tree.sync.assert_not_awaited()
        self.bot.start_reader.assert_not_called()

    async def test_user_commands_and_extensions_still_available(self):
        await self.connect()
        self.bot.tree.sync.assert_not_awaited()
        self.bot.load_extension.assert_awaited_once_with("extensions.example")
        guest = interaction(OWNER_ID + 1)
        await self.commands["привет"](guest)
        self.assertIn(guest.user.display_name, guest.response.send_message.await_args.args[0])

    async def test_other_users_cannot_forward_requests_to_ish(self):
        await self.connect()
        for command, args in (("иш", ("Вопрос",)), ("статус_иш", ())):
            with self.subTest(command=command):
                guest = interaction(OWNER_ID + 1)
                await asyncio.wait_for(self.commands[command](guest, *args), timeout=1)
                self.assertTrue(guest.response.send_message.await_args.kwargs["ephemeral"])
                self.module.emit.assert_not_called()

    async def begin_request(self, command, kind, text):
        await self.connect()
        request = asyncio.get_running_loop().create_future()
        self.module.emit.side_effect = lambda event, **data: request.set_result((event, data))
        owner = interaction()
        args = (text,) if text else ()
        task = asyncio.create_task(self.commands[command](owner, *args))
        event, data = await asyncio.wait_for(request, timeout=1)
        self.module.emit.side_effect = None
        self.assertEqual((event, data["text"]), (kind, text))
        self.assertIsInstance(data["id"], str)
        owner.response.defer.assert_awaited_once_with(ephemeral=True)
        return task, owner, data["id"]

    async def check_request(self, command, kind, text):
        task, owner, key = await self.begin_request(command, kind, text)
        await self.bot.handle_message(dict(type="answer", id="other", text="Чужой ответ"))
        await self.bot.handle_message(dict(type="answer", id=key, text="x" * 2001))
        await self.bot.handle_message(dict(type="answer", id=key, text="Ответ ИШ"))
        await asyncio.wait_for(task, timeout=1)
        owner.followup.send.assert_awaited_once_with("Ответ ИШ", ephemeral=True,
                                                     allowed_mentions=sentinel.no_mentions)

    async def test_pending_question_cannot_be_replaced(self):
        task, owner, key = await self.begin_request("иш", "ask", "Вопрос")
        self.bot.cooldown.clear()
        other = interaction()
        await asyncio.wait_for(self.commands["иш"](other, "Второй вопрос"), timeout=1)
        self.assertTrue(other.response.send_message.await_args.kwargs["ephemeral"])
        self.assertEqual(self.module.emit.call_count, 1)
        await self.bot.handle_message(dict(type="answer", id=key, text="Первый ответ"))
        await asyncio.wait_for(task, timeout=1)
        self.assertEqual(owner.followup.send.await_args.args[0], "Первый ответ")

    async def test_private_question(self):
        await self.check_request("иш", "ask", "Как дела?")

    async def test_private_status(self):
        await self.check_request("статус_иш", "status", "")

    async def test_timeout_returns_private_notice(self):
        await self.connect()
        self.module.ANSWER_TIMEOUT = 0
        owner = interaction()
        await asyncio.wait_for(self.commands["иш"](owner, "Вопрос"), timeout=1)
        self.assertTrue(owner.followup.send.await_args.kwargs["ephemeral"])
        self.assertIn("вовремя", owner.followup.send.await_args.args[0])
        self.assertFalse(self.bot.pending)

    async def test_invalid_questions_do_not_reach_ish(self):
        await self.connect()
        for text in ("   ", "x" * 1801):
            owner = interaction()
            await asyncio.wait_for(self.commands["иш"](owner, text), timeout=1)
            self.assertTrue(owner.response.send_message.await_args.kwargs["ephemeral"])
            self.module.emit.assert_not_called()

    async def test_message_is_sent_only_to_owner_and_confirmed(self):
        await self.connect()
        await self.bot.handle_message(dict(type="send", id="1", text="@everyone", user_id="111"))
        self.owner.send.assert_awaited_once_with("@everyone", allowed_mentions=sentinel.no_mentions)
        self.module.emit.assert_called_once_with("sent", id="1")
        await self.bot.handle_message(dict(type="send", id="2", text="Повтор"))
        self.module.emit.assert_called_with("failed", id="2")
        self.assertEqual(self.owner.send.await_count, 1)

    async def test_team_app_uses_the_team_owner(self):
        self.app.team = SimpleNamespace(owner_id=OWNER_ID)
        self.app.owner = SimpleNamespace(id=OWNER_ID + 1, send=AsyncMock())
        self.bot.fetch_user = AsyncMock(return_value=self.owner)
        await self.connect()
        self.bot.fetch_user.assert_awaited_once_with(OWNER_ID)
        await self.bot.handle_message(dict(type="send", id="3", text="Личное сообщение"))
        self.owner.send.assert_awaited_once()
        self.app.owner.send.assert_not_awaited()

    async def test_delivery_failure_is_reported(self):
        await self.connect()
        self.owner.send.side_effect = OSError("DM unavailable")
        await self.bot.handle_message(dict(type="send", id="2", text="Привет"))
        self.module.emit.assert_called_once_with("failed", id="2")

    async def test_disconnect_releases_request_and_resume_restores_link(self):
        task, owner, _ = await self.begin_request("иш", "ask", "Вопрос")
        await self.bot.on_disconnect()
        self.module.emit.assert_called_with("offline")
        await asyncio.wait_for(task, timeout=1)
        self.assertFalse(self.bot.pending)
        self.assertTrue(owner.followup.send.await_args.kwargs["ephemeral"])
        await self.bot.handle_message(dict(type="send", id="1", text="Отключено"))
        self.owner.send.assert_not_awaited()
        await self.bot.on_resumed()
        self.module.emit.assert_called_with("ready", application_id=str(APP_ID),
                                            owner_id=str(OWNER_ID), name="ИШ")
        await self.bot.handle_message(dict(type="send", id="2", text="В сети"))
        self.module.emit.assert_called_with("sent", id="2")

    def test_event_is_one_prefixed_json_line(self):
        with patch.object(sys, "stdout", io.StringIO()) as output:
            self.emit("ask", id="4", text="Вопрос\nИШ")
        line, = output.getvalue().splitlines()
        self.assertTrue(line.startswith("ISH_EVENT "))
        self.assertEqual(json.loads(line.removeprefix("ISH_EVENT ")), dict(type="ask", id="4", text="Вопрос\nИШ"))

    async def test_reader_skips_bad_lines_and_closes_at_eof(self):
        stopped = asyncio.Event()
        self.bot.close = AsyncMock(side_effect=stopped.set)
        self.bot.handle_message = AsyncMock()
        del self.bot.start_reader  # Exercise the actual reader with a finite local input.
        with tempfile.TemporaryFile() as stream, patch.object(sys, "stdin", stream):
            stream.write(b"bad json\n\xff\nnull\n")
            stream.write('{"type":"send","id":"5","text":"Тест"}\n'.encode("utf-8"))
            stream.seek(0)
            self.bot.start_reader()
            await asyncio.wait_for(stopped.wait(), timeout=2)
        self.bot.handle_message.assert_awaited_once_with(dict(type="send", id="5", text="Тест"))
