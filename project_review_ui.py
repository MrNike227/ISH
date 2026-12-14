"""Non-blocking workshop review with evidence for each finding and explicit actions."""
from __future__ import annotations

import hashlib
import json
import queue
import threading
import tkinter as tk
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tkinter import ttk

from change_history import list_changes, rollback_change
from module_dependency_analyzer import _is_link
from project_review import review_project
from regression_tests import generate_regression_tests
from self_improvement import editable_project_files, project_dir
from ui_dialogs import messagebox


@dataclass
class Entry:
    title: str
    label: str
    detail: str
    action: str = ""
    target: str = ""


def _proposal_info(path: Path) -> dict:
    if _is_link(path) or not path.is_file() or path.stat().st_size > 2_000_000:
        return {}
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    return raw if isinstance(raw, dict) else {}


def history_rows(root: Path, updates: Path) -> list[Entry]:
    entries = []
    for row in list_changes(root):
        when = datetime.fromisoformat(row["date"]).astimezone().strftime("%Y-%m-%d %H:%M:%S")
        kind = "Откат" if row["undo_of"] else "Применено"
        detail = (f"{kind} · {when}\n{row['path']}\n\nSHA-256 до изменения\n{row['before']}"
                  f"\n\nSHA-256 после изменения\n{row['after']}")
        entries.append((row["date"], Entry(row["path"], f"{when} · {kind}", detail, "Откатить", row["id"])))
    proposals = updates / "Proposals"
    if proposals.is_dir() and not _is_link(proposals):
        for folder in proposals.iterdir():
            if folder.name.startswith(".") or _is_link(folder) or not folder.is_dir():
                continue
            try:
                meta = _proposal_info(folder / "manifest.json")
                if not meta:
                    continue
                report = _proposal_info(folder / "test_report.json")
                date = str(meta.get("created_at", ""))
                when = datetime.fromisoformat(date).astimezone().strftime("%Y-%m-%d %H:%M:%S")
                label = "Без проверки" if not report else ("Тесты прошли" if report.get("passed") else "Ошибка проверки")
                perf = report.get("performance", {})
                files = "\n".join(str(f["path"]) for f in meta["files"])
                timings = "\n".join(f"{r['name']}  ·  {r['before_ms']:.2f} → {r['after_ms']:.2f} мс"
                                    for r in perf.get("tests", [])[:20])
                detail = (f"Предложение · {label} · {when}\n{folder}\n\n{files}\n\n"
                          f"{report.get('error', '')}\n{perf.get('summary', '')}\n{timings}")
                entries.append((date, Entry(str(meta["title"]), f"{when} · Предложение", detail)))
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
    return [entry for _, entry in sorted(entries, key=lambda pair: pair[0], reverse=True)]


def review_rows(report: dict, editable: set[str]) -> dict[str, list[Entry]]:
    modules, duplicates, dependencies, ideas = [], [], [], []
    for path, data in report["modules"].items():
        imports, consumers = data["imports"], data["consumers"]
        detail = (path + "\n\nИмпортирует\n" + ("\n".join(imports) or "—")
                  + "\n\nИспользуется в\n" + ("\n".join(consumers) or "—"))
        modules.append(Entry(path, f"Импортов {len(imports)} · Потребителей {len(consumers)}", detail,
                             "Выбрать модуль" if path in editable else "", path))
    for group in report["duplicates"]:
        sites = "\n".join(f"{r['path']} · строки {r['line']}–{r['end']} · {r['name']}" for r in group)
        duplicates.append(Entry(group[0]["name"], f"Совпадений {len(group)}", sites))
    for item in report["dependencies"]:
        requirement = f"{item['package']} · {item['required']}"
        detail = (f"{report['environment']}\n\nПакет — {item['package']}\nОграничение — {item['required']}"
                  f"\nВерсия — {item['version']}\nТребуется для {item['origin']}\n\n{item['status']}")
        dependencies.append(Entry(requirement, f"{item['version']} · {item['status']}", detail))
    for idea in report["suggestions"]:
        path = idea["path"]
        ideas.append(Entry(idea["title"], path, idea["task"], "В задание" if path in editable else "", path))
    return {"Связи модулей": modules, "Дубликаты": duplicates, "Зависимости": dependencies,
            "Архитектура": ideas, "Ограничения анализа": [Entry(w, "Статический анализ", w) for w in report["warnings"]]}


class ProjectReviewWindow:
    """All analysis, including reading installed package metadata, runs off the Tk thread."""

    def __init__(self, app, section: str):
        self.app = app
        self.root = project_dir()
        self.window = tk.Toplevel(app.root)
        win = self.window
        win.title("ISH · Саморазвитие")
        win.transient(app.root)
        win.geometry(f"{min(920, win.winfo_screenwidth()-48)}x{min(650, win.winfo_screenheight()-90)}")
        win.minsize(540, 430)
        win.bind("<Escape>", lambda _event: win.destroy())
        frame = ttk.Frame(win, style="Panel.TFrame", padding=14)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(2, weight=3)
        frame.rowconfigure(3, weight=2)
        top = ttk.Frame(frame, style="Panel.TFrame")
        top.grid(row=0, column=0, sticky="ew")
        self.section = tk.StringVar(value=section)
        choices = ("Связи модулей", "Дубликаты", "Зависимости", "Архитектура",
                   "Ограничения анализа", "Регрессионные тесты", "История")
        selector = ttk.Combobox(top, state="readonly", values=choices, textvariable=self.section, width=25)
        selector.pack(side="left")
        selector.bind("<<ComboboxSelected>>", lambda _: self.select())
        self.refresh = ttk.Button(top, text="Обновить", command=self.reload)
        self.refresh.pack(side="right")
        self.status = tk.StringVar()
        caption = ttk.Label(frame, style="MutedPanel.TLabel", textvariable=self.status, wraplength=680)
        caption.grid(row=1, column=0, sticky="ew", pady=(10, 8))
        frame.bind("<Configure>", lambda e: caption.configure(wraplength=max(200, e.width - 36)))
        container = ttk.Frame(frame, style="Panel.TFrame")
        container.grid(row=2, column=0, sticky="nsew")
        self.table = ttk.Treeview(container, columns=("name", "summary"), show="headings", selectmode="browse", height=5)
        for key, title in (("name", "Элемент"), ("summary", "Сведения")):
            self.table.heading(key, text=title, anchor="w")
            self.table.column(key, width=240, minwidth=160)
        scroll = ttk.Scrollbar(container, command=self.table.yview)
        scroll.pack(side="right", fill="y")
        self.table.configure(yscrollcommand=scroll.set)
        self.table.pack(fill="both", expand=True)
        self.table.bind("<<TreeviewSelect>>", lambda _: self.show_detail())
        bottom = ttk.Frame(frame, style="Panel.TFrame")
        bottom.grid(row=3, column=0, sticky="nsew", pady=10)
        self.detail = tk.Text(bottom, height=6, width=1, wrap="word", borderwidth=0, padx=10, pady=8,
                              font=(app.font_family, 10), state="disabled")
        scroll = ttk.Scrollbar(bottom, command=self.detail.yview)
        scroll.pack(side="right", fill="y")
        self.detail.configure(yscrollcommand=scroll.set)
        self.detail.pack(fill="both", expand=True)
        app._install_text_clipboard_menu(self.detail, readonly=True)
        actions = ttk.Frame(frame, style="Panel.TFrame")
        actions.grid(row=4, column=0, sticky="ew")
        ttk.Button(actions, text="Закрыть", command=win.destroy).pack(side="left")
        self.action = ttk.Button(actions, style="Accent.TButton", command=self.perform)
        self.rows = {}
        self.notes = {}
        self.current = None
        self.loading = False
        self.select()

    def reload(self) -> None:
        self.rows.clear()
        self.select()

    def select(self) -> None:
        self.table.delete(*self.table.get_children())
        self.show_detail()
        if self.loading:
            return
        section = self.section.get()
        if section == "Регрессионные тесты" and getattr(self, "test_target", None) != self.app.improve_target_var.get():
            self.rows.pop(section, None)
        if section in self.rows:
            entries = self.rows[section]
            self.status.set(f"Записей — {len(entries)}. {self.notes.get(section, '')}")
            for i, entry in enumerate(entries):
                self.table.insert("", "end", iid=str(i), values=(entry.title, entry.label))
            if entries:
                self.table.selection_set("0")
            return
        updates = self.app._updates_directory()
        self.loading = True
        self.refresh.configure(state="disabled")
        self.status.set("Собираю данные проекта…")
        result = queue.Queue()
        target = self.app.improve_target_var.get()

        def run():
            try:
                if section == "История":
                    data = {section: history_rows(self.root, updates)}
                    notes = {section: "Откат доступен для применённых локально правок этой мастерской."}
                elif section == "Регрессионные тесты":
                    source = self.app._proposal_sources_for_target(self.root, target)[target]
                    tests = generate_regression_tests(target, source)
                    data = {section: [Entry(target, "Предварительный просмотр", tests, "Сохранить в Updates", target)] if tests else []}
                    notes = {section: ("Код создан без запуска модуля. Проверь тесты перед использованием."
                                       if tests else f"В {target} нет поддерживаемых открытых функций и методов.")}
                else:
                    report = review_project(self.root)
                    data = review_rows(report, set(editable_project_files()))
                    issues = sum(row["status"] != "совместимо" for row in report["dependencies"])
                    notes = {
                        "Связи модулей": f"Групп циклических импортов — {len(report['cycles'])}. "
                                         f"Предупреждений — {len(report['warnings'])}. Учтены статические импорты.",
                        "Дубликаты": "Сравниваются тела функций без комментариев и строк документации.",
                        "Зависимости": f"{report['environment']}. Требуют внимания — {issues}.",
                        "Архитектура": "Передай выбранное предложение в задание для подготовки diff.",
                    }
                result.put((data, notes, ""))
            except Exception as exc:
                result.put(({}, {}, str(exc)))

        def finish():
            try:
                data, notes, error = result.get_nowait()
            except queue.Empty:
                self.window.after(80, finish)
                return
            self.loading = False
            self.refresh.configure(state="normal")
            if section == "Регрессионные тесты":
                self.test_target = target
            self.rows.update(data)
            self.notes.update(notes)
            if error and self.section.get() == section:
                self.status.set(f"Не удалось получить данные. {error}")
            else:
                self.select()

        threading.Thread(target=run, daemon=True).start()
        self.window.after(80, finish)

    def show_detail(self):
        selected = self.table.selection()
        entries = self.rows.get(self.section.get(), [])
        self.current = entries[int(selected[0])] if selected and entries else None
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        if self.current:
            self.detail.insert("1.0", self.current.detail)
        self.detail.configure(state="disabled")
        if self.current and self.current.action:
            self.action.configure(text=self.current.action)
            self.action.pack(side="right")
        else:
            self.action.pack_forget()

    def perform(self):
        entry = self.current
        if not entry or not entry.action:
            return
        try:
            if entry.action == "Откатить":
                if messagebox.askyesno("Откат изменения", f"Вернуть {entry.title} к состоянию до этой правки? "
                                      "Текущая версия сохранится в истории.", parent=self.window):
                    rollback_change(self.root, entry.target)
                    self.app.improve_status_var.set(f"Восстановлен файл {entry.title}.")
                    self.reload()
            elif entry.action == "Сохранить в Updates":
                folder = self.app._updates_directory() / "RegressionTests"
                if folder.exists() and _is_link(folder):
                    raise ValueError("Папка тестов не должна быть ссылкой.")
                folder.mkdir(parents=True, exist_ok=True)
                name = hashlib.sha256(entry.detail.encode()).hexdigest()[:12]
                path = folder / f"test_{Path(entry.target).stem}_{name}.py"
                with path.open("x", encoding="utf-8") as stream:
                    stream.write(entry.detail)
                self.status.set(f"Сохранено в {path}")
            else:
                if entry.action == "В задание":
                    prompt = self.app.improve_prompt_box
                    if prompt.get("1.0", "end").strip() and not messagebox.askyesno(
                        "Задание", "Заменить текущее описание выбранным предложением?", parent=self.window,
                    ):
                        return
                    self.app._assign_workshop_task(entry.target, entry.detail)
                else:
                    self.app.improve_file_mode.set(entry.target)
                    self.app._file_mode_changed()
                self.app._show_workshop_tab("task")
                self.app._pending_verified_suggestion = None
                self.window.destroy()
        except (OSError, ValueError, RuntimeError) as exc:
            messagebox.showerror("Саморазвитие", str(exc), parent=self.window)
