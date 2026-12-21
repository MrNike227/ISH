"""Qt research library, explicit web searches and opt-in recurring topics."""
from __future__ import annotations

from collections import deque
from copy import copy
from threading import Event

from PySide6.QtCore import QSortFilterProxyModel, QStringListModel, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QListView, QMessageBox, QPlainTextEdit, QPushButton, QScrollArea, QSpinBox,
    QSplitter, QTabWidget, QVBoxLayout, QWidget,
)

from ai_router import sensitive_text
from conversation_store import now_iso
from web_research import MAX_QUERY_LENGTH, _validate_public_url, search_and_fetch


class ResearchPage(QWidget):
    def __init__(self, window):
        super().__init__()
        self.host = window
        self._writes = deque()
        self._stop = None
        self._settings = None
        self.timer = QTimer(self, singleShot=True)
        self.timer.timeout.connect(self._scheduled)
        self.tabs = QTabWidget()
        layout = QVBoxLayout(self)
        layout.addWidget(self.tabs)
        self.status = QLabel()
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        self.status.setProperty("role", "muted")
        layout.addWidget(self.status)
        library = QWidget()
        self.tabs.addTab(library, "Поиск и источники")
        box = QVBoxLayout(library)
        row = QHBoxLayout()
        self.query = QLineEdit(placeholderText="Введите тему для поиска в интернете")
        self.query.setMaxLength(MAX_QUERY_LENGTH)
        self.query.setClearButtonEnabled(True)
        self.query.returnPressed.connect(self._manual)
        self.search = QPushButton("Найти")
        self.search.setProperty("role", "primary")
        self.search.clicked.connect(self._manual)
        self.stop = QPushButton("Остановить")
        self.stop.setEnabled(False)
        self.stop.clicked.connect(self.cancel_search)
        row.addWidget(self.query)
        row.addWidget(self.search)
        row.addWidget(self.stop)
        box.addLayout(row)
        split = QSplitter()
        split.setChildrenCollapsible(False)
        sources = QWidget()
        column = QVBoxLayout(sources)
        column.setContentsMargins(0, 0, 0, 0)
        self.filter = QLineEdit(placeholderText="Поиск по названию в библиотеке")
        self.filter.setClearButtonEnabled(True)
        column.addWidget(self.filter)
        self.model = QStringListModel(self)
        self.filtered = QSortFilterProxyModel(self)
        self.filtered.setSourceModel(self.model)
        self.filtered.setFilterCaseSensitivity(Qt.CaseInsensitive)
        self.filter.textChanged.connect(self._filter)
        self.sources = QListView()
        self.sources.setUniformItemSizes(True)
        self.sources.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.sources.setModel(self.filtered)
        self.sources.selectionModel().currentChanged.connect(self._preview)
        column.addWidget(self.sources)
        self.preview = QPlainTextEdit(readOnly=True, placeholderText="Здесь появится текст выбранного источника.")
        split.addWidget(sources)
        split.addWidget(self.preview)
        split.setSizes([320, 480])
        box.addWidget(split)
        actions = QHBoxLayout()
        self.open = QPushButton("Открыть в браузере")
        self.open.clicked.connect(self.open_source)
        self.remove = QPushButton("Удалить источник")
        self.remove.clicked.connect(self.delete_source)
        self.clear = QPushButton("Очистить библиотеку")
        self.clear.clicked.connect(self.clear_library)
        actions.addWidget(self.open)
        actions.addWidget(self.remove)
        actions.addStretch()
        actions.addWidget(self.clear)
        box.addLayout(actions)

        scroll = QScrollArea(widgetResizable=True)
        settings = QWidget()
        form = QFormLayout(settings)
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        scroll.setWidget(settings)
        self.tabs.addTab(scroll, "Настройки и расписание")
        self.enabled = QCheckBox("Разрешить поиск в интернете")
        self.current = QCheckBox("Искать актуальные данные для ответов в чате")
        self.library = QCheckBox("Использовать сохранённые источники в чате")
        self.automatic = QCheckBox("Исследовать темы по расписанию")
        for control in (self.enabled, self.current, self.library, self.automatic):
            form.addRow(control)
        self.topics = QPlainTextEdit(placeholderText="По одной теме на строку, до четырёх тем")
        self.topics.setMinimumHeight(98)
        form.addRow("Темы", self.topics)
        self.interval = QSpinBox(minimum=1, maximum=48, suffix=" ч")
        self.limit = QSpinBox(minimum=1, maximum=10)
        self.pages = QSpinBox(minimum=0, maximum=5)
        form.addRow("Интервал", self.interval)
        form.addRow("Результатов на тему", self.limit)
        form.addRow("Страниц для чтения", self.pages)
        note = QLabel("Поисковые системы получают текст запроса. ИШ сохраняет его вместе с источниками. "
                      "При синхронизации зашифрованная библиотека отправляется в облако. "
                      "В автономном режиме доступны сохранённые материалы.")
        note.setProperty("role", "muted")
        note.setWordWrap(True)
        form.addRow(note)
        save = QPushButton("Сохранить настройки")
        save.clicked.connect(self.save_settings)
        form.addRow(save)
        self.refresh()

    def _values(self):
        return {
            "web_search_enabled": self.enabled.isChecked(),
            "auto_search_current": self.current.isChecked(),
            "use_research_library": self.library.isChecked(),
            "research_auto_enabled": self.automatic.isChecked(),
            "research_topics": self.topics.toPlainText().strip(),
            "research_interval_hours": self.interval.value(),
            "research_results_limit": self.limit.value(),
            "research_fetch_pages": self.pages.value(),
        }

    def refresh(self):
        c = self.host.config
        if self._settings is None or self._values() == self._settings:
            self.enabled.setChecked(c.get("web_search_enabled", True))
            self.current.setChecked(c.get("auto_search_current", False))
            self.library.setChecked(c.get("use_research_library", True))
            self.automatic.setChecked(bool(c.get("research_auto_user_configured") and c.get("research_auto_enabled")))
            self.topics.setPlainText(c.get("research_topics", ""))
            self.interval.setValue(c.get("research_interval_hours", 3))
            self.limit.setValue(c.get("research_results_limit", 10))
            self.pages.setValue(c.get("research_fetch_pages", 5))
            self._settings = self._values()
        self._refresh_list()
        if not self._online():
            self.cancel_search()
        if not self._scheduled_topics():
            self.timer.stop()
        elif not self.timer.isActive() and self._stop is None:
            self.timer.start(15_000)

    def save_settings(self):
        config = self._values()
        topics = config["research_topics"].splitlines()
        if any(sensitive_text(t) for t in topics):
            self._report("Проверьте темы. В них могут быть пароли или ключи.")
            return False
        if any(len(t.strip()) > MAX_QUERY_LENGTH for t in topics):
            self._report(f"Сократите каждую тему до {MAX_QUERY_LENGTH} знаков.")
            return False
        if config["research_auto_enabled"] and not 1 <= sum(bool(t.strip()) for t in topics) <= 4:
            self._report("Укажите от одной до четырёх тем для поиска по расписанию.")
            return False
        try:
            changes = dict(config, research_auto_user_configured=True,
                           research_limits_user_configured=True, cloud_modified_at=now_iso())
            if self.host.save_config(changes) is False:
                return False
        except OSError as error:
            self._report(f"Не удалось сохранить настройки. {error}")
            return False
        self._settings = config
        self.timer.stop()
        self.cancel_search()
        self.refresh()
        self._report("Настройки поиска сохранены")
        return True

    def _online(self):
        c = self.host.config
        return bool(c.get("web_search_enabled", True) and not c.get("offline_mode")
                    and c.get("smart_routing_preference") != "privacy")

    def _scheduled_topics(self):
        c = self.host.config
        if (self.host.smoke or not self._online() or not c.get("research_auto_user_configured")
                or not c.get("research_auto_enabled")):
            return []
        return [t.strip() for t in c.get("research_topics", "").splitlines() if t.strip()][:4]

    def _scheduled(self):
        topics = self._scheduled_topics()
        if topics and not self._start(topics, automatic=True):
            self.timer.start(60_000)

    def _manual(self):
        if self._settings == self._values() or self.save_settings():
            self.start_search(self.query.text())

    def start_search(self, query, automatic=False):
        """Start a manual or project-scheduled query without navigating away."""
        return self._start([query.strip()], automatic)

    def _start(self, topics, automatic):
        host = self.host
        if host.research_busy or host._database_restore_in_progress:
            self._report("Дождитесь завершения текущей задачи.")
            return False
        if not self._online():
            self._report("Веб-поиск выключен. Проверьте настройки поиска, автономный и приватный режимы.")
            return False
        if not all(topics) or any(sensitive_text(t) for t in topics):
            self._report("Введите тему без паролей и ключей доступа.")
            return False
        governor = host.resource_governor
        if automatic and (host.smoke or host.busy or governor.last_snapshot.throttled):
            self._report("Фоновый поиск отложен.")
            return False

        limit = host.config.get("research_results_limit", 10)
        pages = host.config.get("research_fetch_pages", 5)
        stop = self._stop = Event()
        host.research_busy = True
        self.stop.setEnabled(True)
        self.search.setEnabled(False)
        self._report("Ищу и читаю источники…")

        def work():
            docs, errors = [], []
            for topic in topics:
                if stop.is_set():
                    break
                if automatic and not governor.wait_for_background_slot(stop, max_wait_seconds=600):
                    errors.append("Фоновый поиск приостановлен из-за нагрузки.")
                    break
                if stop.is_set():
                    break
                try:
                    docs.extend(search_and_fetch(topic, max_results=limit, fetch_pages=pages))
                except Exception as error:
                    errors.append(str(error))
            return docs, errors

        def done(result):
            docs, errors = result
            if stop.is_set() or not self._online():
                self._finish("Поиск остановлен")
            elif docs:
                self.stop.setEnabled(False)
                self._report("Сохраняю источники…")
                self.store_documents(docs, lambda message: self._finish(" ".join([message, *errors])))
            else:
                self._finish(" ".join(errors) or "Источники не найдены.")

        host.tasks.submit("Веб-поиск", work, done, lambda exc: self._finish(str(exc)))
        return True

    def cancel_search(self):
        if self._stop:
            self._stop.set()
            self.stop.setEnabled(False)
            self._report("Останавливаю поиск…")

    def _finish(self, message):
        self._stop = None
        self.host.research_busy = False
        self.stop.setEnabled(False)
        self.search.setEnabled(True)
        self._report(message)
        if self._scheduled_topics() and not self.timer.isActive():
            self.timer.start(self.host.config.get("research_interval_hours", 3) * 3_600_000)

    def _report(self, message):
        self.status.setText(str(message)[:250])
        self.host.notify(message)

    @property
    def writing(self):
        return bool(self._writes)

    def store_documents(self, documents, completed=None, *, remote=False, on_error=None):
        documents = list(documents)
        self._write(lambda lib: f"Источников — {len(documents)}. Новых — {lib.add_documents(documents)}.",
                    completed or self._report, remote=remote, on_error=on_error)

    def _write(self, operation, completed, *, remote=False, on_error=None):
        # Sync, chat, scheduled jobs and manual edits share a single atomic JSON file.
        self._writes.append((operation, completed, remote, on_error or completed))
        if len(self._writes) == 1:
            self._next_write()

    def _next_write(self):
        operation, completed, remote, on_error = self._writes[0]
        library = copy(self.host.research_library)

        def finish(message, success):
            if success:
                self.host.research_library.items = library.items
                self._refresh_list()
                if not remote:
                    self.host.backups.mark_dirty()
            self._writes.popleft()
            if self._writes:
                self._next_write()
            (completed if success else on_error)(message)

        self.host.tasks.submit("Библиотека поиска", lambda: operation(library),
                               lambda message: finish(message, True),
                               lambda error: finish(f"Ошибка записи библиотеки. {error}", False))

    def _refresh_list(self):
        self.items = list(reversed(self.host.research_library.items))
        self.model.setStringList([
            f"{str(d.get('fetched_at', ''))[:10]}  {d.get('title') or d.get('url') or 'Источник'}"
            for d in self.items
        ])
        self.sources.setCurrentIndex(self.filtered.index(0, 0))
        self.clear.setEnabled(bool(self.items))
        self._preview()

    def _filter(self, value):
        self.filtered.setFilterFixedString(value)
        if not self.sources.currentIndex().isValid():
            self.sources.setCurrentIndex(self.filtered.index(0, 0))
        self._preview()

    def _selected(self):
        row = self.filtered.mapToSource(self.sources.currentIndex()).row()
        return self.items[row] if 0 <= row < len(self.items) else None

    def _preview(self):
        item = self._selected()
        self.open.setEnabled(bool(item) and self._online())
        self.remove.setEnabled(bool(item))
        self.preview.setPlaceholderText("Источников по фильтру нет." if self.items else
                                        "Введите тему и нажмите «Найти». ИШ добавит источники в библиотеку.")
        self.preview.setPlainText("\n".join([
            str(item.get("title", "")), str(item.get("url", "")), str(item.get("fetched_at", "")), "",
            str(item.get("content") or item.get("snippet") or "Текст страницы не извлечён."),
        ]) if item else "")

    def open_source(self):
        item = self._selected()
        if not item:
            return
        if not self._online():
            self._report("Для открытия сайта проверьте настройки веб-поиска и приватности.")
            return
        url = str(item.get("url", ""))
        self.host.tasks.submit("Проверка ссылки", lambda: _validate_public_url(url),
                               self._open_url, lambda error: self._report(str(error)))

    def _open_url(self, url):
        if self._online() and not QDesktopServices.openUrl(QUrl(url)):
            self._report("Не удалось открыть браузер.")

    def delete_source(self):
        item = self._selected()
        if item and QMessageBox.question(
            self, "Источник", "Удалить выбранный источник из библиотеки?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        ) == QMessageBox.Yes:
            self._write(lambda lib: lib.delete_url(item["url"]),
                        lambda ok: self._report("Источник удалён" if ok is True else str(ok)))

    def clear_library(self):
        if self.items and QMessageBox.question(
            self, "Библиотека", "Удалить все сохранённые веб-источники?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        ) == QMessageBox.Yes:
            self._write(lambda lib: lib.clear(), lambda error: self._report(error or "Библиотека очищена"))

    def shutdown(self):
        if self._settings != self._values():
            self.save_settings()
        self.timer.stop()
        self.cancel_search()
