"""Local Python bot projects. Inspection and command previews never import user files."""
from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

from module_dependency_analyzer import _is_link

COMMANDS = "ish_commands.json"
MAX_SIZE = 1024 * 1024
SUFFIXES = {".py", ".json", ".txt", ".md", ".toml", ".yaml", ".yml", ".ini"}
IGNORED = {"venv", "env", "__pycache__", "node_modules", "dist", "build"}
REQUIREMENT = "discord.py==2.7.1"
RESERVED = {"иш", "статус_иш"}
MAX_CUSTOM_COMMANDS = 100 - len(RESERVED)
STARTER = '''"""Бот ИШ. Запускай его из ИШ. Для новых команд используй extensions/."""
import asyncio
import json
import os
import re
import sys
import threading
import uuid
from pathlib import Path

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

ROOT = Path(__file__).resolve().parent
ANSWER_TIMEOUT = 180


def emit(kind, **fields):
    print("ISH_EVENT " + json.dumps(dict(type=kind, **fields), ensure_ascii=False), flush=True)


def application_id():
    value = os.getenv("ISH_DISCORD_APPLICATION_ID", "")
    if not re.fullmatch("[1-9][0-9]{14,19}", value):
        raise ValueError("Укажи ID приложения Discord в ИШ.")
    return value


def make_command(item):
    async def reply(interaction: discord.Interaction):
        server = interaction.guild.name if interaction.guild else "Личные сообщения"
        text = item["reply"].replace("{user}", interaction.user.display_name).replace("{server}", server)
        await interaction.response.send_message(text[:2000], allowed_mentions=discord.AllowedMentions.none())

    return app_commands.Command(name=item["name"], description=item["description"], callback=reply)


class Bot(commands.Bot):
    online = False

    async def setup_hook(self):
        expected = application_id()
        app = getattr(self, "application", None) or await self.application_info()
        if str(app.id) != expected:
            raise ValueError("Токен принадлежит другому приложению Discord.")
        self.app_id = expected
        # A team application belongs to its team owner. TeamMember cannot send DMs.
        self.owner = await self.fetch_user(app.team.owner_id) if app.team else app.owner
        if not self.owner or not re.fullmatch("[1-9][0-9]{14,19}", str(self.owner.id)):
            raise ValueError("Discord не сообщил владельца приложения.")
        self.pending = {}
        self.cooldown = {}

        async def ask(interaction: discord.Interaction, вопрос: str):
            await self.request(interaction, "ask", вопрос.strip())

        async def status(interaction: discord.Interaction):
            await self.request(interaction, "status", "")

        self.tree.add_command(app_commands.Command(name="иш", description="Задать вопрос ИШ", callback=ask))
        self.tree.add_command(app_commands.Command(
            name="статус_иш", description="Проверить связь с ИШ", callback=status))
        for item in json.loads((ROOT / "ish_commands.json").read_text(encoding="utf-8-sig")):
            self.tree.add_command(make_command(item))
        for path in sorted((ROOT / "extensions").glob("*.py")):
            if not path.name.startswith("_"):
                await self.load_extension("extensions." + path.stem)
        # Registration is explicit. Never replace commands just because the bot restarted.
        if os.getenv("ISH_DISCORD_SYNC") == "1":
            guild_id = os.getenv("ISH_DISCORD_GUILD")
            guild = discord.Object(id=int(guild_id)) if guild_id else None
            if guild:
                self.tree.copy_global_to(guild=guild)
            published = await self.tree.sync(guild=guild)
            print(f"Зарегистрировано команд: {len(published)}")

        self.start_reader()

    async def on_ready(self):
        self.online = True
        emit("ready", application_id=self.app_id, owner_id=str(self.owner.id), name=str(self.user)[:100])

    async def on_resumed(self):
        await self.on_ready()

    async def on_disconnect(self):
        if self.online:
            self.online = False
            emit("offline")
            for _, future in self.pending.values():
                if not future.done():
                    future.set_result("Связь с ИШ прервалась.")

    def available(self, kind):
        now = asyncio.get_running_loop().time()
        if not self.online or kind in self.pending or now < self.cooldown.get(kind, 0):
            return False
        self.cooldown[kind] = now + 2
        return True

    async def request(self, interaction, kind, text):
        if interaction.user.id != self.owner.id:
            reason = "Команда доступна только владельцу приложения."
        elif kind == "ask" and not 1 <= len(text) <= 1800:
            reason = "Введи вопрос длиной от 1 до 1800 символов."
        elif not self.available(kind):
            reason = "ИШ пока недоступна или занята. Попробуй позже."
        else:
            return await self.forward(interaction, kind, text)
        await interaction.response.send_message(reason, ephemeral=True)

    async def forward(self, interaction, kind, text):
        key = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self.pending[kind] = (key, future)
        try:
            await interaction.response.defer(ephemeral=True)
            if not future.done():
                emit(kind, id=key, text=text)
            answer = await asyncio.wait_for(future, ANSWER_TIMEOUT if kind == "ask" else 10)
        except asyncio.TimeoutError:
            answer = "ИШ не ответила вовремя."
        finally:
            self.pending.pop(kind)
        await interaction.followup.send(answer, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    async def handle_message(self, data):
        if not isinstance(data, dict):
            return
        kind, key, text = data.get("type"), data.get("id"), data.get("text")
        if not isinstance(key, str) or not re.fullmatch("[A-Za-z0-9_-]{1,64}", key):
            return
        valid = isinstance(text, str) and 1 <= len(text) <= 2000 and text.strip()
        if kind == "answer" and valid:
            for current, future in self.pending.values():
                if key == current and not future.done():
                    future.set_result(text)
        elif kind == "send":
            if not valid or not self.available(kind):
                return emit("failed", id=key)
            try:
                send = self.owner.send(text, allowed_mentions=discord.AllowedMentions.none())
                await asyncio.wait_for(send, 10)
            except (discord.DiscordException, aiohttp.ClientError, OSError, asyncio.TimeoutError):
                emit("failed", id=key)
            else:
                emit("sent", id=key)

    def start_reader(self):
        # A separate pipe handle avoids blocking the Discord loop or interpreter shutdown.
        loop = asyncio.get_running_loop()

        def dispatch(data):
            asyncio.create_task(self.close() if data is None else self.handle_message(data))

        def read():
            try:
                with os.fdopen(os.dup(sys.stdin.fileno()), "rb") as stream:
                    while line := stream.readline(32768):
                        if len(line) >= 32768:
                            break
                        try:
                            data = json.loads(line.decode("utf-8"))
                        except (ValueError, RecursionError):
                            continue
                        if isinstance(data, dict):
                            loop.call_soon_threadsafe(dispatch, data)
            finally:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(dispatch, None)

        threading.Thread(target=read, daemon=True).start()


if __name__ == "__main__":
    application_id()
    bot = Bot(command_prefix=commands.when_mentioned, intents=discord.Intents.default(), help_command=None)
    bot.run(os.environ["DISCORD_TOKEN"], log_handler=None)
'''

EXAMPLE = '''"""An editable slash command with an argument. Add other modules alongside this one."""
import discord
from discord import app_commands


@app_commands.command(name="квадрат", description="Возвести число в квадрат")
async def square(interaction: discord.Interaction, число: int):
    await interaction.response.send_message(str(число ** 2))


async def setup(bot):
    bot.tree.add_command(square)
'''

DEFAULT_COMMANDS = [
    dict(name="привет", description="Поздороваться", reply="Привет, {user}! Добро пожаловать на {server}."),
    dict(name="помощь", description="Список команд", reply="Попробуй /привет или /квадрат."),
]


def validate_commands(items: list) -> None:
    if not isinstance(items, list) or len(items) > MAX_CUSTOM_COMMANDS:
        raise ValueError(f"Допустимо до {MAX_CUSTOM_COMMANDS} команд с учётом /иш и /статус_иш.")
    names = set()
    for data in items:
        if not isinstance(data, dict) or not all(isinstance(data.get(k), str) for k in ("name", "description", "reply")):
            raise ValueError("Для команды нужны три строки — name, description и reply.")
        name = data["name"]
        if not re.fullmatch(r"[a-zа-яё0-9_-]{1,32}", name) or name in names:
            raise ValueError(f"Недопустимое или повторяющееся имя /{name}. Используй 1–32 строчных буквы, цифры, _ или -.")
        if name in RESERVED:
            raise ValueError(f"Команда /{name} зарезервирована для связи с ИШ.")
        names.add(name)
        if not data["description"].strip() or len(data["description"]) > 100:
            raise ValueError("Описание команды должно содержать от 1 до 100 символов.")
        if not data["reply"].strip() or len(data["reply"]) > 2000:
            raise ValueError("Ответ должен содержать от 1 до 2000 символов.")


def commands_text(items: list) -> str:
    validate_commands(items)
    return json.dumps(items, ensure_ascii=False, indent=2) + "\n"


def _allowed(part: str) -> bool:
    return bool(part and not part.startswith(".") and part.casefold() not in IGNORED
                and not part.endswith((" ", ".")) and not re.search(r'[<>:"|?*\x00-\x1f]', part)
                and not Path(part).is_reserved())


class BotProject:
    def __init__(self, root: Path):
        if not root.is_dir() or _is_link(root):
            raise ValueError("Выбери обычную папку проекта.")
        self.root = root.resolve()

    @classmethod
    def create(cls, parent: Path, name: str) -> BotProject:
        if not _allowed(name) or "/" in name or "\\" in name:
            raise ValueError("Укажи название новой папки без пути.")
        folder = parent / name
        folder.mkdir(exist_ok=False)
        (folder / "extensions").mkdir()
        for relative, text in {
            "bot.py": STARTER, COMMANDS: commands_text(DEFAULT_COMMANDS),
            "extensions/example.py": EXAMPLE,
            "requirements.txt": REQUIREMENT + "\n",
            ".gitignore": ".env*\n.venv/\n__pycache__/\n*.pyc\n",
            "README.md": "# Discord-бот ИШ\n\nЗапускай бота из ИШ. В настройках укажи ID приложения Discord "
                         "и его токен. Команды /иш и /статус_иш доступны только владельцу приложения. "
                         "Ответы видны только ему. ИШ отправляет сообщения в личный чат владельца.\n\n"
                         "Изменяй текстовые ответы в ish_commands.json. Добавляй Python-модули в extensions. "
                         "Перезапусти бота и опубликуй команды при изменении их списка или параметров.\n",
        }.items():
            (folder / relative).write_text(text, encoding="utf-8")
        return cls(folder)

    def path(self, relative: str) -> Path:
        parts = relative.replace("\\", "/").split("/")
        if not all(map(_allowed, parts)) or Path(relative).suffix.lower() not in SUFFIXES:
            raise ValueError("Разрешены только текстовые файлы внутри проекта.")
        path = self.root
        for part in parts:
            path /= part
            if os.path.lexists(path) and _is_link(path):
                raise ValueError("Ссылки и точки подключения в проекте не поддерживаются.")
        if self.root not in path.resolve().parents:
            raise ValueError("Файл вне проекта.")
        return path

    def files(self) -> list[str]:
        entries = []
        for parent, directories, files in os.walk(self.root, followlinks=False):
            folder = Path(parent)
            directories[:] = sorted(d for d in directories if _allowed(d) and not _is_link(folder / d))
            for filename in files:
                path = folder / filename
                if _allowed(filename) and path.suffix.lower() in SUFFIXES and path.is_file() and not _is_link(path):
                    entries.append(path.relative_to(self.root).as_posix())
                    if len(entries) > 1000:
                        raise ValueError("Больше 1000 файлов. Выбери папку конкретного бота.")
        return sorted(entries)

    def read(self, relative: str) -> str:
        path = self.path(relative)
        if path.stat().st_size > MAX_SIZE:
            raise ValueError(f"{relative} больше 1 МБ.")
        return path.read_text(encoding="utf-8-sig")

    def save(self, relative: str, text: str, original: str | None) -> None:
        path = self.path(relative)
        if len(text.encode("utf-8")) > MAX_SIZE:
            raise ValueError("Файл больше 1 МБ.")
        if original is None:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x", encoding="utf-8") as new:
                new.write(text)
            return
        if self.read(relative) != original:
            raise ValueError("Файл изменён вне ИШ. Сохрани свою версию отдельно или перечитай файл.")
        raw = path.read_bytes()
        encoding = "utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf-8"
        newline = "\r\n" if b"\r\n" in raw else "\n"
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            tmp = Path(handle.name)
        try:
            tmp.write_text(text, encoding=encoding, newline=newline)
            tmp.chmod(path.stat().st_mode & 0o777)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)

    def commands(self) -> list[dict]:
        items = json.loads(self.read(COMMANDS))
        validate_commands(items)
        return items

    def check(self, entry: str) -> int:
        files = self.files()
        if entry not in files or not entry.endswith(".py"):
            raise ValueError("Выбери стартовый файл Python.")
        scripts = [item for item in files if item.endswith(".py")]
        for item in scripts:
            try:
                compile(self.read(item), item, "exec", dont_inherit=True)
            except SyntaxError as exc:
                raise ValueError(f"{item}, строка {exc.lineno} · {exc.msg}") from exc
        if COMMANDS in files:
            items = self.commands()
            if "extensions/example.py" in files and self.read("extensions/example.py") == EXAMPLE:
                if any(command["name"] == "квадрат" for command in items) or len(items) >= MAX_CUSTOM_COMMANDS:
                    raise ValueError("Учти команду /квадрат в extensions/example.py и лимит 100 команд.")
        return len(scripts)
