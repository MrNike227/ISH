"""Manage the same paired facts and metadata used to build the chat context."""
from __future__ import annotations

import re
import sqlite3

from PySide6.QtCore import QSortFilterProxyModel, QStringListModel, Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QFormLayout, QHBoxLayout, QInputDialog, QLabel,
    QLineEdit, QListView, QMessageBox, QPlainTextEdit, QPushButton, QTabWidget,
    QVBoxLayout, QWidget,
)

from intelligent_memory import (
    MAX_MEMORY_TEXT, add_or_update_memory, edit_memory_entry, relevance_label,
)
from project_memory import chat_project, read_records, remember_chat, set_chat_project, write_records


def _scopes(store):
    yield "Личная память · без проекта", None
    if store is not None:
        for record in store.workspace.projects():
            yield "Проект · " + record["title"], record["id"]


def _choose_project(chat):
    cid, store = chat.current_id, chat.store
    current, _ = chat_project(store, cid)
    scopes = dict(_scopes(store))
    label, ok = QInputDialog.getItem(chat, "Память диалога", "Выберите проект или личную память",
                                     list(scopes), list(scopes.values()).index(current), False)
    if not ok or cid != chat.current_id or chat._private() or chat.generation:
        return
    project = scopes[label]
    if project == current:
        return
    if store.get_message_page(cid, limit=1) or chat.input.toPlainText() or chat.drafts.get(cid):
        if QMessageBox.question(
            chat, "Память диалога", "Создать новый диалог для выбранной памяти? "
            "Сообщения и вложения останутся в прежней беседе.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        chat.new_chat()
    try:
        set_chat_project(store, chat.current_id, project)
    except (ValueError, sqlite3.Error):
        chat.host.notify("Не удалось выбрать проект. Проверьте проект и диалог.")
        return
    chat.refresh()
    chat.host.notify(label)


def _correct(chat):
    cid = chat.current_id
    _, title = chat_project(chat.store, cid)
    label = "Память проекта «" + title + "»" if title else "Личная память"
    text, ok = QInputDialog.getMultiLineText(
        chat, "Запомнить исправление", label + "\nВведите правильный факт и его тему. "
        "Сохранится только ваш текст.")
    if not ok or cid != chat.current_id:
        return
    if not 0 < len(text.strip()) <= MAX_MEMORY_TEXT:
        chat.host.notify(f"Введите от 1 до {MAX_MEMORY_TEXT} знаков.")
        return
    result = remember_chat(chat.host, cid, text, correction=True)
    if result != "error":
        chat.host.notify({"disabled": "Для памяти нужен обычный диалог.",
                          "blocked": "Чувствительные данные не сохраняются.",
                          "superseded": "Исправление заменило прежнее значение."}.get(
                              result, "Исправление сохранено. Проверить его можно в разделе «Память»."))


def add_memory_actions(menu, chat):
    if chat._private():
        return
    menu.addAction("Выбрать проект для диалога…", lambda: _choose_project(chat)).setEnabled(not chat.generation)
    menu.addAction("Запомнить исправление…", lambda: _correct(chat)).setEnabled(not chat.generation)
    menu.addSeparator()


class MemoryPage(QWidget):
    def __init__(self, window):
        super().__init__()
        self.host = window
        self.tabs = QTabWidget()
        layout = QVBoxLayout(self)
        layout.addWidget(self.tabs)
        records, settings = QWidget(), QWidget()
        self.tabs.addTab(records, "Записи")
        self.tabs.addTab(settings, "Настройки памяти")
        box = QVBoxLayout(records)
        row = QHBoxLayout()
        self.scope = QComboBox()
        self.scope.setAccessibleName("Раздел памяти")
        self.scope.setMinimumContentsLength(17)
        self.scope.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.scope.activated.connect(self._scope_changed)
        row.addWidget(self.scope)
        self.query = QLineEdit(placeholderText="Найти запись или категорию")
        self.query.setClearButtonEnabled(True)
        row.addWidget(self.query)
        add = QPushButton("Добавить запись")
        add.setProperty("role", "primary")
        add.clicked.connect(self.add)
        row.addWidget(add)
        box.addLayout(row)
        self.model = QStringListModel(self)
        self.filtered = QSortFilterProxyModel(self)
        self.filtered.setSourceModel(self.model)
        self.filtered.setFilterCaseSensitivity(Qt.CaseInsensitive)
        self.entries = QListView()
        self.entries.setUniformItemSizes(True)
        self.entries.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.entries.setModel(self.filtered)
        self.entries.selectionModel().currentChanged.connect(self._display)
        self.entries.doubleClicked.connect(self.edit)
        self.query.textChanged.connect(self._filter)
        box.addWidget(self.entries, 2)
        self.count = QLabel()
        self.count.setWordWrap(True)
        self.count.setProperty("role", "muted")
        box.addWidget(self.count)
        self.detail = QPlainTextEdit(readOnly=True, placeholderText="Выберите запись из списка")
        box.addWidget(self.detail, 1)
        self.status = QLabel()
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        self.status.setProperty("role", "muted")
        box.addWidget(self.status)
        footer = QHBoxLayout()
        self.confirm_button = QPushButton("Подтвердить")
        self.confirm_button.clicked.connect(self._confirm)
        self.edit_button = QPushButton("Изменить")
        self.remove_button = QPushButton("Удалить")
        self.clear_button = QPushButton("Очистить память")
        self.edit_button.clicked.connect(self.edit)
        self.remove_button.clicked.connect(self.remove)
        self.clear_button.clicked.connect(self.clear)
        footer.addWidget(self.confirm_button)
        footer.addWidget(self.edit_button)
        footer.addWidget(self.remove_button)
        footer.addStretch()
        footer.addWidget(self.clear_button)
        box.addLayout(footer)

        form = QFormLayout(settings)
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self.automatic = QCheckBox("Запоминать полезные факты из диалогов")
        self.semantic = QCheckBox("Искать по смыслу через локальную Ollama")
        self.embedding = QLineEdit()
        self.embedding.setMaxLength(120)
        form.addRow(self.automatic)
        form.addRow(self.semantic)
        form.addRow("Модель для поиска", self.embedding)
        hint = QLabel("Для смыслового поиска установите модель в Ollama. "
                      "Если она недоступна, ИШ ищет записи по словам.")
        hint.setWordWrap(True)
        hint.setProperty("role", "muted")
        form.addRow(hint)
        save = QPushButton("Сохранить настройки")
        save.clicked.connect(self.save_settings)
        form.addRow(save)
        info = QLabel("Выберите проект в меню диалога «•••». У каждого проекта своя память в базе "
                      "ИШ. Личная память действует в беседах без проекта. Для исправления ответа "
                      "нажмите «Запомнить исправление» или начните сообщение со слова «Поправка» "
                      "и двоеточия. Через 90 дней ИШ предложит подтвердить актуальность записи.")
        info.setWordWrap(True)
        form.addRow(info)
        self._settings = None
        self.refresh()

    def _values(self):
        return {
            "auto_memory": self.automatic.isChecked(),
            "memory_semantic_enabled": self.semantic.isChecked(),
            "memory_embedding_model": self.embedding.text().strip(),
        }

    def save_settings(self):
        changes = self._values()
        name = changes["memory_embedding_model"]
        if not re.fullmatch(r"[A-Za-z0-9._:/-]{1,120}", name) or name.casefold().removesuffix(":latest").endswith((":cloud", "-cloud")):
            self.host.notify("Укажите имя локальной модели Ollama.")
            return
        if self._save(changes):
            self._settings = changes
            self.host.notify("Настройки памяти сохранены")

    def _save(self, changes):
        try:
            return self.host.save_config(changes) is not False
        except OSError as error:
            self.host.notify(f"Не удалось сохранить память. {error}")
            return False

    def _scope_changed(self):
        self.query.clear()
        self.refresh()

    def _sync_scope(self):
        store = getattr(self.host, "store", None)
        current = self.scope.currentData()
        chat = getattr(self.host, "chat", None)
        if self.scope.count() == 0 and chat is not None and not chat._private():
            current = chat_project(store, chat.current_id)[0]
        self.scope.clear()
        for label, project in _scopes(store):
            self.scope.addItem(label, project)
        self.scope.setCurrentIndex(max(0, self.scope.findData(current)))

    def _records(self):
        try:
            records = read_records(self.host, self.scope.currentData())
            self.read_error = False
            return records
        except (ValueError, sqlite3.Error):
            self.read_error = True
            self.host.notify("Не удалось прочитать память проекта. Записи сохранены без изменений.")
            return [], []

    def _write(self, items, meta):
        if self.read_error:
            return False
        try:
            return write_records(self.host, self.scope.currentData(), items, meta)
        except (OSError, sqlite3.Error, ValueError) as error:
            self.host.notify(f"Не удалось сохранить память. {error}")
            return False

    def refresh(self):
        if self._settings is None or self._values() == self._settings:
            config = self.host.config
            self.automatic.setChecked(config.get("auto_memory", True))
            self.semantic.setChecked(config.get("memory_semantic_enabled", True))
            self.embedding.setText(config.get("memory_embedding_model", "nomic-embed-text"))
            self._settings = self._values()
        previous = self._selected_text()
        self._sync_scope()
        self.texts, self.metadata = self._records()
        self.model.setStringList([
            f"{meta['category']} · {relevance_label(meta)}   {text}"
            for text, meta in zip(self.texts, self.metadata)
        ])
        active = sum(meta["status"] == "active" for meta in self.metadata)
        inactive = len(self.texts) - active
        self.count.setText("Ошибка чтения. Память проекта недоступна." if self.read_error else
                           f"Активных записей {active} · заменено или истекло {inactive}. "
                           "Выбор проекта здесь влияет только на просмотр и редактирование.")
        self._select(self.texts.index(previous) if previous in self.texts else len(self.texts) - 1)
        self.clear_button.setEnabled(bool(self.texts))

    def _filter(self, value):
        self.filtered.setFilterFixedString(value)
        if not self.entries.currentIndex().isValid():
            self.entries.setCurrentIndex(self.filtered.index(0, 0))
        self._display()

    def _select(self, row):
        index = self.filtered.mapFromSource(self.model.index(row))
        self.entries.setCurrentIndex(index if index.isValid() else self.filtered.index(0, 0))
        self._display()

    def _selected_text(self):
        row = self.filtered.mapToSource(self.entries.currentIndex()).row()
        return self.texts[row] if 0 <= row < len(self.texts) else ""

    def _display(self):
        text = self._selected_text()
        self.detail.setPlainText(text)
        self.confirm_button.setEnabled(bool(text))
        self.status.clear()
        if text:
            record = self.metadata[self.filtered.mapToSource(self.entries.currentIndex()).row()]
            inactive = record["status"] != "active"
            self.confirm_button.setText("Восстановить" if inactive else "Подтвердить")
            hint = f"{relevance_label(record)} · изменено {record['updated_at'][:10]} · важность {record['importance']}/5"
            if record["expires_at"]:
                hint += " · срок до " + record["expires_at"][:10]
            if record["status"] == "superseded":
                replacement = next((t for t, m in zip(self.texts, self.metadata)
                                    if m["slot_key"] == record["slot_key"] and m["status"] == "active"), None)
                if replacement:
                    hint += "\nТекущее значение · " + replacement[:120]
            self.status.setText(hint)
        self.edit_button.setEnabled(bool(text))
        self.remove_button.setEnabled(bool(text))

    def _confirm(self):
        text = self._selected_text()
        if not text:
            return
        index = self.filtered.mapToSource(self.entries.currentIndex()).row()
        if self.metadata[index]["status"] != "active" and QMessageBox.question(
            self, "Восстановить запись", "Использовать эту запись снова? Она заменит текущее "
            "значение, если оно есть.", QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        items, _ = self._records()
        if text in items:
            self._change(text)
        else:
            self.refresh()
            self.host.notify("Запись уже изменилась. Выберите её снова.")

    def add(self):
        text, ok = QInputDialog.getMultiLineText(self, "Новая запись", f"Факт или предпочтение (до {MAX_MEMORY_TEXT} знаков)")
        if ok:
            self._change(text)

    def edit(self):
        current = self._selected_text()
        if current:
            text, ok = QInputDialog.getMultiLineText(self, "Изменить запись", "Текст записи", current)
            if ok:
                self._change(text, current)

    def _change(self, text, original=None):
        text = text.strip()
        if not 0 < len(text) <= MAX_MEMORY_TEXT:
            self.host.notify(f"Введите от 1 до {MAX_MEMORY_TEXT} знаков.")
            return
        # A chat or sync may have changed the list while the dialog was open.
        items, meta = self._records()
        if original is None:
            items, meta, action = add_or_update_memory(items, meta, text, source="manual")
        elif original in items:
            items, meta, action = edit_memory_entry(items, meta, items.index(original), text)
        else:
            self.refresh()
            self.host.notify("Запись уже изменилась. Выберите её снова.")
            return
        if action == "blocked":
            self.host.notify("Пароли, ключи, контакты и чувствительные данные не сохраняются.")
            return
        if action == "duplicate" and original is not None:
            self.host.notify("Такая запись уже существует.")
            return
        if self._write(items, meta):
            self.query.clear()
            self.refresh()
            key = " ".join(text.split()).casefold()
            self._select(next(i for i, item in enumerate(items) if item.casefold() == key))
            self.host.notify({"duplicate": "Запись уже есть. Актуальность обновлена.",
                              "superseded": "Прежняя запись помечена как заменённая.",
                              "reactivated": "Запись снова используется."}.get(action, "Запись сохранена"))

    def remove(self):
        current = self._selected_text()
        if not current or QMessageBox.question(
            self, "Память", "Удалить выбранную запись?", QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        ) != QMessageBox.Yes:
            return
        items, meta = self._records()
        if current in items:
            index = items.index(current)
            items.pop(index)
            meta.pop(index)
            if self._write(items, meta):
                self.host.notify("Запись удалена")
        self.refresh()

    def clear(self):
        if self.texts and QMessageBox.question(
            self, "Память", "Удалить все записи выбранного раздела? История чатов и другие разделы останутся.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        ) == QMessageBox.Yes and self._write([], []):
            self.refresh()
            self.host.notify("Память очищена")

    def shutdown(self):
        if self._settings != self._values():
            self.save_settings()
