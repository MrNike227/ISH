"""Local window layout, diagnostics viewer and minimal recovery screen."""
from __future__ import annotations

from PySide6.QtCore import QByteArray, Qt, QTimer
from PySide6.QtWidgets import (
    QApplication, QDialog, QHBoxLayout, QLabel, QListWidget, QMessageBox, QPlainTextEdit,
    QPushButton, QSizePolicy, QSplitter, QVBoxLayout, QWidget,
)

from app_helpers import atomic_json_save
from qt_health import small_json


class LayoutState:
    """Store geometry and static tab indices only. Never save widget contents."""

    def __init__(self, path=None):
        self.path = path
        self.state = small_json(path, 64_000) if path else {}

    def first_page(self, available):
        page = self.state.get("page")
        return page if isinstance(page, str) and page in available else "chat"

    def restore_window(self, window):
        geometry = self.state.get("geometry")
        if isinstance(geometry, str) and len(geometry) <= 1024:
            # Qt adjusts the coordinates when the previous display has been disconnected.
            window.restoreGeometry(QByteArray.fromBase64(geometry.encode("ascii", "ignore")))

    def restore_page(self, name, page):
        data = self.state.get(name)
        if not isinstance(data, dict):
            return
        for key, owner in (("tab", page), ("discord", getattr(page, "discord", None))):
            tabs = getattr(owner, "tabs", None)
            index = data.get(key)
            if tabs is not None and type(index) is int and 0 <= index < tabs.count() and tabs.isTabVisible(index):
                tabs.setCurrentIndex(index)
        sizes = data.get("panels")
        if isinstance(sizes, list):
            for split, widths in zip(page.findChildren(QSplitter), sizes):
                if (isinstance(widths, list) and len(widths) == split.count()
                        and all(type(w) is int and 1 <= w <= 32768 for w in widths)):
                    split.setSizes(widths)
        if name == "chat" and data.get("hidden") is True:
            page.sidebar.hide()

    def save(self, window):
        if not self.path:
            return
        self.state.update(page=window.current,
                          geometry=bytes(window.saveGeometry().toBase64()).decode("ascii"))
        for name in window.pages:
            page = getattr(window, name)
            data = {}
            for key, owner in (("tab", page), ("discord", getattr(page, "discord", None))):
                tabs = getattr(owner, "tabs", None)
                if tabs is not None:
                    data[key] = tabs.currentIndex()
            panels = [s.sizes() for s in page.findChildren(QSplitter)]
            if name == "chat":
                data["hidden"] = page.sidebar.isHidden()
                old = self.state.get(name)
                if data["hidden"]:
                    panels = old.get("panels", []) if isinstance(old, dict) else []
                    if getattr(page, "visible_widths", None):
                        panels = [page.visible_widths]
            data["panels"] = panels
            self.state[name] = data
        atomic_json_save(self.path, self.state)


class Problems(QWidget):
    def __init__(self, log):
        super().__init__()
        self.log = log
        self.revision = -1
        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        self.summary = QLabel()
        self.summary.setProperty("role", "muted")
        self.summary.setWordWrap(True)
        top.addWidget(self.summary, 1)
        self.copy = QPushButton("Скопировать запись")
        self.copy.clicked.connect(self._copy)
        self.clear = QPushButton("Очистить журнал")
        self.clear.clicked.connect(self._clear)
        top.addWidget(self.copy)
        top.addWidget(self.clear)
        layout.addLayout(top)
        split = QSplitter(Qt.Vertical)
        self.listing = QListWidget()
        self.listing.setTextElideMode(Qt.ElideRight)
        self.listing.currentRowChanged.connect(self._selected)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        split.addWidget(self.listing)
        split.addWidget(self.details)
        split.setMinimumHeight(150)
        split.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        split.setSizes([280, 150])
        layout.addWidget(split)
        self.timer = QTimer(self, interval=800)
        self.timer.timeout.connect(self.refresh)
        self.refresh()

    def _selected(self, index):
        self.details.setPlainText(self.entries[index].text() if 0 <= index < len(self.entries) else "")
        self.copy.setText("Скопировать запись")

    def refresh(self):
        if self.revision == self.log.revision:
            return
        previous = self.details.toPlainText()
        self.revision = self.log.revision
        self.entries = self.log.snapshot()
        self.listing.clear()
        index = 0
        for i, entry in enumerate(self.entries):
            self.listing.addItem(f"{entry.when}    {entry.area}    ·    {entry.title}")
            if entry.text() == previous:
                index = i
        self.listing.setCurrentRow(index)
        self.copy.setEnabled(bool(self.entries))
        self.clear.setEnabled(bool(self.entries))
        count = len(self.entries)
        text = f"Записей {count} из 100. Тексты запросов и ответов не сохраняются." if count else "Ошибок пока нет."
        if not self.log.persistent and self.log.path:
            text += " Не удалось записать журнал на диск."
        self.summary.setText(text)

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()
        self.timer.start()

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def _copy(self):
        QApplication.clipboard().setText(self.details.toPlainText())
        self.copy.setText("Скопировано")

    def _clear(self):
        if QMessageBox.question(self, "Очистка журнала", "Удалить все записи диагностики?",
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
            self.log.clear()
            self.refresh()


def recovery_dialog(log, *, automatic):
    """No DB, user configuration, model, updater or plugin manager required."""
    dialog = QDialog()
    dialog.setWindowTitle("ISH · Безопасный режим")
    dialog.resize(780, 560)
    layout = QVBoxLayout(dialog)
    title = QLabel("Безопасный режим")
    title.setProperty("role", "title")
    layout.addWidget(title)
    info = QLabel(("Два предыдущих сеанса завершились неожиданно. " if automatic else "") +
                  "База данных, настройки, плагины и фоновые задачи отключены. "
                  "Можно изучить журнал и повторить запуск без сохранённой раскладки окна.")
    info.setWordWrap(True)
    layout.addWidget(info)
    layout.addWidget(Problems(log), 1)
    actions = QHBoxLayout()
    for label, result in (("Обычный запуск", 1), ("Без раскладки", 2),
                          ("Классический режим", 3), ("Закрыть", 0)):
        button = QPushButton(label)
        button.setAutoDefault(False)
        button.clicked.connect(lambda checked=False, value=result: dialog.done(value))
        actions.addWidget(button)
    layout.addLayout(actions)
    return dialog.exec()
