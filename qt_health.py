"""Bounded local diagnostics. No user text, exception payloads, paths or source lines."""
from __future__ import annotations

import json
import re
import sys
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QLockFile

from app_helpers import atomic_json_save


def small_json(path, limit=256_000):
    try:
        if path.stat().st_size <= limit:
            value = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(value, dict):
                return value
    except (OSError, ValueError, RecursionError):
        pass
    return {}


class StartupGuard:
    """One marker owner per profile. A second running instance is not a crash."""

    def __init__(self, directory):
        self.path = Path(directory) / "startup.json"
        self.lock = QLockFile(str(self.path.with_suffix(".lock")))
        self.lock.setStaleLockTime(0)
        self.failures = 0

    def begin(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.lock.tryLock(0):
                failures = small_json(self.path, 1024).get("pending", 0)
                if type(failures) is int:
                    self.failures = max(0, min(failures, 2))
                atomic_json_save(self.path, {"pending": self.failures + 1})
        except OSError:
            self.finish(clean=False)
        return self.failures >= 2

    def finish(self, clean=True):
        if self.lock.isLocked():
            try:
                if clean:
                    self.path.unlink(missing_ok=True)
            except OSError:
                pass
            finally:
                self.lock.unlock()


def _location(frame, line=None):
    # A sampled frame describes where the GUI was waiting, not necessarily its cause.
    while frame:
        code = frame.f_code
        module = frame.f_globals.get("__name__", "")
        if isinstance(module, str) and re.fullmatch(r"(?:qt_|app_)[a-z_]+|main|workshop_service", module):
            return f"{module}.py · {code.co_name[:60]} · {line or frame.f_lineno}"
        frame, line = frame.f_back, None
    return ""


def _explanation(error):
    # Classify locally. Never persist str(error), even for familiar providers.
    message = str(error).casefold()[:4096]
    if "черновик" in message:
        return "Не удалось обновить черновик", "Проверьте доступ к папке данных и защиту Windows DPAPI."
    if isinstance(error, PermissionError):
        return "Нет доступа", "Проверьте права на папку и не открыт ли файл в другой программе."
    if isinstance(error, FileNotFoundError):
        return "Файл не найден", "Проверьте путь к файлу или выберите его заново."
    if isinstance(error, TimeoutError) or "timeout" in message or "timed out" in message:
        return "Превышено время ожидания", "Проверьте доступность сервиса и загрузку компьютера."
    if "sandbox" in message or "песочниц" in message:
        return "Windows Sandbox", "Проверьте состояние песочницы на вкладке «Изменения»."
    if "edits" in message or "json" in message:
        return "Некорректный ответ модели", "Уточните функцию или уменьшите объём задания и повторите попытку."
    if re.search(r"\bhttp (401|403)\b", message):
        return "Доступ отклонён", "Проверьте учётную запись и разрешения подключённого сервиса."
    if "ollama" in message or "11434" in message:
        return "Ошибка Ollama", "В настройках Ollama проверьте соединение и список установленных моделей."
    if isinstance(error, ConnectionError) or "connection" in message:
        return "Нет соединения", "Проверьте доступность сервиса и повторите действие."
    if isinstance(error, MemoryError) or "out of memory" in message:
        return "Недостаточно памяти", "Освободите память или выберите меньшую модель."
    if isinstance(error, OSError):
        return "Ошибка ввода-вывода", "Проверьте доступ к файлам, свободное место и соединение."
    if isinstance(error, ValueError):
        return "Проверка данных", "Проверьте данные в разделе, где выполнялась операция."
    return "Операция прервана", "Повторите действие. Если ошибка повторится, скопируйте эту запись для диагностики."


@dataclass(frozen=True)
class Problem:
    when: str
    area: str
    title: str
    hint: str
    location: str

    def text(self):
        return "\n".join(filter(None, (f"{self.when}   ·   {self.area}", self.title, self.hint, self.location)))


class ProblemLog:
    """Only error types, safe operation categories and code positions enter the log."""

    def __init__(self, directory=None):
        self.path = Path(directory) / "problems.json" if directory is not None else None
        self.lock = threading.RLock()
        self.items = deque(maxlen=100)
        self.revision = 0
        self.persistent = self.path is not None
        self.last_error = None
        entries = small_json(self.path).get("entries", []) if self.path else []
        if isinstance(entries, list):
            for item in entries[-100:]:
                if (isinstance(item, dict) and set(item) == set(Problem.__annotations__)
                        and all(isinstance(s, str) and len(s) <= 400 for s in item.values())):
                    self.items.append(Problem(**item))

    def snapshot(self):
        with self.lock:
            return tuple(reversed(self.items))

    def _save(self):
        self.revision += 1
        if self.path:
            try:
                atomic_json_save(self.path, {"entries": [asdict(item) for item in self.items]})
                self.persistent = True
            except OSError:
                self.persistent = False

    def clear(self):
        with self.lock:
            self.items.clear()
            self.last_error = None
            self._save()

    def _add(self, area, title, hint, where):
        self.items.append(Problem(datetime.now().isoformat(" ", timespec="seconds"), area, title, hint, where))
        self._save()

    def record(self, name, error):
        kind = type(error).__name__
        if isinstance(error, InterruptedError) or kind in ("Stopped", "CancelledError"):
            return
        with self.lock:
            # The task queue and the page may report the same exception object.
            operation = str(name).split(" · ")[0]
            now = time.monotonic()
            title, hint = _explanation(error)
            if self.last_error and self.last_error[:2] == (id(error), title) and now-self.last_error[2] < .1:
                return
            self.last_error = (id(error), title, now)
            area = "Фоновая задача"
            categories = (
                ("Диск", "анализ диска|перенести файлы|удалить безвозвратно"),
                ("Черновики", "черновик"), ("Диалоги", "диалог|сообщени|чат|вложени|документ"),
                ("Саморазвитие", "саморазвитие|анализ|разработ|проект|diff|sandbox|модул|автоном|тест|сборк"),
                ("Ollama", "ollama|модел|gpu"), ("Обновление", "обновлен|установк|перенос программы"),
                ("Облако и бэкап", "синхрон|копи|архив|облако"), ("Голос", "голос|микрофон|озвуч"),
                ("Поиск", "поиск|библиотек|ссылк"), ("Discord", "discord"),
                ("Запуск", "запуск"), ("Интерфейс", "интерфейс|настройк|окно"),
            )
            for caption, pattern in categories:
                if re.search(pattern, operation, re.IGNORECASE):
                    area = caption
                    break
            tb = getattr(error, "__traceback__", None)
            while tb and tb.tb_next:
                tb = tb.tb_next
            location = _location(tb.tb_frame, tb.tb_lineno) if tb else ""
            if re.fullmatch(r"[a-zA-Z]{2,40}(?:Error|Exception)", kind):
                title += " · " + kind
            self._add(area, title, hint, location)

    def stall(self, delay, frame):
        with self.lock:
            self._add("Интерфейс", f"Окно не отвечает ≥ {delay:.1f} с",
                      "Указано место ожидания. Сопоставьте время с задачами в разделе «Производительность».",
                      _location(frame))

    def startup(self):
        with self.lock:
            self._add("Запуск", "Предыдущий сеанс был прерван",
                      "Если сбой повторится, откройте безопасный режим и проверьте журнал.", "")


class Watchdog:
    """A GUI timer updates the heartbeat. Only the monitor thread samples a blocked GUI."""

    def __init__(self, log, *, threshold=3.0):
        self.log = log
        self.gui = threading.get_ident()
        self.threshold = threshold
        self.last = time.monotonic()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name="ISH-UI-watchdog")
        self.reported = False

    def beat(self):
        self.last = time.monotonic()

    def check(self, now):
        delay = now - self.last
        if delay < self.threshold:
            self.reported = False
        elif not self.reported:
            self.reported = True
            self.log.stall(delay, sys._current_frames().get(self.gui))

    def _run(self):
        previous = time.monotonic()
        while not self.stop.wait(.5):
            now = time.monotonic()
            # Do not blame the active screen when the OS suspends both threads.
            if now - previous <= 2:
                self.check(now)
            previous = now

    def close(self):
        self.stop.set()
        if self.thread.is_alive():
            self.thread.join(timeout=1)
