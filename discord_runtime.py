"""Install a project's Python dependencies and supervise its bot outside ISH."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from discord_project import REQUIREMENT, BotProject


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

    def __init__(self, project: BotProject, environment_root: Path, log):
        self.project = project
        key = hashlib.sha256(os.path.normcase(str(project.root)).encode()).hexdigest()[:20]
        self.env_dir = environment_root / key
        self.python = self.env_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        self.log = log
        self.cancelled = threading.Event()
        self.process = None
        self.lock = threading.Lock()

    def stop(self):
        self.cancelled.set()
        with self.lock:
            process = self.process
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

    def _invoke(self, argv, cwd, token="", guild="", publish=False):
        env = child_env()
        if not token:
            proxy_keys = {"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"}
            env.update({k: v for k, v in os.environ.items() if k.upper() in proxy_keys})
        if token:
            env["DISCORD_TOKEN"] = token
            if publish:
                env["ISH_DISCORD_SYNC"] = "1"
                env["ISH_DISCORD_GUILD"] = guild
        with self.lock:
            if self.cancelled.is_set():
                return
            process = self.process = subprocess.Popen(
                argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        try:
            with process.stdout as stream:
                for line in stream:
                    safe = line.replace(token, "[скрыто]") if token else line
                    self.log(safe.rstrip()[:1600])
            result = process.wait()
            if result and not self.cancelled.is_set():
                raise RuntimeError(f"Процесс завершился с кодом {result}. Проверь журнал.")
        finally:
            with self.lock:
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

    def run(self, entry: str, token: str, guild="", publish=False):
        if not token or any(char.isspace() for char in token):
            raise ValueError("Введи токен приложения-бота из Discord Developer Portal.")
        if publish and guild and not re.fullmatch("[0-9]{15,20}", guild):
            raise ValueError("Для тестового сервера укажи числовой ID сервера.")
        if not self.python.is_file():
            raise ValueError("Сначала нажми «Подготовить Python».")
        self.project.check(entry)
        self.log(f"Запускаю {entry}…")
        self._invoke([str(self.python), "-X", "utf8", "-u", str(self.project.path(entry))],
                     self.project.root, token=token, guild=guild, publish=publish)
