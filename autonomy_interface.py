"""Local opt-in scheduler. All Tk, SQLite and activation work stays on the UI thread."""
from __future__ import annotations

import copy
import json
import queue
import sys
import threading
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, ttk

from app_configuration import APP_VERSION, DATA_DIR
from app_helpers import atomic_json_save
from autonomous_development import (
    INTERVALS_MINUTES, commit, cycle, fresh, load_state, observe, publish_week,
    record, reschedule, retire_archives, rollback, use_skill, weekly_text,
)
from autonomous_skills import MAX_FILE
from development_roles import MODEL_ROLES
from evolution_memory import memory_text
from ollama_profile import active_profile
from self_improvement import project_dir
from ui_components import WrappingRow
from ui_dialogs import messagebox

OPTIONS = {
    "enabled": "Развиваться автоматически, пока открыта ISH",
    "docs": "Изучать справку docs.python.org, когда разрешён интернет",
    "model": "Придумывать новые текстовые навыки и тесты с локальной Ollama",
    "code": "Разрабатывать Python с локальной Ollama в Windows Sandbox раз в сутки",
    "weekly": "Раз в неделю сохранять план в журнал выбранного проекта",
    "updates": "Устанавливать официальные обновления при выходе и перезапускать ISH",
}


def interval_label(minutes: int) -> str:
    hours, remainder = divmod(minutes, 60)
    if not hours:
        return f"{remainder} мин"
    return f"{hours} ч {remainder} мин" if remainder else f"{hours} ч"


def busy(app, *, check_resources=True):
    if any(getattr(app, key, False) for key in (
        "busy", "research_busy", "voice_busy", "improvement_analysis_busy", "improvement_patch_busy",
        "background_development_busy", "improvement_test_busy", "_database_restore_in_progress",
        "backup_working", "cloud_sync_busy", "voice_download_busy",
    )):
        return True
    return check_resources and (app.resource_governor.gaming or app.resource_governor.last_snapshot.throttled)


class AutonomyController:
    def __init__(self, app, section, canvas):
        self.app, self.section, self.canvas = app, section, canvas
        base = DATA_DIR / "Autonomy"
        self.path = base / APP_VERSION / "state.json"
        self.folder = self.path.parent / "Builds"
        self.preferences = base / "options.json"
        self.cancel = threading.Event()
        self.running = False
        self.confirming = False
        self.closed = False
        self.demand_dirty = False
        self.results = queue.Queue()
        self.progress = queue.SimpleQueue()
        self.timer = None
        self.stage = ""
        self.options = {}
        self.state = fresh()
        try:
            self.state = load_state(self.path)
            if self.preferences.is_file():
                options = json.loads(self.preferences.read_text(encoding="utf-8"))
                self.options = {k: options.get(k) is True for k in OPTIONS}
                self.options.update(goal=str(options.get("goal", ""))[:500], project=int(options.get("project", 1)))
                if "interval_minutes" in options:
                    reschedule(self.state, options["interval_minutes"])
        except Exception:
            self.options = {}
            self.stage = "Журнал или настройки повреждены. Автоматический запуск отключён."
        if any(arg.startswith("--self-test") for arg in sys.argv):
            self.options["enabled"] = False
        self.options["interval_minutes"] = self.state["interval_minutes"]
        self.flags = {}
        self.goal = tk.StringVar(value=self.options.get("goal", ""))
        self.status = tk.StringVar()
        self.selected = tk.StringVar()
        self._layout()
        self.refresh()
        self.schedule(30000)

    def label(self, **kwargs):
        ttk.Label(self.section, style="MutedPanel.TLabel", wraplength=800, **kwargs).pack(anchor="w", pady=3)

    def row(self):
        row = WrappingRow(self.section)
        row.pack(fill="x", pady=3)
        return row

    def _layout(self):
        self.label(text="ISH выбирает одну задачу за цикл и подключает проверенные навыки. "
                   "В обычных чатах учитывается только число запросов по темам. Сборки Python остаются в Sandbox.")
        for key, text in OPTIONS.items():
            var = self.flags[key] = tk.BooleanVar(value=self.options.get(key, False))
            self.app._make_checkbox(self.section, text, var, self.configure).pack(anchor="w", pady=2)
            if key == "enabled":
                group = self.row().field("Интервал развития")
                self.interval = ttk.Combobox(group, state="readonly", width=14, height=10,
                                             values=[interval_label(m) for m in INTERVALS_MINUTES])
                self.interval.current(INTERVALS_MINUTES.index(self.options["interval_minutes"]))
                self.interval.pack(side="left")
                self.interval.bind("<<ComboboxSelected>>", self.change_interval)
        self.label(text="Приоритет или пример преобразования. Например, «Excel» или «б,а => А, Б». "
                   "Несколько примеров разделяй ||, перенос строки обозначай \\n.")
        field = ttk.Entry(self.section, textvariable=self.goal)
        field.pack(fill="x", pady=3)
        field.bind("<Return>", lambda _: self.configure())
        row = self.row()
        ttk.Button(row, text="Сохранить цель", command=self.configure)
        ttk.Button(row, text="Цикл сейчас", style="Accent.TButton", command=self.start)
        ttk.Button(row, text="Остановить", command=self.stop)
        ttk.Button(row, text="Повторить отложенные", command=self.retry)
        self.label(textvariable=self.status)
        self.label(text="Для запуска из чата введи /иш и имя навыка, затем текст. Команда и результат останутся здесь.")
        row = self.row()
        self.selector = ttk.Combobox(row, textvariable=self.selected, width=19, state="readonly")
        ttk.Button(row, text="Запустить навык", command=self.invoke)
        ttk.Button(row, text="Откатить выбранное", command=self.undo)
        ttk.Button(row, text="План и журнал", command=self.journal)
        ttk.Button(row, text="Память попыток", command=lambda: self.show(memory_text(self.state)))
        ttk.Button(row, text="Справка", command=self.knowledge)
        panel = ttk.Frame(self.section, style="Panel.TFrame")
        panel.pack(fill="x", pady=4)
        self.output = tk.Text(panel, height=7, width=1, wrap="word", borderwidth=0, padx=8, pady=5,
                              font=(self.app.font_family, 10))
        self.app.autonomy_output = self.output
        scroll = ttk.Scrollbar(panel, orient="vertical", command=self.output.yview)
        self.output.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.output.pack(fill="both", expand=True)
        self.app._install_text_clipboard_menu(self.output, readonly=True)
        self.app._bind_nested_text_scrolling(self.output, self.canvas)
        self.app._bind_nested_text_scrolling(scroll, self.canvas, text_widget=self.output)

    def show(self, text):
        self.output.configure(state="normal")
        self.output.delete("1.0", "end")
        self.output.insert("1.0", text)
        self.output.configure(state="disabled")

    def journal(self):
        s = self.state
        lines = [s["last_check"] or "Анализ проекта ещё не проводился."]
        for key, item in s["skills"].items():
            stats = s["uses"].get(key, {})
            lines.append(f"/иш {key} · {item['program']['title']} · запусков {stats.get('count', 0)}, "
                         f"всего {stats.get('total_ms', 0)} мс")
        if s["builds"]:
            lines.append("Сборка Sandbox · " + s["builds"][-1][:12])
        if s["plan"]:
            lines.extend(["", "Далее по плану", *s["plan"]])
        if s["blocked"] or s["failures"]:
            lines.extend(["", "Отложены · " + ", ".join([*s["blocked"], *s["failures"]])])
        self.show("\n".join([*lines, "", *s["history"]]))

    def knowledge(self):
        self.show("\n\n".join(f"{r['url']}\n{r['excerpt']}" for r in self.state["knowledge"].values())
                  or "Справка ещё не загружена. Локальный подбор операций доступен без интернета.")

    def refresh(self):
        keys = list(self.state["skills"])
        if self.state["builds"]:
            keys.append("Python")
        self.selector.configure(values=keys)
        if self.selected.get() not in keys:
            self.selected.set(keys[-1] if keys else "")
        self.refresh_schedule()
        self.journal()

    def refresh_schedule(self):
        stamp = max(time.time(), self.state["next_run"])
        label = "Автоматическое развитие выключено"
        if self.options.get("enabled"):
            due = datetime.fromtimestamp(stamp)
            label = f"Следующий цикл {due.day:02}.{due.month:02} в {due.hour:02}:{due.minute:02}"
        self.status.set(self.stage or label)

    def change_interval(self, _event=None):
        index = self.interval.current()
        if index < 0:
            return
        options = dict(self.options, interval_minutes=INTERVALS_MINUTES[index])
        try:
            atomic_json_save(self.preferences, options)
        except OSError:
            self.interval.current(INTERVALS_MINUTES.index(self.options["interval_minutes"]))
            self.status.set("Не удалось сохранить интервал. Действует прежнее расписание.")
            return
        self.options = options
        reschedule(self.state, options["interval_minutes"])
        if not self.running:
            self.refresh_schedule()
            self.schedule()

    def schedule(self, delay=None):
        if self.timer:
            self.app.root.after_cancel(self.timer)
            self.timer = None
        if self.options.get("enabled") and not self.closed:
            wait = max(1, self.state["next_run"] - time.time())
            self.timer = self.app.root.after(delay or int(wait * 1000), self.tick)

    def tick(self):
        self.timer = None
        if self.state["next_run"] > time.time():
            self.schedule()
        else:
            self.start(scheduled=True)

    def configure(self):
        self.cancel.set()
        options = {k: var.get() for k, var in self.flags.items()}
        project = self.options.get("project", 1) if self.options.get("weekly") else self.app.workspace.project
        options.update(goal=self.goal.get().strip()[:500], project=project,
                       interval_minutes=self.options["interval_minutes"])
        self.goal.set(options["goal"])
        try:
            atomic_json_save(self.preferences, options)
        except OSError:
            options["enabled"] = False
            self.flags["enabled"].set(False)
            self.stage = "Ошибка сохранения параметров. Проверь права на папку данных."
        else:
            self.stage = ""
        if not (options.get("enabled") and options.get("updates")):
            self.app._install_on_exit = None
        self.options = options
        self.refresh()
        self.schedule(1000)

    def stop(self):
        self.flags["enabled"].set(False)
        self.configure()

    def close(self):
        self.closed = True
        self.cancel.set()
        self.schedule()
        if self.demand_dirty:
            try:
                atomic_json_save(self.path, self.state)
            except OSError:
                pass

    def observe(self, text):
        if self.options.get("enabled"):
            before = self.state["demand"].copy()
            observe(self.state, text)
            self.demand_dirty |= before != self.state["demand"]

    def _confirm_cycle(self, reason):
        self.confirming = True
        try:
            return messagebox.askokcancel(
                "Цикл сейчас",
                f"{reason or 'Недостаточно свободных ресурсов.'}\n\n"
                "Компьютер может замедлиться. Запустить один цикл сейчас? "
                "Для запуска по расписанию ограничения останутся в силе.",
                parent=self.app.root,
            )
        finally:
            self.confirming = False

    def start(self, scheduled=False):
        if self.running or self.closed:
            return
        if self.confirming:
            # A modal Tk dialog still dispatches scheduled callbacks.
            if scheduled:
                self.schedule(60000)
            return
        if not self.options.get("enabled"):
            self.status.set("Сначала включи автоматическое развитие.")
            return
        if busy(self.app, check_resources=scheduled):
            if scheduled:
                self.status.set("Жду снижения нагрузки или завершения текущей задачи. Повтор через минуту.")
                self.schedule(60000)
            else:
                self.status.set("Дождись завершения текущей задачи и повтори запуск.")
            return
        allow_gaming = False
        if not scheduled:
            governor = self.app.resource_governor
            snapshot = governor.last_snapshot
            allow_gaming = governor.gaming
            if allow_gaming or snapshot.throttled:
                reason = "Включён игровой режим." if allow_gaming else getattr(snapshot, "reason", "")
                if not self._confirm_cycle(reason):
                    return
                if self.closed or self.running or not self.options.get("enabled"):
                    return
                if busy(self.app, check_resources=False) or (governor.gaming and not allow_gaming):
                    self.status.set("Условия изменились. Повтори ручной запуск позже.")
                    return
            self.configure()
        if not self.options["enabled"]:
            return
        settings = {k: self.app.config.get(k) for k in
                    ("ollama_url", "ollama_model", "web_search_enabled", "offline_mode")}
        settings["ollama_profile"] = active_profile(self.app.config)
        settings["ollama_usage"] = lambda label: self.app.events.put(("ollama_usage", label))
        for role in MODEL_ROLES:
            key = f"developer_{role}_model"
            settings[key] = self.app.config.get(key, "")
        settings.update(self.options)
        root, updates = project_dir(), self.app._updates_directory()
        self.background(lambda snapshot, stop: cycle(snapshot, settings, root, self.folder, updates, stop,
                                                     progress=self.progress.put),
                        "Анализирую проект и проверяю изменения…", development=True, allow_gaming=allow_gaming)

    def background(self, task, message, development=False, *, allow_gaming=False):
        self.cancel = threading.Event()
        snapshot = copy.deepcopy(self.state)
        self.running = True
        self.status.set(message)
        if development:
            self.app.background_development_busy = True

        def worker():
            try:
                self.results.put((snapshot, task(snapshot, self.cancel.is_set), ""))
            except Exception as exc:
                self.results.put((snapshot, "", str(exc)[:300] or "Операция прервана."))

        threading.Thread(target=worker, daemon=True, name="ISH-Autonomy").start()
        self.app.root.after(100, self.poll, development, allow_gaming)

    def poll(self, development, allow_gaming=False):
        if self.closed:
            return
        if self.app._database_restore_in_progress or (
            development and self.app.resource_governor.gaming and not allow_gaming
        ):
            self.cancel.set()
        while not self.progress.empty():
            self.status.set(self.progress.get_nowait())
        if self.results.empty():
            self.app.root.after(150, self.poll, development, allow_gaming)
            return
        self.running = False
        if development:
            self.app.background_development_busy = False
        snapshot, result, error = self.results.get()
        if self.cancel.is_set():
            self.retire(snapshot, self.state)
            self.refresh()
            self.schedule(60000)
            return
        snapshot["demand"] = self.state["demand"]
        # A selection made while this job was running takes effect on its next cycle.
        reschedule(snapshot, self.options["interval_minutes"])
        if error and development:
            record(snapshot, "Ошибка цикла · " + error)
        try:
            if (development and self.options.get("weekly") and "неделя" in snapshot["skills"]
                    and not self.app._database_restore_in_progress):
                try:
                    if publish_week(snapshot, self.app.store.workspace, self.options["project"], int(time.time())):
                        self.app.workspace.refresh_docs()
                except Exception:
                    record(snapshot, "Не удалось записать план. Проверь выбранный проект.")
            if commit(self.path, snapshot, self.cancel.is_set):
                self.retire(self.state, snapshot)
                self.state = snapshot
                self.demand_dirty = False
                self.stage = ""
                self.refresh()
                if error or result:
                    self.show(error or result)
        except OSError:
            self.status.set("Ошибка сохранения. Новая версия не подключена.")
            self.schedule(60000)
            return
        self.schedule()

    def retire(self, old, new):
        if set(old["builds"]) - set(new["builds"]):
            threading.Thread(target=retire_archives, args=(self.folder, old["builds"], new["builds"]),
                             daemon=True).start()

    def retry(self):
        if self.running:
            return
        revised = dict(self.state, blocked=[], failures={}, last_code=0)
        self.save(revised)

    def save(self, revised):
        try:
            atomic_json_save(self.path, revised)
            self.retire(self.state, revised)
            self.state = revised
            self.refresh()
        except OSError:
            self.status.set("Не удалось сохранить журнал.")

    def undo(self):
        key = self.selected.get()
        if key and not self.running:
            revised = copy.deepcopy(self.state)
            rollback(revised, key)
            self.save(revised)

    def command(self, prompt):
        self.app.show_page("workshop")
        self.app._show_workshop_tab("autonomy")
        self.app.root.update_idletasks()
        offset = max(self.section.winfo_y(), self.output.winfo_rooty() - self.section.master.winfo_rooty() - 150)
        self.canvas.yview_moveto(offset / max(1, self.section.master.winfo_height()))
        parts = prompt.split(maxsplit=2)
        if len(parts) < 2:
            self.journal()
            return
        self.invoke(parts[1].casefold(), parts[2] if len(parts) > 2 else "")

    def invoke(self, key=None, value=None):
        key = key or self.selected.get()
        if self.running:
            self.status.set("Дождись завершения текущей операции.")
            return
        if key not in self.state["skills"]:
            self.status.set("Выбери подключённый навык. Список доступен в журнале.")
            return
        self.selected.set(key)
        if key == "неделя":
            value = weekly_text(self.app.store.workspace, self.app.workspace.project, int(time.time()))
        if key in ("excel", "csv") and not value:
            patterns = "*.xlsx" if key == "excel" else "*.csv *.tsv"
            path = filedialog.askopenfilename(parent=self.app.root, filetypes=[("Таблица", patterns)])
            if not path or self.running or self.closed:
                return

            def read(snapshot, stop):
                with Path(path).open("rb") as stream:
                    raw = stream.read(MAX_FILE + 1)
                return use_skill(snapshot, key, raw if key == "excel" else raw.decode("utf-8-sig"))
            self.background(read, "Читаю таблицу локально…")
        elif value is None or key == "excel":
            self.status.set(f"Введи в чате /иш {key} и текст для обработки." if key != "excel"
                            else "Запусти /иш excel без аргументов и выбери файл.")
        else:
            self.background(lambda snapshot, stop: use_skill(snapshot, key, value), "Обрабатываю локально…")
