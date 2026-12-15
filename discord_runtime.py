"""Install a project's Python dependencies and supervise its bot outside ISH."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from collections import deque
from pathlib import Path

from discord_project import REQUIREMENT, BotProject

EVENT_PREFIX = "ISH_EVENT "
MAX_LINE = 32768


def _discord_id(value):
    return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{14,19}", value) is not None


def _request_id(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value) is not None


def _text(value, limit=2000, allow_empty=False):
    return (isinstance(value, str) and len(value) <= limit and (allow_empty or bool(value.strip()))
            and not re.search(r"[\x00\ud800-\udfff]", value))


def _lines(stream):
    """Discard oversized lines including their tails, even for an unterminated frame."""
    while len(line := stream.readline(MAX_LINE + 1)) > 0:
        if len(line) <= MAX_LINE:
            yield line
        else:
            while line and not line.endswith("\n"):
                line = stream.readline(MAX_LINE + 1)


def _event(payload, application_id, token):
    try:
        event = json.loads(payload)
    except (ValueError, RecursionError):
        return None
    if not isinstance(event, dict) or any(isinstance(v, str) and token in v for v in event.values()):
        return None
    kind = event.get("type")
    keys = event.keys()
    if kind == "ready":
        if event.get("application_id") != application_id:
            raise ValueError("ID приложения запущенного бота не совпадает с привязкой к ИШ.")
        name = event.get("name")
        if (keys == {"type", "application_id", "owner_id", "name"} and _discord_id(event["owner_id"])
                and _text(name, 100) and "\n" not in name and "\r" not in name):
            return event
    elif kind == "offline" and keys == {"type"}:
        return event
    elif _request_id(event.get("id")):
        if kind in ("ask", "status") and keys == {"type", "id", "text"}:
            if _text(event["text"], allow_empty=kind == "status"):
                return event
        if kind in ("sent", "failed") and keys == {"type", "id"}:
            return event
    return None


class _BotChannel:
    """A bounded queue belonging to just one process. Only the writer touches stdin."""

    def __init__(self, application_id, token, emit):
        self.application_id = application_id
        self.token = token
        self.emit = emit
        self.condition = threading.Condition()
        self.pending = deque()
        self.online = self.closed = False

    def receive(self, payload):
        event = _event(payload, self.application_id, self.token)
        if not event:
            return
        with self.condition:
            if self.closed:
                return
            if event["type"] == "ready":
                self.online = True
            elif event["type"] == "offline":
                self.online = False
                self.pending.clear()
            elif not self.online:
                return
        if self.emit:
            self.emit(event)

    def send(self, message):
        if (not isinstance(message, dict) or message.keys() != {"type", "id", "text"}
                or message["type"] not in ("answer", "send") or not _request_id(message["id"])
                or not _text(message["text"]) or self.token in message["text"]):
            return False
        line = json.dumps(message, ensure_ascii=False) + "\n"
        with self.condition:
            if self.closed or not self.online or len(self.pending) >= 32:
                return False
            self.pending.append(line)
            self.condition.notify()
            return True

    def close(self):
        with self.condition:
            self.closed = True
            self.pending.clear()
            self.condition.notify()

    def write(self, stream):
        try:
            with stream:
                while True:
                    with self.condition:
                        self.condition.wait_for(lambda: self.closed or self.pending)
                        if self.closed:
                            return
                        line = self.pending.popleft()
                    stream.write(line)
                    stream.flush()
        except (OSError, ValueError):
            # Child closed its input. Do not copy pending messages into the log.
            pass
        finally:
            self.close()


def dependencies(project: BotProject) -> list[str]:
    path = project.path("requirements.txt")
    if not path.is_file():
        return [REQUIREMENT]
    items = []
    for line in project.read("requirements.txt").splitlines():
        spec = line.partition("#")[0].strip()
        if not spec:
            continue
        if not re.fullmatch(r"[a-zA-Z0-9][\w.-]*(?:\[[\w,-]+\])?(?:\s*(?:==|~=|>=|<=|>|<|!=)\s*[\w.*+!-]+(?:,\s*(?:==|~=|>=|<=|>|<|!=)\s*[\w.*+!-]+)*)?", spec):
            raise ValueError("В requirements.txt укажи имена пакетов PyPI и ограничения версий без ссылок и опций.")
        items.append(spec)
    return items or [REQUIREMENT]


def system_python() -> list[str]:
    if not getattr(sys, "frozen", False):
        return [sys.executable]
    for name in ("py", "python3", "python"):
        exe = shutil.which(name)
        if exe and (name == "py" or "windowsapps" not in exe.lower()):
            return [exe, "-3"] if name == "py" else [exe]
    raise ValueError("Установи Python 3.11 или 3.12 с python.org с опцией Add to PATH и перезапусти ИШ.")


def child_env() -> dict[str, str]:
    # The bot gets the explicitly provided token, not ISH's credentials or Python paths.
    keys = {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "HOME",
            "LOCALAPPDATA", "APPDATA", "LANG", "LC_ALL", "COMSPEC", "PROGRAMFILES", "PROGRAMDATA",
            "SYSTEMDRIVE", "HOMEDRIVE", "HOMEPATH", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE"}
    return {k: v for k, v in os.environ.items() if k.upper() in keys}


class BotRunner:
    """One running operation per editor. Only the worker reads the process stream."""

    def __init__(self, project: BotProject, environment_root: Path, log, emit=None):
        self.project = project
        key = hashlib.sha256(os.path.normcase(str(project.root)).encode()).hexdigest()[:20]
        self.env_dir = environment_root / key
        self.python = self.env_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        self.log = log
        self.emit = emit
        self._channel = None
        self.cancelled = threading.Event()
        self.process = None
        self.lock = threading.Lock()

    def send(self, message: dict) -> bool:
        """Queue a message without waiting on I/O. True does not confirm delivery."""
        channel = self._channel
        return channel is not None and not self.cancelled.is_set() and channel.send(message)

    def stop(self):
        self.cancelled.set()
        with self.lock:
            process = self.process
            if self._channel:
                self._channel.close()
        if process and process.poll() is None:
            try:
                process.terminate()
            except OSError:
                return

            def reap():
                try:
                    process.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    process.kill()

            threading.Thread(target=reap, daemon=True).start()

    def _read_output(self, stream, token, channel=None):
        with stream:
            for line in _lines(stream):
                if self.cancelled.is_set():
                    break
                if EVENT_PREFIX in line:
                    if channel and line.startswith(EVENT_PREFIX):
                        channel.receive(line[len(EVENT_PREFIX):])
                    continue
                safe = line.replace(token, "[скрыто]") if token else line
                self.log(safe.rstrip()[:1600])

    def _invoke(self, argv, cwd, token="", guild="", publish=False, application_id=""):
        env = child_env()
        if not token:
            proxy_keys = {"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"}
            env.update({k: v for k, v in os.environ.items() if k.upper() in proxy_keys})
        if token:
            env["DISCORD_TOKEN"] = token
            env["ISH_DISCORD_APPLICATION_ID"] = application_id
            if publish:
                env["ISH_DISCORD_SYNC"] = "1"
                env["ISH_DISCORD_GUILD"] = guild
        channel = _BotChannel(application_id, token, self.emit) if token else None
        workers = []
        with self.lock:
            if self.cancelled.is_set():
                return
            if self.process is not None:
                raise RuntimeError("Уже выполняется другая операция с ботом.")
            process = self.process = subprocess.Popen(
                argv, cwd=cwd, env=env, stdin=subprocess.PIPE if channel else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE if channel else subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self._channel = channel
        try:
            if channel:
                # Keep diagnostics separate so they cannot interrupt or impersonate events.
                for target, args in ((channel.write, (process.stdin,)), (self._read_output, (process.stderr, token))):
                    worker = threading.Thread(target=target, args=args, daemon=True)
                    worker.start()
                    workers.append(worker)
            self._read_output(process.stdout, token, channel)
            result = process.wait()
            if result and not self.cancelled.is_set():
                raise RuntimeError(f"Процесс завершился с кодом {result}. Проверь журнал.")
        finally:
            if channel:
                channel.close()
            if process.poll() is None:
                process.kill()
                process.wait()
            for worker in workers:
                worker.join(timeout=1)
            with self.lock:
                self._channel = None
                self.process = None

    def prepare(self, packages: list[str]):
        self.env_dir.mkdir(parents=True, exist_ok=True)
        if not self.python.is_file():
            self.log("Создаю отдельное окружение Python…")
            self._invoke([*system_python(), "-I", "-m", "venv", str(self.env_dir)], self.env_dir.parent)
        if self.cancelled.is_set():
            return
        self.log("Устанавливаю пакеты в окружение бота…")
        self._invoke([str(self.python), "-I", "-m", "pip", "--disable-pip-version-check", "install",
                      "--only-binary=:all:", "--", *packages], self.env_dir)

    def run(self, entry: str, token: str, guild="", publish=False, *, application_id: str):
        if not isinstance(token, str) or not token or "\x00" in token or any(char.isspace() for char in token):
            raise ValueError("Введи токен приложения-бота из Discord Developer Portal.")
        if not _discord_id(application_id):
            raise ValueError("Для привязки укажи числовой ID приложения Discord (15–20 цифр).")
        if publish and guild and not _discord_id(guild):
            raise ValueError("Для тестового сервера укажи числовой ID сервера.")
        if not self.python.is_file():
            raise ValueError("Сначала нажми «Подготовить Python».")
        self.project.check(entry)
        self.log(f"Запускаю {entry}…")
        self._invoke([str(self.python), "-X", "utf8", "-u", str(self.project.path(entry))],
                     self.project.root, token=token, guild=guild, publish=publish, application_id=application_id)
