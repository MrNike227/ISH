"""In-memory timing data only. Do not retain prompts, responses or exceptions."""
from __future__ import annotations

import json
from dataclasses import asdict
from math import ceil

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, QTimer
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QHeaderView, QLabel, QPushButton, QSizePolicy, QTableView,
    QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget,
)

from app_configuration import APP_VERSION
from offline import local_url
from qt_inference import loaded_models
from qt_session import Problems
from resource_governor import gpu_load
from startup_probe import startup_hint


def metrics(tasks):
    """Nearest-rank p95 of positive GUI timer drift, including on-time ticks."""
    ticks = sorted(tasks.delays)
    return {
        "ticks": len(ticks), "active": tasks.active,
        "p95_ms": round(ticks[ceil(len(ticks) * .95)-1], 2) if ticks else None,
        "max_ms": round(ticks[-1], 2) if ticks else None,
        "over_50_ms": sum(t > 50 for t in ticks),
    }


def report(tasks, samples=()):
    # Strip variable suffixes (including module paths) before copying to the clipboard.
    return json.dumps({
        "version": APP_VERSION, "ui": metrics(tasks),
        "ollama": [asdict(sample) for sample in samples],
        "tasks": [{"name": s.name.split(" · ")[0], "kind": s.kind, "status": s.status,
                   "wait_ms": round(s.wait_ms, 2), "duration_ms": round(s.duration_ms, 2)}
                  for s in tasks.samples],
    }, indent=2, ensure_ascii=False)


class Timings(QAbstractTableModel):
    labels = ("Задача", "Где", "Ожидание, мс", "Работа, мс", "Результат")

    def __init__(self, tasks):
        super().__init__()
        self.tasks = tasks
        self.refresh()

    def refresh(self):
        self.beginResetModel()
        self.rows = tuple(reversed(self.tasks.samples))
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.labels)

    def headerData(self, section, orientation, role):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return self.labels[section]

    def data(self, index, role):
        if index.isValid() and role in (Qt.DisplayRole, Qt.ToolTipRole):
            s = self.rows[index.row()]
            return (s.name, s.kind, f"{s.wait_ms:.1f}", f"{s.duration_ms:.1f}", s.status)[index.column()]


def resource_text(snapshot):
    cpu = snapshot.cpu_percent
    ram = snapshot.app_family_rss_mb
    return " · ".join([
        f"CPU {cpu:.0f}%" if cpu is not None else "CPU —",
        f"ОЗУ процессов {ram/1024:.1f} ГБ" if ram is not None else "ОЗУ —",
    ])


def _format_bytes(value):
    return "—" if value is None else f"{value / 2**30:.2f} ГиБ"


def _table(headers):
    table = QTableWidget(0, len(headers))
    table.setMinimumHeight(72)
    table.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
    table.setHorizontalHeaderLabels(headers)
    table.verticalHeader().hide()
    table.setAlternatingRowColors(True)
    table.setShowGrid(False)
    table.setSelectionBehavior(QTableView.SelectRows)
    table.setEditTriggers(QTableView.NoEditTriggers)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
    table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
    return table


def _fill(table, rows):
    table.setRowCount(len(rows))
    for i, row in enumerate(rows):
        for j, text in enumerate(row):
            item = QTableWidgetItem(text)
            item.setToolTip(text)
            table.setItem(i, j, item)


class InferencePage(QWidget):
    def __init__(self, window):
        super().__init__()
        self.window = window
        self.last = None
        self.loading = False
        layout = QVBoxLayout(self)
        heading = QHBoxLayout()
        self.status = QLabel("Нажмите «Обновить», чтобы проверить память моделей.")
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        heading.addWidget(self.status, 1)
        self.button = QPushButton("Обновить")
        self.button.clicked.connect(self.measure)
        heading.addWidget(self.button)
        layout.addLayout(heading)
        self.resident = _table(("Сейчас загружены", "Видеопамять", "Всего в памяти"))
        layout.addWidget(self.resident, 2)
        self.summary = QLabel()
        self.summary.setProperty("role", "muted")
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.history = _table(("Модель", "Задача", "Первый токен", "Токенов/с", "Контекст"))
        layout.addWidget(self.history, 3)
        info = QLabel("Память показывает локальная Ollama. Скорость рассчитана по времени генерации. "
                      "Первый токен измеряется при потоковом ответе. Прочерк означает отсутствие данных.")
        info.setProperty("role", "muted")
        info.setWordWrap(True)
        layout.addWidget(info)
        self.poll = QTimer(self, interval=10000)
        self.poll.timeout.connect(self.measure)

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()
        if not self.window.smoke:
            self.measure()

    def hideEvent(self, event):
        self.poll.stop()
        super().hideEvent(event)

    def refresh(self):
        samples = self.window.models.metrics.snapshot()
        if self.last == samples:
            return
        self.last = samples
        self.summary.setText(f"Последние запросы · {len(samples)} из 100" if samples else
                             "Отправьте сообщение локальной модели, чтобы увидеть замеры.")
        _fill(self.history, [
            (s.model, s.phase, "—" if s.first_token_ms is None else f"{s.first_token_ms:.0f} мс",
             "—" if s.tokens_per_second is None else f"{s.tokens_per_second:.1f}", str(s.context))
            for s in reversed(samples)
        ])

    def measure(self):
        if self.loading:
            return
        self.poll.stop()
        base = self.window.config.get("ollama_url", "")
        if not local_url(base):
            self.status.setText("Для замера памяти нужен локальный адрес Ollama.")
            self.resident.setRowCount(0)
            return
        self.loading = True
        self.button.setEnabled(False)
        self.status.setText("Проверяю память моделей…")

        def complete(rows=None):
            self.loading = False
            self.button.setEnabled(True)
            if base != self.window.config.get("ollama_url"):
                self.resident.setRowCount(0)
                self.status.setText("Адрес изменился. Обновите показания.")
                return
            if rows is None:
                self.resident.setRowCount(0)
                self.status.setText("Нет данных. Проверьте запуск Ollama и нажмите «Обновить».")
                return
            self.status.setText(f"В памяти моделей · {len(rows)}" if rows else "Загруженных моделей нет.")
            _fill(self.resident, [(m.name, _format_bytes(m.vram_bytes), _format_bytes(m.size_bytes))
                                  for m in rows])
            if self.isVisible() and not self.window.smoke:
                self.poll.start()

        self.window.tasks.submit("Память Ollama", lambda: loaded_models(base), complete, lambda _: complete())


class DiagnosticsPage(QWidget):
    def __init__(self, window):
        super().__init__()
        self.app, self.tasks = window, window.tasks
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 10, 16, 10)
        heading = QHBoxLayout()
        title = QLabel("Диагностика")
        title.setProperty("role", "title")
        heading.addWidget(title)
        heading.addStretch()
        for caption, handler in (("Замер GPU", self.gpu), ("Скопировать отчёт", self.copy), ("Сбросить замеры", self.clear)):
            control = QPushButton(caption)
            control.clicked.connect(handler)
            heading.addWidget(control)
        layout.addLayout(heading)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        overview = QWidget()
        self.tabs.addTab(overview, "Окно и задачи")
        self.inference = InferencePage(window)
        self.tabs.addTab(self.inference, "Ollama")
        self.problems = Problems(window.problems)
        self.tabs.addTab(self.problems, "Журнал ошибок")
        layout = QVBoxLayout(overview)
        cards = QHBoxLayout()
        self.values = []
        for label in ("Задержка окна · p95", "Максимум", "Задержки > 50 мс", "Задачи в работе"):
            frame = QFrame()
            frame.setProperty("role", "panel")
            group = QVBoxLayout(frame)
            caption = QLabel(label)
            caption.setProperty("role", "muted")
            group.addWidget(caption)
            value = QLabel()
            value.setProperty("role", "value")
            group.addWidget(value)
            self.values.append(value)
            cards.addWidget(frame, 1)
        layout.addLayout(cards)
        self.hint, self.resources, self.graphics = QLabel(), QLabel(), QLabel()
        for label in (self.hint, self.resources, self.graphics):
            label.setWordWrap(True)
            layout.addWidget(label)
        self.hint.setProperty("role", "muted")
        self.startup = QLabel()
        self.startup.setWordWrap(True)
        self.startup.setVisible(False)
        layout.addWidget(self.startup)
        self.table = QTableView()
        self.table.setMinimumHeight(84)
        self.table.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        self.model = Timings(self.tasks)
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QTableView.SelectRows)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        layout.addWidget(self.table, 1)
        footer = QLabel("Последние 200 задач хранятся в памяти. Время работы включает ожидание сети и модели. "
                        "Отчёт содержит имена моделей, названия операций, статус и замеры.")
        footer.setProperty("role", "muted")
        footer.setWordWrap(True)
        layout.addWidget(footer)
        self.timer = QTimer(self, interval=500)
        self.timer.timeout.connect(self.refresh)
        self.tasks.changed.connect(self.changed)

    def showEvent(self, event):
        super().showEvent(event)
        self.model.refresh()
        self.refresh()
        if not self.app.smoke:
            self.startup.setText(startup_hint())
            self.startup.setVisible(bool(self.startup.text()))
        self.timer.start()

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def changed(self):
        if self.isVisible():
            self.model.refresh()

    def refresh(self):
        if self.inference.isVisible():
            self.inference.refresh()
        data = metrics(self.tasks)
        for label, key in zip(self.values, ("p95_ms", "max_ms", "over_50_ms", "active")):
            value = data[key]
            label.setText("—" if value is None else str(value) + (" мс" if key.endswith("_ms") else ""))
        self.hint.setText(f"Замеров {data['ticks']} из 600. Каждые 100 мс измеряется опоздание таймера окна. "
                          "В 95% замеров задержка не превышает p95.")
        snapshot = self.app.resource_governor.last_snapshot
        free = snapshot.available_ram_mb
        text = resource_text(snapshot)
        if free is not None:
            text += f" · свободно {free/1024:.1f} ГБ"
        self.resources.setText(text + (" · " + snapshot.reason if snapshot.throttled else ""))

    def open_errors(self):
        self.tabs.setCurrentWidget(self.problems)

    def gpu(self):
        self.tabs.setCurrentIndex(0)
        self.graphics.setText("Чтение показаний NVIDIA…")
        self.tasks.submit("Замер GPU", gpu_load, self.graphics.setText)

    def clear(self):
        self.app.models.metrics.clear()
        self.tasks.samples.clear()
        self.tasks.delays.clear()
        self.model.refresh()
        self.refresh()

    def copy(self):
        QApplication.clipboard().setText(report(self.tasks, self.app.models.metrics.snapshot()))
        self.app.notify("Отчёт скопирован")
