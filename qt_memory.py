"""Manage the same paired facts and metadata used to build the chat context."""
from __future__ import annotations

import re

from PySide6.QtCore import QSortFilterProxyModel, QStringListModel, Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QFormLayout, QHBoxLayout, QInputDialog, QLabel,
    QLineEdit, QListView, QMessageBox, QPlainTextEdit, QPushButton, QTabWidget,
    QVBoxLayout, QWidget,
)

from intelligent_memory import (
    MAX_MEMORY_TEXT, add_or_update_memory, edit_memory_entry, normalize_memory_metadata,
)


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
        self.count.setProperty("role", "muted")
        box.addWidget(self.count)
        self.detail = QPlainTextEdit(readOnly=True, placeholderText="Выберите запись из списка")
        box.addWidget(self.detail, 1)
        footer = QHBoxLayout()
        self.edit_button = QPushButton("Изменить")
        self.remove_button = QPushButton("Удалить")
        self.clear_button = QPushButton("Очистить память")
        self.edit_button.clicked.connect(self.edit)
        self.remove_button.clicked.connect(self.remove)
        self.clear_button.clicked.connect(self.clear)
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
        if not re.fullmatch(r"[A-Za-z0-9._:/-]{1,120}", name) or name.lower().endswith(":cloud"):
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

    def _records(self):
        config = self.host.config
        return normalize_memory_metadata(config.get("memory", []), config.get("memory_metadata", []))

    def refresh(self):
        if self._settings is None or self._values() == self._settings:
            config = self.host.config
            self.automatic.setChecked(config.get("auto_memory", True))
            self.semantic.setChecked(config.get("memory_semantic_enabled", True))
            self.embedding.setText(config.get("memory_embedding_model", "nomic-embed-text"))
            self._settings = self._values()
        previous = self._selected_text()
        self.texts, self.metadata = self._records()
        labels = {"active": "", "superseded": " · заменено", "expired": " · срок истёк"}
        self.model.setStringList([
            f"{meta['category']} · {meta['importance']}/5{labels[meta['status']]}   {text}"
            for text, meta in zip(self.texts, self.metadata)
        ])
        active = sum(meta["status"] == "active" for meta in self.metadata)
        self.count.setText(f"Активных записей — {active} из {len(self.texts)}")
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
        self.edit_button.setEnabled(bool(text))
        self.remove_button.setEnabled(bool(text))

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
        if self._save({"memory": items, "memory_metadata": meta}):
            self.query.clear()
            self.refresh()
            key = " ".join(text.split()).casefold()
            self._select(next(i for i, item in enumerate(items) if item.casefold() == key))
            self.host.notify({"duplicate": "Запись уже есть. Актуальность обновлена.",
                              "superseded": "Прежняя запись помечена как заменённая."}.get(action, "Запись сохранена"))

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
            if self._save({"memory": items, "memory_metadata": meta}):
                self.host.notify("Запись удалена")
        self.refresh()

    def clear(self):
        if self.texts and QMessageBox.question(
            self, "Память", "Удалить все записи и их категории? История чатов останется.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        ) == QMessageBox.Yes and self._save({"memory": [], "memory_metadata": []}):
            self.refresh()
            self.host.notify("Память очищена")

    def shutdown(self):
        if self._settings != self._values():
            self.save_settings()
