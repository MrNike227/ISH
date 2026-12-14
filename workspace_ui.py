"""Independent Tk views for project documents, scheduled actions and extensions."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, ttk

from app_helpers import read_attachment
from attachments import DOCUMENTS, IMAGES, Draft, text_dialog
from discord_studio import DiscordStudio
from ui_dialogs import messagebox, simpledialog


def row(parent):
    frame = ttk.Frame(parent)
    frame.pack(fill="x", pady=5)
    return frame


def button(parent, text, callback, primary=False):
    style = "Accent.TButton" if primary else "Ghost.TButton"
    ttk.Button(parent, text=text, style=style, width=0, command=callback).pack(side="left", padx=(0, 5))


def table(parent, columns):
    frame = ttk.Frame(parent)
    frame.pack(fill="both", expand=True, pady=8)
    view = ttk.Treeview(frame, columns=list(columns), show="headings", selectmode="browse", height=2)
    for name, width in columns.items():
        view.column(name, width=width, minwidth=40)
        view.heading(name, text=name, anchor="w")
    scroll = ttk.Scrollbar(frame, command=view.yview)
    view.configure(yscrollcommand=scroll.set)
    scroll.pack(side="right", fill="y")
    view.pack(expand=True, fill="both")
    return view


PERIODS = {"Один раз": 0, "Каждый час": 3600, "Каждый день": 86400, "Каждую неделю": 604800}


class WorkspaceView:
    def __init__(self, app, page):
        self.app = app
        self.db = app.store.workspace
        self.project = 1
        self.heading = ttk.Label(page, text="Рабочее пространство", style="PageTitle.TLabel")
        self.heading.pack(anchor="w", pady=(0, 6))
        header = row(page)
        self.projects = ttk.Combobox(header, state="readonly", width=28)
        self.projects.pack(side="left", padx=(0, 8))
        self.projects.bind("<<ComboboxSelected>>", self.select)
        button(header, "+ Проект", self.new_project)
        notebook = ttk.Notebook(page)
        notebook.pack(fill="both", expand=True, pady=8)
        self.tabs = notebook
        docs, tasks, plugins = [ttk.Frame(notebook, padding=12) for _ in range(3)]
        for tab, name in [(docs, "База знаний"), (tasks, "Планировщик"), (plugins, "Центр плагинов")]:
            notebook.add(tab, text=name)
        discord = ttk.Frame(notebook, padding=8)
        notebook.add(discord, text="Discord-бот")
        self.discord = DiscordStudio(app, discord)

        def switch_workspace(_event):
            # A bot is a local folder, independent of the selected knowledge base.
            if notebook.select() == str(discord):
                header.pack_forget()
                self.heading.configure(text="Студия Discord-ботов")
            elif not header.winfo_manager():
                header.pack(fill="x", pady=5, before=notebook)
                self.heading.configure(text="Рабочее пространство")

        notebook.bind("<<NotebookTabChanged>>", switch_workspace, add="+")
        self.query = tk.StringVar()
        bar = row(docs)
        ttk.Label(bar, text="Поиск").pack(side="left", padx=5)
        ttk.Entry(bar, textvariable=self.query, width=6).pack(side="left", expand=True, fill="x", padx=6)
        button(bar, "+ Заметка", self.note, True)
        button(bar, "+ Документ", self.import_doc)
        self.docs = table(docs, {"Тип": 110, "Материал": 260, "Изменён (UTC)": 145})
        self.query.trace_add("write", self.refresh_docs)
        self.docs.bind("<Double-1>", self.edit_doc)
        actions = row(docs)
        button(actions, "В чат", self.attach, True)
        button(actions, "Открыть", self.edit_doc)
        button(actions, "Удалить", self.delete_doc)
        ttk.Label(docs, text="Материалы хранятся на ПК. В чат попадёт только выбранный текст.",
                  wraplength=500).pack(anchor="w", pady=6)

        bar = row(tasks)
        self.action = ttk.Combobox(bar, state="readonly", width=18,
            values=["Напоминание", "Запись в журнал", "Исследование"])
        self.action.current(0)
        self.action.pack(side="left")
        self.when = ttk.Entry(bar, width=18)
        self.when.insert(0, datetime.fromtimestamp(time.time() + 3600).strftime("%Y-%m-%d %H:%M"))
        self.when.pack(side="left", padx=5)
        self.repeat = ttk.Combobox(bar, state="readonly", width=16, values=list(PERIODS))
        self.repeat.current(0)
        self.repeat.pack(side="left")
        bar = row(tasks)
        self.body = ttk.Entry(bar)
        self.body.pack(side="left", fill="x", expand=True, padx=(0, 5))
        button(bar, "Запланировать", self.schedule, True)
        self.tasks = table(tasks, {"Локальное время": 148, "Действие": 120, "Задача": 190, "Повтор": 115})
        button(row(tasks), "Удалить задачу", self.cancel)
        ttk.Label(tasks, text="Формат даты ГГГГ-ММ-ДД ЧЧ:ММ. Задачи выполняются, пока ISH открыт. "
            "Пропущенные срабатывания объединяются в одно.", wraplength=520).pack(anchor="w")
        self.plugins = table(plugins, {"Тип": 90, "Расширение": 250, "Статус": 165})
        bar = row(plugins)
        button(bar, "Вкл / выкл", self.toggle, True)
        button(bar, "Код", self.inspect)
        button(bar, "Импорт навыка", self.import_skill)
        button(bar, "Обновить", self.refresh_plugins)
        bar = row(plugins)
        button(bar, "Создать навык", self.app.create_skill)
        button(bar, "Шаблон Python", self.app.create_python_plugin)
        button(bar, "Управление", lambda: app.open_workshop_skills())
        ttk.Label(plugins, text="Расширения Python требуют общего разрешения в «Навыках». "
            "Включай только проверенные файлы.", wraplength=500).pack(anchor="w", pady=6)
        self.refresh()
        self.app.root.after(5000, self.tick)

    def refresh(self):
        self.db = self.app.store.workspace
        self.project_ids = {r["title"]: r["id"] for r in self.db.projects()}
        self.projects.configure(values=list(self.project_ids))
        if self.project not in self.project_ids.values():
            self.project = 1
        self.projects.current(list(self.project_ids.values()).index(self.project))
        self.refresh_docs()
        self.refresh_tasks()
        self.refresh_plugins()

    def select(self, event):
        self.project = self.project_ids[self.projects.get()]
        self.query.set("")
        self.refresh_tasks()

    def new_project(self):
        title = simpledialog.askstring("Новый проект", "Название", parent=self.app.root)
        if title:
            try:
                self.project = self.db.add_project(title)
                self.query.set("")
                self.refresh()
            except (ValueError, sqlite3.IntegrityError):
                messagebox.showwarning("Проекты", "Задай непустое уникальное название.")

    def refresh_docs(self, *_):
        self.docs.delete(*self.docs.get_children())
        for item in self.db.search(self.project, self.query.get()):
            self.docs.insert("", "end", iid=item["id"], values=(item["type"], item["title"], item["changed"]))

    def note(self):
        title = simpledialog.askstring("Заметка", "Заголовок", parent=self.app.root)
        if title and title.strip():
            content = text_dialog(self.app.root, title, "", "Сохранить")
            if content and content.strip():
                self.db.save(self.project, title, content)
                self.query.set("")

    def current(self):
        selected = self.docs.selection()
        return self.db.material(selected[0]) if selected else None

    def edit_doc(self, event=None):
        doc = self.current()
        if doc:
            content = text_dialog(self.app.root, doc["title"], doc["content"], "Сохранить")
            if content and content.strip():
                self.db.save(self.project, doc["title"], content, item=doc["id"])
                self.refresh_docs()

    def delete_doc(self):
        doc = self.current()
        if doc and messagebox.askyesno("Материалы", "Удалить материал из проекта?"):
            self.db.remove(doc["id"])
            self.refresh_docs()

    def import_doc(self):
        path = filedialog.askopenfilename(filetypes=[("Материалы", DOCUMENTS + " " + IMAGES)])
        if not path:
            return
        db, project = self.db, self.project
        def read():
            try:
                value = read_attachment(Path(path))
                self.app.events.put(("material", (db, project, Path(path).name, value, "")))
            except Exception as exc:
                self.app.events.put(("material", (db, project, "", "", str(exc))))
        self.app._set_status("Извлекаю текст материала…")
        threading.Thread(target=read, daemon=True).start()

    def imported(self, data):
        db, project, name, content, error = data
        if db is not self.app.store.workspace:
            return
        if error:
            messagebox.showerror("Импорт", error)
        else:
            db.save(project, name, content, "Документ")
            self.refresh_docs()
            self.app._set_status(f"Материал сохранён · {name}")

    def attach(self):
        doc = self.current()
        if not doc:
            return
        draft = self.app.drafts.setdefault(self.app.current_chat_id, Draft())
        if draft.busy or len(draft.files) >= 10:
            self.app._set_status("Дождись завершения обработки или освободи место во вложениях.")
            return
        draft.files.append((doc["title"], doc["content"], None))
        self.app._sync_draft()
        self.app.show_page("chat")

    def schedule(self):
        try:
            due = datetime.strptime(self.when.get(), "%Y-%m-%d %H:%M").timestamp()
            if due < time.time() - 60:
                raise ValueError("Укажи будущее время.")
            if self.action.get() == "Исследование" and not messagebox.askyesno("Интернет",
                    "Текст задачи будет отправляться поисковой системе по расписанию. Продолжить?"):
                return
            self.db.schedule(self.project, self.action.get(), self.body.get(), due, PERIODS[self.repeat.get()])
            self.body.delete(0, "end")
            self.refresh_tasks()
        except (ValueError, OverflowError, OSError):
            messagebox.showerror("Задача", "Проверь текст и время в формате ГГГГ-ММ-ДД ЧЧ:ММ.")

    def refresh_tasks(self):
        self.tasks.delete(*self.tasks.get_children())
        for task in self.db.tasks():
            if task["project_id"] == self.project:
                when = datetime.fromtimestamp(task["due"]).strftime("%d.%m.%Y %H:%M") if task["active"] else "Завершено"
                period = next((name for name, sec in PERIODS.items() if sec == task["interval"]), "")
                self.tasks.insert("", "end", iid=task["id"], values=(when, task["action"], task["body"], period))

    def cancel(self):
        if self.tasks.selection():
            self.db.cancel(self.tasks.selection()[0])
            self.refresh_tasks()

    def tick(self):
        app = self.app
        try:
            if app._database_restore_in_progress:
                return
            if self.db is not app.store.workspace:
                self.refresh()
            web = (not app.config.get("offline_mode") and app.config.get("web_search_enabled", True)
                   and not app.research_busy and not app.resource_governor.last_snapshot.throttled)
            task = self.db.claim(int(time.time()), web)
            if task is None:
                return
            self.refresh_tasks()
            if task["action"] == "Исследование":
                app.research_busy = True
                threading.Thread(target=app._research_worker, args=(task["body"], True), daemon=True).start()
            elif task["action"] == "Напоминание":
                messagebox.showinfo("Напоминание ISH", task["body"])
            else:
                self.refresh_docs()
                app._set_status("Запись добавлена в журнал проекта")
        finally:
            app.root.after(15000, self.tick)

    def refresh_plugins(self):
        self.plugins.delete(*self.plugins.get_children())
        manager = self.app.plugin_manager
        for item in manager.list_skills():
            state = "Включён" if item.get("enabled", True) else "Выключен"
            self.plugins.insert("", "end", iid=item["_file"], values=("Навык", item["name"], state))
        for path in sorted(manager.plugins_dir.glob("*.py")):
            if path.name.startswith("_"):
                continue
            state = "Выключен" if path.name in manager.disabled else "Включён" if manager.enabled_python else "Python отключён"
            self.plugins.insert("", "end", iid=path.name, values=("Python", path.name, state))

    def toggle(self):
        if not self.plugins.selection():
            return
        name = self.plugins.selection()[0]
        manager = self.app.plugin_manager
        try:
            if name.endswith(".py"):
                enable = name in manager.disabled
                if enable and not messagebox.askyesno("Python", "Этот код проверен и ему можно доверять?"):
                    return
                manager.set_plugin_enabled(name, enable)
            else:
                item = next(i for i in manager.list_skills() if i["_file"] == name)
                manager.set_skill_enabled(name, not item.get("enabled", True))
            self.app._refresh_skill_list()
        except (OSError, ValueError, StopIteration):
            messagebox.showerror("Расширения", "Не удалось изменить состояние файла.")
        self.refresh_plugins()

    def inspect(self):
        if self.plugins.selection():
            name = self.plugins.selection()[0]
            manager = self.app.plugin_manager
            folder = manager.plugins_dir if name.endswith(".py") else manager.skills_dir
            try:
                text_dialog(self.app.root, name, (folder / name).read_text(encoding="utf-8"), "Закрыть", False)
            except (OSError, UnicodeError) as exc:
                messagebox.showerror("Файл", str(exc))

    def import_skill(self):
        filename = filedialog.askopenfilename(filetypes=[("Навык JSON", "*.json")])
        if not filename:
            return
        try:
            item = json.loads(Path(filename).read_text(encoding="utf-8-sig"))
            if not all(isinstance(item[k], str) and item[k].strip() for k in ("name", "instructions")):
                raise ValueError("Отсутствует название или инструкция")
            manager = self.app.plugin_manager
            path = manager.create_skill(item["name"], str(item.get("trigger", "")), item["instructions"])
            manager.set_skill_enabled(path.name, False)
            self.app._refresh_skill_list()
            self.refresh_plugins()
        except (OSError, ValueError, KeyError, TypeError) as exc:
            messagebox.showerror("Импорт навыка", str(exc))
