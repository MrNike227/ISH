"""Qt project library, scheduler and plugin centre. SQLite writes stay on the GUI thread."""
from __future__ import annotations

import html
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from threading import Event

from PySide6.QtCore import QAbstractTableModel, QDateTime, QModelIndex, Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDateTimeEdit, QDialog, QFileDialog, QHeaderView,
    QInputDialog, QLabel, QLineEdit, QPlainTextEdit, QTableView, QTabWidget, QVBoxLayout, QWidget,
)

from ai_router import sensitive_text
from app_helpers import read_attachment
from attachments import DOCUMENTS, IMAGES
from qt_discord import DiscordPage, StatusLine, button, confirm, dialog, hint, row, text_view

PERIODS = {"Один раз": 0, "Каждый час": 3600, "Каждый день": 86400, "Каждую неделю": 604800}


class Rows(QAbstractTableModel):
    """The first field is the persistent key, remaining fields are display values."""
    def __init__(self, names, parent):
        super().__init__(parent)
        self.names = names
        self.items = []

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.items)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.names)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self.names[section]

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or index.row() >= len(self.items):
            return None
        value = self.items[index.row()][index.column() + 1]
        if role == Qt.ItemDataRole.DisplayRole:
            return value
        if role == Qt.ItemDataRole.ToolTipRole:
            return f"<span>{html.escape(str(value))}</span>"

    def replace(self, items):
        self.beginResetModel()
        self.items = items
        self.endResetModel()


class Table(QTableView):
    def __init__(self, names, widths):
        super().__init__()
        self.rows = Rows(names, self)
        self.setModel(self.rows)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setWordWrap(False)
        self.verticalHeader().hide()
        self.verticalHeader().setDefaultSectionSize(34)
        for column, width in enumerate(widths):
            if width:
                self.setColumnWidth(column, width)
            else:
                self.horizontalHeader().setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)

    def key(self):
        index = self.currentIndex()
        if index.isValid():
            return self.rows.items[index.row()][0]


def _documents(db, project, query):
    sql = "SELECT id,type,title,changed FROM materials WHERE project_id=?"
    params = [project]
    if query:
        sql += " AND instr(fold(title||' '||content),?)"
        params.append(query.casefold())
    return list(db.execute(sql + " ORDER BY changed DESC,id DESC", params))


def _read_documents(path, project, query, stop):
    # A worker must never use Store's GUI-thread connection or run schema migrations.
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.create_function("fold", 1, lambda text: str(text or "").casefold())
        db.set_progress_handler(stop.is_set, 1000)
        return _documents(db, project, query)


class WorkspacePage(QWidget):
    def __init__(self, window):
        super().__init__()
        self.app = window
        self.project = 1
        self.search_job = None
        self.search_stop = Event()
        self.search_delay = QTimer(self, singleShot=True, interval=220)
        self.search_delay.timeout.connect(self.refresh_docs)
        self.projects = QComboBox()
        self.projects.setMinimumContentsLength(20)
        self.projects.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.projects.activated.connect(self.select)
        self.header = QWidget()
        top = row(QLabel("Проект"), self.projects, button("+ Проект", self.new_project), None)
        top.setContentsMargins(0, 0, 0, 0)
        self.header.setLayout(top)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.header)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        self._build_docs(self._tab("База знаний"))
        self._build_schedule(self._tab("Планировщик"))
        self._build_plugins(self._tab("Центр плагинов"))
        self.discord = DiscordPage(window)
        self.tabs.addTab(self.discord, "Discord-бот")
        self.tabs.currentChanged.connect(self._tab_changed)
        self.refresh()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        if not window.smoke:
            self.timer.start(5000)

    def _tab(self, title):
        tab = QWidget()
        self.tabs.addTab(tab, title)
        layout = QVBoxLayout(tab)
        layout.setSpacing(10)
        return layout

    def _tab_changed(self, index):
        self.header.setVisible(index < 2)
        if index == 2:
            self.refresh_plugins()

    def open_tab(self, tab):
        self.tabs.setCurrentIndex({"docs": 0, "tasks": 1, "plugins": 2, "discord": 3}.get(tab, 0))

    def refresh(self):
        self.db = self.app.store.workspace
        self.projects.clear()
        for item in self.db.projects():
            self.projects.addItem(item["title"], item["id"])
        self.projects.setCurrentIndex(max(0, self.projects.findData(self.project)))
        self.select()

    def select(self):
        self.project = self.projects.currentData()
        self.query.clear()
        self.refresh_docs()
        self.refresh_tasks()

    def new_project(self):
        name, ok = QInputDialog.getText(self, "Новый проект", "Название")
        if ok:
            try:
                self.project = self.db.add_project(name)
                self.refresh()
            except (ValueError, sqlite3.IntegrityError):
                self.app.notify("Нужно непустое уникальное название проекта.")

    def _build_docs(self, layout):
        self.query = QLineEdit(placeholderText="Поиск по заголовкам и тексту материалов")
        self.query.setClearButtonEnabled(True)
        self.query.textChanged.connect(lambda: self.search_delay.start())
        self.query.returnPressed.connect(self.refresh_docs)
        layout.addLayout(row(self.query, button("+ Заметка", self.note, True),
                             button("+ Документ", self.import_doc)))
        self.docs = Table(("Тип", "Материал", "Изменён (UTC)"), (120, 0, 175))
        self.docs.doubleClicked.connect(self.edit_doc)
        layout.addWidget(self.docs)
        self.count = hint("")
        layout.addLayout(row(button("В чат", self.attach, True), button("Открыть", self.edit_doc),
                             button("Удалить", self.delete_doc), None, self.count))
        layout.addWidget(hint("Материалы хранятся на этом ПК. В чат попадёт только выбранный текст."))

    def refresh_docs(self):
        if self.db is not self.app.store.workspace:
            self.refresh()
            return
        self.search_delay.stop()
        self.search_stop.set()
        if self.search_job:
            self.search_job.cancel()
        project, db, query = self.project, self.db, self.query.text().strip()

        def display(items):
            if db is self.app.store.workspace and project == self.project and query == self.query.text().strip():
                self.docs.rows.replace(items)
                self.count.setText(f"Материалов · {len(items)}")

        self.docs.rows.replace([])
        path = Path(self.app.store.path)
        if str(path) == ":memory:" or self.app.smoke:
            display(_documents(db.db, project, query))
            return
        def failed(error):
            self.count.setText("Ошибка поиска")
            self.app.notify(f"Не удалось прочитать материалы. {error}")

        self.count.setText("Поиск…")
        stop = self.search_stop = Event()
        self.search_job = self.app.tasks.submit(
            "Поиск материалов", lambda: _read_documents(path, project, query, stop), display, failed)

    def current(self):
        if self.docs.key() is not None and self.db is self.app.store.workspace:
            doc = self.db.material(self.docs.key())
            if doc and doc["project_id"] == self.project:
                return doc
        self.app.notify("Выберите материал в таблице.")

    def note(self):
        self._edit(None)

    def edit_doc(self):
        doc = self.current()
        if doc:
            self._edit(doc)

    def _edit(self, doc):
        db, project = self.db, self.project
        title = QLineEdit(doc["title"] if doc else "", placeholderText="Заголовок")
        content = QPlainTextEdit(doc["content"] if doc else "", placeholderText="Текст материала")
        error = StatusLine()
        form = dialog(self, "Материал" if doc else "Новая заметка", [title, content, error], "Сохранить")
        while form.exec() == QDialog.DialogCode.Accepted and db is self.app.store.workspace:
            try:
                db.save(project, title.text(), content.toPlainText(), item=doc["id"] if doc else None)
                self.query.clear()
                self.refresh_docs()
                break
            except (ValueError, sqlite3.Error) as exc:
                error.setText(str(exc))
        form.deleteLater()

    def delete_doc(self):
        doc = self.current()
        if doc and confirm(self, "Удалить материал", f"Удалить «{doc['title']}» из проекта?"):
            self.db.remove(doc["id"])
            self.refresh_docs()

    def import_doc(self):
        path, _ = QFileDialog.getOpenFileName(self, "Документ", "", f"Материалы ({DOCUMENTS} {IMAGES})")
        if not path:
            return
        db, project, source = self.db, self.project, Path(path)

        def imported(text):
            if db is self.app.store.workspace:
                db.save(project, source.name, text, "Документ")
                if project == self.project:
                    self.query.clear()
                    self.refresh_docs()
                self.app.notify(f"Материал сохранён · {source.name}")

        self.app.notify("Извлекаю текст материала…")
        self.app.tasks.submit("Импорт документа", lambda: read_attachment(source), imported)

    def attach(self):
        doc = self.current()
        if doc and self.app.chat.attach_material(doc["title"], doc["content"]):
            self.app.show_page("chat")

    def _build_schedule(self, layout):
        self.action = QComboBox()
        self.action.addItems(["Напоминание", "Запись в журнал", "Исследование"])
        self.when = QDateTimeEdit(QDateTime.currentDateTime().addSecs(3600))
        self.when.setDisplayFormat("dd.MM.yyyy HH:mm")
        self.when.setCalendarPopup(True)
        self.repeat = QComboBox()
        self.repeat.addItems(list(PERIODS))
        self.body = QLineEdit(placeholderText="Текст задачи или запрос для поиска")
        self.body.returnPressed.connect(self.schedule)
        layout.addLayout(row(self.action, self.when, self.repeat, None))
        layout.addLayout(row(self.body, button("Запланировать", self.schedule, True)))
        self.tasks = Table(("Когда", "Действие", "Задача", "Повтор"), (150, 155, 0, 130))
        layout.addWidget(self.tasks)
        layout.addLayout(row(hint("Расписание действует, пока ИШ открыта."), None,
                             button("Удалить задачу", self.cancel)))

    def schedule(self):
        due = self.when.dateTime().toSecsSinceEpoch() // 60 * 60
        action, body = self.action.currentText(), self.body.text().strip()
        if due < time.time() - 60 or not body:
            self.app.notify("Введите текст задачи и выберите будущее время.")
            return
        if action == "Исследование" and sensitive_text(body):
            self.app.notify("Укажите тему исследования без паролей и ключей доступа.")
            return
        if action == "Исследование" and not confirm(
                self, "Интернет", "Текст задачи будет отправляться поисковой системе по расписанию. Продолжить?"):
            return
        self.db.schedule(self.project, action, body, due, PERIODS[self.repeat.currentText()])
        self.body.clear()
        self.refresh_tasks()

    def refresh_tasks(self):
        periods = {value: key for key, value in PERIODS.items()}
        items = []
        for task in self.db.tasks():
            if task["project_id"] == self.project:
                when = QDateTime.fromSecsSinceEpoch(task["due"]).toString("dd.MM.yyyy HH:mm")
                items.append((task["id"], when if task["active"] else "Завершено", task["action"],
                              task["body"], periods.get(task["interval"], "")))
        self.tasks.rows.replace(items)

    def cancel(self):
        key = self.tasks.key()
        if key is not None and confirm(self, "Расписание", "Удалить выбранную задачу и её повторы?"):
            self.db.cancel(key)
            self.refresh_tasks()

    def tick(self):
        app = self.app
        if app._database_restore_in_progress:
            return
        if self.timer.isActive():
            self.timer.setInterval(15000)
        if self.db is not app.store.workspace:
            self.refresh()
        web = (not app.config.get("offline_mode") and app.config.get("web_search_enabled", True)
               and app.config.get("smart_routing_preference") != "privacy"
               and not app.busy and not app.research_busy and not app.resource_governor.last_snapshot.throttled)
        task = self.db.claim(int(time.time()), web)
        if task is None:
            return
        self.refresh_tasks()
        if task["action"] == "Исследование":
            app.research.start_search(task["body"], automatic=True)
        elif task["action"] == "Напоминание":
            text_view(self, "Напоминание ИШ", task["body"])
        else:
            self.refresh_docs()
            app.notify("Запись добавлена в журнал проекта.")

    def _build_plugins(self, layout):
        layout.addLayout(row(button("+ Навык", self.new_skill, True), button("Импорт JSON", self.import_skill),
                             button("Шаблон Python", self.python_template), None, button("Обновить", self.refresh_plugins)))
        self.plugins = Table(("Тип", "Название", "Состояние"), (115, 0, 175))
        self.plugins.doubleClicked.connect(self.inspect)
        layout.addWidget(self.plugins)
        self.python_permission = button("", self.toggle_python)
        layout.addLayout(row(button("Вкл. / выкл.", self.toggle), button("Просмотр", self.inspect),
                             button("Удалить навык", self.delete_skill), None, self.python_permission))
        layout.addWidget(hint("Плагины Python выполняются с правами текущего пользователя. Проверьте код перед запуском."))

    def refresh_plugins(self):
        manager = self.app.plugin_manager
        self.python_permission.setText("Запретить Python" if manager.enabled_python else "Разрешить Python")
        items = [(skill["_file"], "Навык", skill["name"], "Включён" if skill.get("enabled", True) else "Выключен")
                 for skill in manager.list_skills()]
        for path in sorted(manager.plugins_dir.glob("*.py")):
            if not path.name.startswith("_"):
                state = "Выключен" if path.name in manager.disabled else "Включён" if manager.enabled_python else "Python отключён"
                items.append((path.name, "Python", path.name, state))
        self.plugins.rows.replace(items)

    def toggle_python(self):
        manager = self.app.plugin_manager
        enabled = not manager.enabled_python
        if enabled and not confirm(self, "Python", "Разрешить выполнение всех включённых Python-плагинов "
                                   "с правами текущего пользователя? Проверьте их исходный код заранее."):
            return
        if self.app.save_config({"plugins_enabled": enabled}) is not False:
            manager.enabled_python = enabled
            self.refresh_plugins()

    def toggle(self):
        name, manager = self.plugins.key(), self.app.plugin_manager
        if not name:
            return
        try:
            if name.endswith(".py"):
                enable = name in manager.disabled
                if enable and not confirm(self, "Python", f"Код {name} проверен и ему можно доверять?"):
                    return
                manager.set_plugin_enabled(name, enable)
            else:
                item = next(i for i in manager.list_skills() if i["_file"] == name)
                manager.set_skill_enabled(name, not item.get("enabled", True))
        except (OSError, ValueError, StopIteration):
            self.app.notify("Не удалось изменить состояние файла.")
        self.refresh_plugins()

    def inspect(self):
        name, manager = self.plugins.key(), self.app.plugin_manager
        if name:
            folder = manager.plugins_dir if name.endswith(".py") else manager.skills_dir
            try:
                text_view(self, name, (folder / name).read_text(encoding="utf-8"))
            except (OSError, UnicodeError) as exc:
                self.app.notify(str(exc))

    def new_skill(self):
        name = QLineEdit(placeholderText="Название", maxLength=80)
        trigger = QLineEdit(placeholderText="Когда применять", maxLength=120)
        content = QPlainTextEdit(placeholderText="Инструкции для ИШ · до 3000 символов")
        error = StatusLine()
        form = dialog(self, "Новый навык", [name, trigger, content, error], "Создать")
        while form.exec() == QDialog.DialogCode.Accepted:
            body = content.toPlainText().strip()
            if name.text().strip() and 0 < len(body) <= 3000:
                try:
                    self.app.plugin_manager.create_skill(name.text(), trigger.text(), body)
                    self.refresh_plugins()
                    break
                except OSError as exc:
                    error.setText(str(exc))
            else:
                error.setText("Нужно название и инструкция до 3000 символов.")
        form.deleteLater()

    def import_skill(self):
        path, _ = QFileDialog.getOpenFileName(self, "Импорт навыка", "", "Навык (*.json)")
        if not path:
            return
        try:
            item = json.loads(Path(path).read_text(encoding="utf-8-sig"))
            if not all(isinstance(item[k], str) and item[k].strip() for k in ("name", "instructions")):
                raise ValueError("Отсутствует название или инструкция.")
            manager = self.app.plugin_manager
            manager.create_skill(item["name"], str(item.get("trigger", "")), item["instructions"], enabled=False)
            self.refresh_plugins()
            self.app.notify("Навык импортирован и отключён. Проверьте его перед включением.")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self.app.notify(f"Не удалось импортировать навык. {exc}")

    def delete_skill(self):
        name = self.plugins.key()
        if name and name.endswith(".json") and confirm(self, "Навыки", f"Удалить навык {name}?"):
            try:
                self.app.plugin_manager.delete_skill(name)
                self.refresh_plugins()
            except (OSError, ValueError) as exc:
                self.app.notify(str(exc))

    def python_template(self):
        name, ok = QInputDialog.getText(self, "Шаблон плагина", "Имя модуля")
        if ok and name.strip():
            try:
                manager = self.app.plugin_manager
                path = manager.create_python_plugin_template(name)
                manager.set_plugin_enabled(path.name, False)
                self.refresh_plugins()
                self.app.notify(f"Создан отключённый плагин · {path}")
            except (OSError, ValueError) as exc:
                self.app.notify(str(exc))

    def can_close(self):
        return self.discord.can_close()

    def shutdown(self):
        self.timer.stop()
        self.search_delay.stop()
        self.search_stop.set()
        if self.search_job:
            self.search_job.cancel()
        self.discord.shutdown()
