"""Last self-development run, populated on the GUI thread from worker events."""
from __future__ import annotations

import time

from PySide6.QtCore import Qt
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (
    QHBoxLayout, QHeaderView, QLabel, QPlainTextEdit, QPushButton, QSizePolicy,
    QStackedWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from development_roles import ROLE_NAMES


NAMES = {**ROLE_NAMES, "sandbox": "Windows Sandbox"}
STAGES = {
    "analysis": ("coordinator", "analyst", "reviewer", "coder"),
    "patch": ("coordinator", "coder", "tester"),
    "background": ("coordinator", "analyst", "architect", "coder", "tester", "sandbox", "reviewer", "evaluator"),
    "test": ("coordinator", "sandbox", "evaluator"),
}
ROLE_BY_LABEL = {label: key for key, label in ROLE_NAMES.items()}


def duration(seconds):
    minutes, seconds = divmod(int(max(0, seconds)), 60)
    return f"{minutes:02d}:{seconds:02d}"


class ProgressPage(QWidget):
    """Keep the plan distinct from actual stage changes and recorded results."""

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        header = QHBoxLayout()
        self.title = QLabel()
        self.title.setTextFormat(Qt.PlainText)
        self.title.setWordWrap(True)
        self.title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        header.addWidget(self.title, 1)
        self.elapsed = QLabel()
        header.addWidget(self.elapsed)
        self.details = QPushButton("Подробности")
        self.details.setCheckable(True)
        self.details.toggled.connect(self._details)
        header.addWidget(self.details)
        layout.addLayout(header)

        self.panels = QStackedWidget()
        self.panels.setMinimumHeight(155)
        self.panels.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        self.tree = QTreeWidget()
        self.tree.setRootIsDecorated(False)
        self.tree.setUniformRowHeights(True)
        self.tree.setAlternatingRowColors(True)
        self.tree.setStyleSheet("QTreeWidget::item { padding: 4px 6px; }")
        self.tree.setHeaderLabels(["Этап", "Состояние", "Модель", "Попытка", "Время"])
        self.tree.header().setStretchLastSection(False)
        self.tree.header().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.tree.header().setSectionResizeMode(2, QHeaderView.Stretch)
        self.tree.header().setMinimumSectionSize(65)
        self.panels.addWidget(self.tree)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setPlaceholderText("События текущего запуска появятся здесь.")
        self.log.document().setMaximumBlockCount(200)
        self.panels.addWidget(self.log)
        layout.addWidget(self.panels, 1)
        self.summary = QLabel()
        self.summary.setProperty("role", "muted")
        self.summary.setTextFormat(Qt.PlainText)
        self.summary.setWordWrap(True)
        self.summary.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.summary)
        self.active = None
        self.rows = {}

    def _details(self, enabled):
        self.panels.setCurrentWidget(self.log if enabled else self.tree)
        self.details.setText("Этапы" if enabled else "Подробности")

    def start(self, kind, title):
        self.title.setText(title)
        self.title.setToolTip(title)
        self.details.setChecked(False)
        self.tree.clear()
        self.log.clear()
        self.summary.hide()
        self.stage = ""
        self.active = None
        self.started = time.monotonic()
        self.rows = {key: QTreeWidgetItem(self.tree, [NAMES[key], "Ожидание", "—", "—", "—"])
                     for key in STAGES[kind]}
        for item in self.rows.values():
            item.setTextAlignment(3, Qt.AlignCenter)
            item.setTextAlignment(4, Qt.AlignCenter)
        self.times = {key: 0. for key in self.rows}
        self.tick()
        self.consume("Координатор · подготовка задания")

    def _state(self, key, state):
        row = self.rows[key]
        row.setText(1, state)
        font = row.font(0)
        font.setBold(key == self.active)
        row.setFont(0, font)
        row.setForeground(1, self.palette().brush(QPalette.Link if key == self.active else QPalette.Text))

    def _close_stage(self, state, now):
        if self.active is None:
            return
        key = self.active
        self.times[key] += now - self.since
        self.rows[key].setText(4, duration(self.times[key]))
        self.active = None
        self._state(key, state)

    def tick(self, now=None):
        now = time.monotonic() if now is None else now
        self.elapsed.setText(duration(now - self.started))
        if self.active is not None:
            self.rows[self.active].setText(4, duration(self.times[self.active] + now - self.since))

    def consume(self, event, timestamp=None):
        """Use worker timestamps so GUI queue delays do not distort individual stages."""
        now = time.monotonic() if timestamp is None else timestamp
        if isinstance(event, dict):
            key = event.get("role") or self.active
            model = str(event.get("model", ""))
            attempt = str(event.get("attempt", ""))
            message = event.get("message") or " · ".join(filter(None, (
                NAMES.get(key, ""), model, f"попытка {attempt}" if attempt else "")))
        else:
            message = str(event)
            label = message.partition(" · ")[0]
            key = ROLE_BY_LABEL.get(label)
            if "Windows Sandbox" in message and key in (None, "tester"):
                key = "sandbox"
            model = attempt = ""
        if key in self.rows:
            if key != self.active:
                self._close_stage("Выполнено", now)
                self.active = key
                self.since = now
                self._state(key, "В работе")
                self.tree.scrollToItem(self.rows[key])
            if model:
                self.rows[key].setText(2, model)
                self.rows[key].setToolTip(2, model)
            if attempt:
                self.rows[key].setText(3, attempt)
        self.tick(now)
        # The table already shows the model and attempt. Keep the current step in
        # the workshop status while recording every provider event in the log.
        self.log.appendPlainText(f"{self.elapsed.text()}   {message}")
        if (not isinstance(event, dict) or event.get("message")
                or not self.stage.startswith(NAMES.get(key, "") + " · ")):
            self.stage = message
        return self.stage

    def _line(self, message):
        self.summary.setText(message)
        self.log.appendPlainText(f"{self.elapsed.text()}   {message}")

    def finish(self, *, cancelled=False, error=False, result=None):
        now = time.monotonic()
        self.tick(now)
        self.summary.show()
        self._close_stage("Отменено" if cancelled else "Ошибка" if error else "Выполнено", now)
        for key, item in self.rows.items():
            if item.text(1) == "Ожидание":
                self._state(key, "Не запускался")
        if cancelled:
            self._line("Операция отменена.")
        elif error:
            self._line("Ошибка. Подробности в сообщении ниже.")
        elif isinstance(result, dict):
            if "sandbox" in self.rows:
                if (self.rows["sandbox"].text(1) != "Не запускался"
                        and result.get("tests_passed", result.get("passed")) is False):
                    self._state("sandbox", "Не пройдено")
                if (result.get("review_approved") is False and "reviewer" in self.rows
                        and self.rows["reviewer"].text(1) != "Не запускался"):
                    self._state("reviewer", "Отклонено")
            message = result.get("message") or ("Проверка пройдена." if result.get("passed")
                                                else "Проверка не пройдена.")
            self._line(result.get("measured_benefit") or message)
        elif isinstance(result, list):
            self._line(f"Анализ завершён. Подтверждено предложений · {len(result)}")
        else:
            self._line("Изменения готовы для просмотра. Пользу предстоит проверить в Windows Sandbox.")
