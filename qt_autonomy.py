"""Qt owner of the persisted autonomy state and cooperative development scheduler."""
from __future__ import annotations

import copy
import json
import queue
import threading
import time
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPlainTextEdit, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

from app_configuration import APP_VERSION, DATA_DIR
from app_helpers import atomic_json_save
from autonomous_development import (
    INTERVALS_MINUTES, commit, cycle, fresh, load_state, observe, publish_week, record,
    reschedule, retire_archives, rollback, use_skill, weekly_text,
)
from autonomous_skills import MAX_FILE
from development_roles import MODEL_ROLES
from evolution_memory import memory_text
from ollama_profile import active_profile
from self_improvement import project_dir
from workshop_service import updates_directory


def note(text=""):
    widget = QLabel(text)
    widget.setTextFormat(Qt.PlainText)
    widget.setWordWrap(True)
    widget.setProperty("role", "muted")
    return widget


def button(text, callback, *, primary=False):
    widget = QPushButton(text)
    if primary:
        widget.setProperty("role", "primary")
    widget.clicked.connect(lambda: callback())
    return widget


def row(layout, *widgets):
    line = QHBoxLayout()
    for widget in widgets:
        if widget is None:
            line.addStretch()
        else:
            line.addWidget(widget)
    layout.addLayout(line)


def confirm(parent, title, text):
    return QMessageBox.question(parent, title, text, QMessageBox.Yes | QMessageBox.No,
                                QMessageBox.No) == QMessageBox.Yes


OPTIONS = {
    "enabled": "Автоматическое развитие при открытой ISH",
    "docs": "Изучать docs.python.org, когда разрешён интернет",
    "model": "Создавать текстовые навыки и тесты с локальной Ollama",
    "code": "Раз в сутки разрабатывать код с Ollama в Windows Sandbox",
    "weekly": "Сохранять план в журнал текущего проекта раз в неделю",
}


def busy(app):
    return any(getattr(app, key, False) for key in (
        "busy", "research_busy", "voice_busy", "background_development_busy",
        "_database_restore_in_progress", "backup_working", "cloud_sync_busy", "voice_download_busy",
    ))


class AutonomyPage(QWidget):
    def __init__(self, window):
        super().__init__()
        self.app = window
        self.preferences = DATA_DIR / "Autonomy" / "options.json"
        self.path = self.preferences.parent / APP_VERSION / "state.json"
        self.folder = self.path.parent / "Builds"
        self.closed = self.running = self.confirming = self.dirty = False
        self.cancel = threading.Event()
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.tick)
        self.watch = QTimer(self)
        self.watch.timeout.connect(self._watch)
        self.state, self.options = fresh(), {}
        error = ""
        try:
            self.state = load_state(self.path)
            if self.preferences.is_file():
                raw = json.loads(self.preferences.read_text(encoding="utf-8"))
                self.options = dict(goal=str(raw.get("goal", ""))[:500], project=int(raw.get("project", 1)))
                self.options.update({key: raw.get(key) is True for key in (*OPTIONS, "updates")})
                reschedule(self.state, raw.get("interval_minutes", self.state["interval_minutes"]))
        except (ValueError, TypeError, OSError, AttributeError):
            self.options = {}
            error = "Не удалось загрузить журнал или настройки. Автозапуск отключён."
        self.options["interval_minutes"] = self.state["interval_minutes"]
        self._layout()
        self.refresh()
        if error:
            self.status.setText(error)
        self.schedule(30_000)

    def _layout(self):
        layout = QVBoxLayout(self)
        self.flags = {}
        self.interval = QComboBox()
        for minutes in INTERVALS_MINUTES:
            hours, rest = divmod(minutes, 60)
            self.interval.addItem(f"{hours} ч" if not rest else f"{minutes} мин", minutes)
        self.interval.setCurrentIndex(self.interval.findData(self.options["interval_minutes"]))
        for key, text in OPTIONS.items():
            field = self.flags[key] = QCheckBox(text)
            field.setChecked(bool(self.options.get(key)))
            if key == "enabled":
                row(layout, field, None, QLabel("Интервал"), self.interval)
            else:
                layout.addWidget(field)
            field.toggled.connect(self.configure)
        self.interval.currentIndexChanged.connect(self.configure)
        self.goal = QLineEdit(self.options.get("goal", ""))
        self.goal.setMaxLength(500)
        self.goal.setPlaceholderText("Приоритет или пример преобразования, например «б,а => А, Б»")
        self.goal.returnPressed.connect(self.configure)
        row(layout, self.goal, button("Сохранить цель", self.configure))
        row(layout, button("Цикл сейчас", self.start, primary=True), button("Остановить", self.stop),
            button("Повторить отложенные", self.retry), None)
        self.status = note()
        layout.addWidget(self.status)
        self.selector = QComboBox()
        self.selector.setPlaceholderText("Навык")
        self.selector.setMinimumContentsLength(9)
        self.selector.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        row(layout, self.selector, button("Запустить", self.invoke), button("Откатить", self.undo),
            button("Журнал", self.journal), button("Память", lambda: self.output.setPlainText(memory_text(self.state))),
            button("Справка", self.knowledge), None)
        self.output = QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        self.output.setMinimumHeight(100)
        layout.addWidget(self.output, 1)
        layout.addWidget(note("Для запуска в чате введи /иш имя_навыка и текст. В журнале сохраняется только статистика."))

    def refresh(self):
        selected = self.selector.currentText()
        keys = list(self.state["skills"])
        if self.state["builds"]:
            keys.append("Python")
        self.selector.clear()
        self.selector.addItems(keys)
        if selected in keys:
            self.selector.setCurrentText(selected)
        text = "Автоматическое развитие выключено."
        if self.options.get("enabled"):
            due = datetime.fromtimestamp(max(time.time(), self.state["next_run"]))
            text = f"Следующий цикл {due:%d.%m} в {due:%H:%M}"
        self.status.setText(text)
        self.journal()

    def journal(self):
        state = self.state
        lines = [state["last_check"] or "Анализ проекта ещё не проводился."]
        for key, item in state["skills"].items():
            stats = state["uses"].get(key, {})
            lines.append(f"/иш {key} · {item['program']['title']} · запусков {stats.get('count', 0)}, "
                         f"всего {stats.get('total_ms', 0)} мс")
        if state["builds"]:
            lines.append("Сборка Sandbox · " + state["builds"][-1][:12])
        if state["plan"]:
            lines.extend(["", "Далее по плану", *state["plan"]])
        if state["blocked"] or state["failures"]:
            lines.append("Отложены · " + ", ".join([*state["blocked"], *state["failures"]]))
        self.output.setPlainText("\n".join([*lines, "", *state["history"]]))

    def knowledge(self):
        self.output.setPlainText("\n\n".join(f"{r['url']}\n{r['excerpt']}" for r in self.state["knowledge"].values())
                                 or "Справка ещё не загружена.")

    def observe(self, text):
        if self.options.get("enabled"):
            before = self.state["demand"].copy()
            observe(self.state, text)
            self.dirty |= before != self.state["demand"]

    def configure(self):
        self.cancel.set()
        project = self.options["project"] if self.options.get("weekly") else self.app.workspace.project
        options = dict(goal=self.goal.text().strip(), project=project, interval_minutes=self.interval.currentData(),
                       updates=self.options.get("updates", False))
        options.update({key: flag.isChecked() for key, flag in self.flags.items()})
        try:
            atomic_json_save(self.preferences, options)
        except OSError:
            self.timer.stop()
            self.options["enabled"] = False
            self.flags["enabled"].blockSignals(True)
            self.flags["enabled"].setChecked(False)
            self.flags["enabled"].blockSignals(False)
            self.status.setText("Ошибка сохранения параметров. Автозапуск в текущем сеансе отключён.")
            return
        self.options = options
        reschedule(self.state, options["interval_minutes"])
        self.refresh()
        self.schedule()

    def stop(self):
        self.cancel.set()
        self.flags["enabled"].setChecked(False)
        if self.running:
            self.status.setText("Останавливаю текущую операцию…")

    def shutdown(self):
        self.closed = True
        self.cancel.set()
        self.timer.stop()
        self.watch.stop()
        if self.dirty:
            try:
                atomic_json_save(self.path, self.state)
            except OSError:
                self.app.notify("Не удалось сохранить статистику навыков.")

    def schedule(self, delay=None):
        self.timer.stop()
        if self.options.get("enabled") and not (self.app.smoke or self.closed or self.running):
            self.timer.start(delay or max(1000, int((self.state["next_run"] - time.time()) * 1000)))

    def tick(self):
        if self.state["next_run"] > time.time():
            self.schedule()
        else:
            self.start(scheduled=True)

    def start(self, scheduled=False):
        if self.closed or self.running:
            return
        if not self.options.get("enabled"):
            self.status.setText("Сначала включи автоматическое развитие.")
            return
        governor = self.app.resource_governor
        snapshot = governor.last_snapshot
        limited = governor.gaming or snapshot.throttled
        if self.confirming or busy(self.app) or (scheduled and limited):
            self.status.setText("Жду снижения нагрузки или завершения текущей задачи.")
            if scheduled:
                self.schedule(60_000)
            return
        allow_gaming = governor.gaming
        if limited:
            reason = "Включён игровой режим." if allow_gaming else getattr(snapshot, "reason", "")
            self.confirming = True
            try:
                if not confirm(self, "Цикл сейчас", (reason or "Недостаточно свободных ресурсов.") +
                               "\nКомпьютер может замедлиться. Запустить один цикл без ограничения нагрузки?"):
                    return
            finally:
                self.confirming = False
            if (self.closed or self.running or busy(self.app) or not self.options.get("enabled")
                    or (governor.gaming and not allow_gaming)):
                return
        if not scheduled and self.goal.text().strip() != self.options.get("goal"):
            self.configure()
            if not self.options.get("enabled"):
                return
        config = self.app.config
        settings = {key: config.get(key) for key in
                    ("ollama_url", "ollama_model", "web_search_enabled", "offline_mode")}
        settings["ollama_profile"] = active_profile(config)
        for role in MODEL_ROLES:
            key = f"developer_{role}_model"
            settings[key] = config.get(key, "")
        settings.update(self.options)
        root, folder = project_dir(), self.folder
        updates = updates_directory(config)
        progress = queue.SimpleQueue()
        settings.update(model_idle_minutes=config.get("model_idle_minutes", 2),
                        development_context_limit=config.get("development_context_limit", 12288),
                        inference_metrics=getattr(getattr(self.app, "models", None), "metrics", None),
                        resource_pressure=getattr(snapshot, "system_pressure", False))

        def run_cycle(state, stop):
            return cycle(state, settings, root, folder, updates, stop, progress=progress.put)

        self._run(run_cycle, "Автономное развитие", development=True, allow_gaming=allow_gaming,
                  progress=progress, settings=settings)

    def _run(self, task, name, *, development=False, allow_gaming=False, progress=None, settings=None):
        self.timer.stop()
        self.cancel = threading.Event()
        if settings is not None:
            settings["cancel_event"] = self.cancel
        snapshot = copy.deepcopy(self.state)
        self.running, self.development = True, development
        self.allow_gaming, self.progress = allow_gaming, progress
        if development:
            self.app.background_development_busy = True
        self.status.setText(name + "…")
        self.watch.start(150)
        stop = self.cancel.is_set
        self.app.tasks.submit(name, lambda: task(snapshot, stop),
                              lambda result: self._done(snapshot, result),
                              lambda exc: self._done(snapshot, None, str(exc)[:400] or "Операция прервана."))

    def _watch(self):
        if self.app._database_restore_in_progress or (
            self.development and self.app.resource_governor.gaming and not self.allow_gaming
        ):
            self.cancel.set()
        if self.progress:
            while not self.progress.empty():
                self.status.setText(self.progress.get_nowait())

    def _done(self, snapshot, result=None, error=""):
        self.running = False
        self.watch.stop()
        if self.development:
            self.app.background_development_busy = False
        if self.closed:
            return
        self._watch()
        if self.cancel.is_set():
            self._retire(snapshot, self.state)
            self.refresh()
            self.schedule(60_000)
            return
        snapshot["demand"] = self.state["demand"]
        reschedule(snapshot, self.options["interval_minutes"])
        if self.development and error:
            record(snapshot, "Ошибка цикла · " + error)
        if self.development and self.options.get("weekly") and "неделя" in snapshot["skills"]:
            try:
                if publish_week(snapshot, self.app.store.workspace, self.options["project"], int(time.time())):
                    self.app.workspace.refresh_docs()
            except Exception:
                record(snapshot, "Не удалось записать план. Проверь выбранный проект.")
        self._save(snapshot)
        if error or result:
            self.output.setPlainText(str(error or result))

    def _retire(self, old, new):
        if set(old["builds"]) - set(new["builds"]):
            folder = self.folder
            self.app.tasks.submit("Архивы Sandbox", lambda: retire_archives(folder, old["builds"], new["builds"]))

    def _save(self, revised):
        try:
            if commit(self.path, revised, lambda: self.closed):
                self._retire(self.state, revised)
                self.state = revised
                self.dirty = False
                self.refresh()
                self.schedule()
        except OSError:
            self.status.setText("Ошибка сохранения. Новая версия не подключена.")
            self.schedule(60_000)

    def retry(self):
        if not self.running:
            self._save(dict(self.state, blocked=[], failures={}, last_code=0))

    def undo(self):
        key = self.selector.currentText()
        if key and not self.running and confirm(self, "Откат", f"Откатить {key}?"):
            revised = copy.deepcopy(self.state)
            rollback(revised, key)
            self._save(revised)

    def command(self, prompt):
        parts = prompt.split(maxsplit=2)
        if len(parts) < 2:
            self.journal()
        else:
            self.invoke(parts[1].casefold(), parts[2] if len(parts) > 2 else "")

    def invoke(self, key=None, value=None):
        key = key or self.selector.currentText()
        if self.running or self.app._database_restore_in_progress:
            self.status.setText("Дождись завершения текущей операции.")
            return
        if key not in self.state["skills"]:
            self.status.setText("Выбери подключённый навык. Список доступен в журнале.")
            return
        self.selector.setCurrentText(key)
        if key == "неделя":
            value = weekly_text(self.app.store.workspace, self.app.workspace.project, int(time.time()))
        if key in ("excel", "csv") and not value:
            patterns = "*.xlsx" if key == "excel" else "*.csv *.tsv"
            path, _ = QFileDialog.getOpenFileName(self, "Таблица", "", f"Таблица ({patterns})")
            if not path or self.closed or self.running:
                return

            def read(state, stop):
                with Path(path).open("rb") as stream:
                    raw = stream.read(MAX_FILE + 1)
                if len(raw) > MAX_FILE:
                    raise ValueError("Размер таблицы превышает допустимый предел.")
                return use_skill(state, key, raw if key == "excel" else raw.decode("utf-8-sig"))
            self._run(read, "Чтение таблицы")
        elif value is None or key == "excel":
            self.status.setText(f"Введи в чате /иш {key} и текст." if key != "excel"
                                else "Запусти /иш excel без аргументов и выбери файл.")
        else:
            self._run(lambda state, stop: use_skill(state, key, value), "Обработка навыком")
