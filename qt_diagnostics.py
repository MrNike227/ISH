"""In-memory timing data only. Do not retain prompts, responses or exceptions."""
from __future__ import annotations

import json
from math import ceil

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, QTimer
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QHeaderView, QLabel, QPushButton, QTableView,
    QVBoxLayout, QWidget,
)

from app_configuration import APP_VERSION
from resource_governor import gpu_load


def metrics(tasks):
    """Nearest-rank p95 of positive GUI timer drift, including on-time ticks."""
    ticks = sorted(tasks.delays)
    return {
        "ticks": len(ticks), "active": tasks.active,
        "p95_ms": round(ticks[ceil(len(ticks) * .95)-1], 2) if ticks else None,
        "max_ms": round(ticks[-1], 2) if ticks else None,
        "over_50_ms": sum(t > 50 for t in ticks),
    }


def report(tasks):
    # Strip variable suffixes (including module paths) before copying to the clipboard.
    return json.dumps({
        "version": APP_VERSION, "ui": metrics(tasks),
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


class DiagnosticsPage(QWidget):
    def __init__(self, window):
        super().__init__()
        self.app, self.tasks = window, window.tasks
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        heading = QHBoxLayout()
        title = QLabel("Производительность")
        title.setProperty("role", "title")
        heading.addWidget(title)
        heading.addStretch()
        for caption, handler in (("Замер GPU", self.gpu), ("Скопировать отчёт", self.copy), ("Сбросить", self.clear)):
            control = QPushButton(caption)
            control.clicked.connect(handler)
            heading.addWidget(control)
        layout.addLayout(heading)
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
        self.table = QTableView()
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
                        "В отчёт попадают только названия операций, статус и замеры.")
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
        self.timer.start()

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def changed(self):
        if self.isVisible():
            self.model.refresh()

    def refresh(self):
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

    def gpu(self):
        self.graphics.setText("Чтение показаний NVIDIA…")
        self.tasks.submit("Замер GPU", gpu_load, self.graphics.setText)

    def clear(self):
        self.tasks.samples.clear()
        self.tasks.delays.clear()
        self.model.refresh()
        self.refresh()

    def copy(self):
        QApplication.clipboard().setText(report(self.tasks))
        self.app.notify("Отчёт скопирован")
