"""Explicit, cancellable evaluation of the configured local model."""
from __future__ import annotations

import queue
import threading

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QApplication, QComboBox, QHBoxLayout, QHeaderView, QLabel, QMessageBox, QPlainTextEdit,
    QProgressBar, QPushButton, QSizePolicy, QTabWidget, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

import evaluation_center as suite
from app_configuration import DATA_DIR
from chat_stream import Stopped


def _note():
    note = QLabel()
    note.setWordWrap(True)
    note.setTextFormat(Qt.PlainText)
    note.setProperty("role", "muted")
    note.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    return note


def _compact(run):
    return f'v{run["version"]} · {run["when"][5:16].replace("T", " ")} · {run["model"]}'


class EvaluationPage(QWidget):
    def __init__(self, window):
        super().__init__()
        self.host = window
        self.path = DATA_DIR / "Diagnostics" / "evaluation.json"
        self.running = self.closed = False
        self.stop = threading.Event()
        self.timer = QTimer(self, interval=100)
        self.timer.timeout.connect(self._progress)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 10, 16, 10)
        head = QHBoxLayout()
        title = QLabel("Оценка ИШ")
        title.setProperty("role", "title")
        head.addWidget(title)
        head.addStretch()
        self.copy = QPushButton("Скопировать отчёт")
        self.copy.clicked.connect(self._copy)
        self.cancel = QPushButton("Остановить")
        self.cancel.clicked.connect(self._cancel)
        self.cancel.hide()
        self.start = QPushButton("Запустить проверку")
        self.start.setProperty("role", "primary")
        self.start.clicked.connect(self._start)
        self.start.setEnabled(not window.smoke)
        for button in (self.copy, self.cancel, self.start):
            head.addWidget(button)
        layout.addLayout(head)
        self.description = _note()
        layout.addWidget(self.description)
        self.status = _note()
        self.status.hide()
        layout.addWidget(self.status)
        self.bar = QProgressBar()
        self.bar.setRange(0, len(suite.CASES))
        self.bar.setFormat("%v из %m")
        self.bar.hide()
        layout.addWidget(self.bar)

        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        page = QWidget()
        self.tabs.addTab(page, "Результаты")
        body = QVBoxLayout(page)
        self.run = QComboBox()
        self.other = QComboBox()
        line = QHBoxLayout()
        for caption, selector in (("Замер", self.run), ("Сравнить с", self.other)):
            selector.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            selector.setMinimumContentsLength(8)
            selector.setAccessibleName(caption)
            line.addWidget(QLabel(caption))
            line.addWidget(selector, 1)
        body.addLayout(line)
        self.table = QTableWidget(len(suite.GROUPS) + 1, 4)
        self.table.setHorizontalHeaderLabels(["Показатель", "Выбрано", "Для сравнения", "Разница"])
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.setMinimumHeight(140)
        self.table.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        body.addWidget(self.table, 1)
        footer = QHBoxLayout()
        self.hint = _note()
        footer.addWidget(self.hint, 1)
        self.clear = QPushButton("Очистить историю")
        self.clear.clicked.connect(self._clear)
        footer.addWidget(self.clear)
        body.addLayout(footer)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.tabs.addTab(self.details, "Задания и методика")
        self.run.currentIndexChanged.connect(self._baseline)
        self.other.currentIndexChanged.connect(self._display)
        self._history([] if self.host.smoke else suite.load_history(self.path))

    def showEvent(self, event):
        super().showEvent(event)
        if not self.running:
            self._description()

    def _description(self):
        model = self.host.config.get("ollama_model") or "модель не указана"
        self.description.setText(
            f"Локальная Ollama · {model} · {len(suite.CASES)} заданий без личных данных.")

    def _history(self, runs):
        self.runs = runs
        self.run.blockSignals(True)
        self.run.clear()
        for run in runs:
            self.run.addItem(_compact(run))
        self.run.blockSignals(False)
        self.copy.setEnabled(bool(runs))
        self.clear.setEnabled(bool(runs) and not self.running)
        self.run.setEnabled(bool(runs))
        self.other.setEnabled(len(runs) > 1)
        self._baseline()

    def _baseline(self):
        self.other.blockSignals(True)
        self.other.clear()
        self.other.addItem("Без сравнения")
        current = self.run.currentIndex()
        if current >= 0:
            run = self.runs[current]
            previous = previous_version = 0
            for index, other in enumerate(self.runs):
                if index == current:
                    continue
                self.other.addItem(_compact(other), index)
                if suite.comparable(run, other) and index > current:
                    position = self.other.count() - 1
                    previous = previous or position
                    if other["version"] != run["version"]:
                        previous_version = previous_version or position
            self.other.setCurrentIndex(previous_version or previous)
        self.other.blockSignals(False)
        self._display()

    def _display(self):
        run = other = None
        if self.runs:
            run = self.runs[self.run.currentIndex()]
            index = self.other.currentData()
            other = self.runs[index] if index is not None else None
            rows = suite.summary_table(run, other)
            self.details.setPlainText(suite.report(run, other))
            self.hint.setText(
                "Для расчёта разницы нужны одинаковые модель и срок выгрузки."
                if other and not suite.comparable(run, other)
                else f"Замеров {len(self.runs)} из {suite.LIMIT}. Время зависит от нагрузки на ПК.")
        else:
            rows = [(group, "—", "—", "—") for group in (*suite.GROUPS, "Среднее время ответа")]
            self.hint.setText("Запусти проверку, чтобы получить первый результат.")
            self.details.setPlainText(suite.METHOD + "\n\n" + "\n\n".join(
                f"{case.title} · {case.question}" + ("\n" + case.broken if case.broken else "")
                for case in suite.CASES))
        for i, row in enumerate(rows):
            for j, value in enumerate(row):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                if j:
                    item.setTextAlignment(Qt.AlignCenter)
                self.table.setItem(i, j, item)
        self.run.setToolTip(suite.label(run) if run else "")
        self.other.setToolTip(suite.label(other) if other else "")

    def _copy(self):
        QApplication.clipboard().setText(self.details.toPlainText())
        self.host.notify("Отчёт оценки скопирован")

    def _clear(self):
        if self.running or QMessageBox.question(
            self, "Оценка ИШ", "Удалить результаты всех замеров?", QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        ) != QMessageBox.Yes:
            return
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            self.status.setText("Не удалось удалить историю. Проверь доступ к папке данных.")
            self.status.show()
            return
        self._history([])
        self.status.clear()
        self.status.hide()

    def _start(self):
        if self.closed or self.running or self.host.smoke:
            return
        base = str(self.host.config.get("ollama_url", ""))
        model = str(self.host.config.get("ollama_model", "")).strip()
        idle = self.host.config.get("model_idle_minutes", 2)
        self._description()
        self.running = True
        self.stop = stop = threading.Event()
        self.events = events = queue.SimpleQueue()
        self.start.hide()
        self.cancel.setEnabled(True)
        self.cancel.show()
        self.clear.setEnabled(False)
        self.bar.setValue(0)
        self.bar.show()
        self.timer.start()
        self.status.setText("Проверяю установленную модель…")
        self.status.show()

        def worker():
            return suite.evaluate(base, model, stop, events.put, keep_alive=idle)

        self.host.tasks.submit("Оценка ИШ · Ollama", worker, self._finish,
                               lambda exc: self._finish(None, exc))

    def _progress(self):
        while not self.events.empty():
            index = self.events.get_nowait()
            if not self.stop.is_set():
                case = suite.CASES[index]
                self.bar.setValue(index)
                self.status.setText(f"{suite.GROUPS[case.group]} · {case.title} · задание {index + 1} из {len(suite.CASES)}")

    def _cancel(self):
        self.stop.set()
        self.cancel.setEnabled(False)
        self.status.setText("Останавливаю проверку…")

    def _finish(self, result, error=None):
        self.running = False
        self.timer.stop()
        if self.closed:
            return
        self._description()
        self.cancel.hide()
        self.start.show()
        self.bar.hide()
        self.clear.setEnabled(bool(self.runs))
        if self.stop.is_set() or isinstance(error, Stopped):
            self.status.setText("Проверка остановлена. История не изменилась.")
        elif error is not None:
            hint = str(error) if type(error) in (ValueError, RuntimeError) else "Проверь запуск и адрес Ollama."
            self.status.setText("Замер не завершён. " + hint[:240])
        else:
            try:
                self._history(suite.save_result(self.path, result))
                self.status.hide()
                self.host.notify("Оценка ИШ завершена")
            except (OSError, ValueError):
                self._history([result, *self.runs[:suite.LIMIT-1]])
                self.status.setText("Результат доступен только в этом окне. Не удалось сохранить историю.")
            self.tabs.setCurrentIndex(0)

    def shutdown(self):
        self.closed = True
        self.stop.set()
        self.timer.stop()
