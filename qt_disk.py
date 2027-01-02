"""Disk maintenance in Qt. Inspection and each file operation require a user gesture."""
from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDialog, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QPlainTextEdit,
    QProgressBar, QPushButton, QSizePolicy, QTabBar, QTableView, QVBoxLayout, QWidget,
)

import disk_cleanup as service
from disk_cleanup import quantity
from disk_inventory import system_drive

KINDS = ("temp", "file", "program")
TITLES = ("Временные", "Крупные файлы", "Программы")
GUIDANCE = {
    "temp": "Временные файлы старше 7 дней. Отметьте только те, которые вам больше не нужны.",
    "file": "Медиа и архивы от 100 МиБ. При переносе старые ссылки могут перестать работать.",
    "program": "Выберите строку для инструкции. Размеры приблизительные. ИШ не перемещает папки установленных программ.",
}


def _label(text=""):
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    return label


def _dialog(parent, title, explanation, text, action=None):
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    dialog.resize(690, 480)
    layout = QVBoxLayout(dialog)
    layout.addWidget(_label(explanation))
    body = QPlainTextEdit()
    body.setReadOnly(True)
    body.setPlainText(text)
    layout.addWidget(body, 1)
    footer = QHBoxLayout()
    footer.addStretch()
    close = QPushButton("Отмена" if action else "Закрыть")
    close.setDefault(True)
    close.clicked.connect(dialog.reject)
    footer.addWidget(close)
    if action:
        accept = QPushButton(action)
        accept.setAutoDefault(False)
        accept.clicked.connect(dialog.accept)
        footer.addWidget(accept)
    layout.addLayout(footer)
    close.setFocus()
    return dialog.exec() == QDialog.Accepted


class _Table(QTableView):
    def sizeHint(self):
        # Let the outer scroll area account for the wrapped status and action row.
        hint = super().sizeHint()
        hint.setHeight(self.minimumHeight())
        return hint


class Files(QAbstractTableModel):
    selection = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self.rows = []
        self.checked = set()
        self.kind = "temp"

    def load(self, inventory, kind, query):
        self.beginResetModel()
        self.kind = kind
        self.checked.clear()
        key = query.casefold().strip()
        self.rows = [row for row in inventory.items if row.kind == kind and
                     (not key or key in row.name.casefold() or key in str(row.path or "").casefold())] if inventory else []
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else 3

    def headerData(self, section, orientation, role):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            headers = ("Программа", "Оценка", "Способ") if self.kind == "program" else ("Файл", "Размер", "Папка")
            return headers[section]

    def data(self, index, role):
        if not index.isValid():
            return None
        row = self.rows[index.row()]
        if role == Qt.CheckStateRole and index.column() == 0 and self.kind != "program":
            return Qt.Checked if index.row() in self.checked else Qt.Unchecked
        if role != Qt.DisplayRole:
            return None
        if index.column() == 0:
            return row.name
        if index.column() == 1:
            return quantity(row.size)
        if self.kind == "program":
            return {"ollama": "ИШ → Ollama", "steam": "Через Steam"}.get(row.action, "Проверить в Windows")
        return str(row.path.parent)

    def flags(self, index):
        flags = super().flags(index)
        if index.isValid() and index.column() == 0 and self.kind != "program":
            return flags | Qt.ItemIsUserCheckable
        return flags

    def setData(self, index, value, role):
        if role != Qt.CheckStateRole or not self.flags(index) & Qt.ItemIsUserCheckable:
            return False
        if Qt.CheckState(value) == Qt.Checked:
            self.checked.add(index.row())
        else:
            self.checked.discard(index.row())
        self.dataChanged.emit(index, index, [Qt.CheckStateRole])
        self.selection.emit()
        return True

    def toggle_all(self):
        if self.kind != "temp" or not self.rows:
            return
        self.checked = set() if self.checked else set(range(len(self.rows)))
        self.dataChanged.emit(self.index(0, 0), self.index(len(self.rows) - 1, 0), [Qt.CheckStateRole])
        self.selection.emit()

    def chosen(self):
        return tuple(self.rows[i] for i in sorted(self.checked))


class DiskPage(QWidget):
    progress = Signal(str, int, int)

    def __init__(self, window):
        super().__init__()
        self.host = window
        self.inventory = None
        self.running = self.writing = self.closed = False
        self.stop = threading.Event()
        self.last_report = ""
        self.available = service.WINDOWS and not window.smoke
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 10, 16, 10)
        head = QHBoxLayout()
        title = QLabel(f"Диск {system_drive()}")
        title.setProperty("role", "title")
        head.addWidget(title)
        head.addStretch()
        self.report = QPushButton("Отчёт")
        self.report.clicked.connect(self._details)
        self.report.hide()
        self.storage = QPushButton("Хранилище Windows")
        self.storage.clicked.connect(lambda: self._system("storagesense"))
        self.scan = QPushButton("Анализировать")
        self.scan.setProperty("role", "primary")
        self.scan.clicked.connect(self._scan)
        self.cancel = QPushButton("Остановить")
        self.cancel.clicked.connect(self.request_stop)
        for control in (self.report, self.storage, self.scan, self.cancel):
            head.addWidget(control)
        layout.addLayout(head)
        self.space = _label("Анализ выполняется на этом компьютере. Без подтверждения файлы останутся на месте."
                            if self.available or window.smoke else "Проверка системного диска доступна в Windows.")
        layout.addWidget(self.space)
        self.bar = QProgressBar()
        self.bar.setFixedHeight(7)
        self.bar.setTextVisible(False)
        self.bar.hide()
        layout.addWidget(self.bar)
        self.tabs = QTabBar()
        self.tabs.setExpanding(False)
        self.tabs.setObjectName("diskTabs")
        self.tabs.setUsesScrollButtons(True)
        for title in TITLES:
            self.tabs.addTab(title)
        layout.addWidget(self.tabs)
        self.guidance = _label()
        self.guidance.setProperty("role", "muted")
        layout.addWidget(self.guidance)
        controls = QHBoxLayout()
        self.filter = QLineEdit()
        self.filter.setClearButtonEnabled(True)
        self.filter.setPlaceholderText("Фильтр по имени или пути")
        self.filter.setToolTip("При смене фильтра или вкладки отметки снимаются.")
        controls.addWidget(self.filter, 1)
        self.all = QPushButton("Отметить все")
        controls.addWidget(self.all)
        layout.addLayout(controls)
        self.table = _Table()
        self.model = Files(self.table)
        self.table.setModel(self.model)
        self.table.setMinimumHeight(100)
        self.table.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.table.setObjectName("diskFiles")
        self.table.verticalHeader().hide()
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setSelectionBehavior(QTableView.SelectRows)
        self.table.setSelectionMode(QTableView.SingleSelection)
        self.table.setEditTriggers(QTableView.NoEditTriggers)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        layout.addWidget(self.table, 1)
        self.info = QPlainTextEdit()
        self.info.setReadOnly(True)
        layout.addWidget(self.info)
        bottom = QHBoxLayout()
        self.status = _label()
        bottom.addWidget(self.status, 1)
        self.action = QPushButton()
        self.action.setProperty("role", "primary")
        self.action.clicked.connect(self._act)
        bottom.addWidget(self.action)
        layout.addLayout(bottom)
        self.all.clicked.connect(self.model.toggle_all)
        self.model.selection.connect(self._controls)
        self.tabs.currentChanged.connect(self._tab)
        self.filter.textChanged.connect(self._populate)
        self.table.selectionModel().currentRowChanged.connect(self._row)
        self.progress.connect(self._progress)
        self._populate()

    def _tab(self):
        self.filter.clear()
        self._populate()

    def _populate(self):
        kind = KINDS[self.tabs.currentIndex()]
        self.model.load(self.inventory, kind, self.filter.text())
        self.guidance.setText(GUIDANCE[kind])
        lines = 5 if kind == "program" else 2
        self.info.setFixedHeight(max(62, self.info.fontMetrics().lineSpacing() * lines + 22))
        if self.model.rows:
            self.table.selectRow(0)
        self._row()

    def _current(self):
        i = self.table.currentIndex().row()
        return self.model.rows[i] if 0 <= i < len(self.model.rows) else None

    def _row(self):
        current = self._current()
        if current:
            text = f"{current.path or current.name}\n{current.detail}"
        elif not self.inventory:
            text = "Нажмите «Анализировать», чтобы увидеть список и размеры файлов."
        elif self.filter.text():
            text = "Совпадений нет. Измените фильтр."
        else:
            text = "Подходящих записей не найдено. Проверьте ограничения сканирования в отчёте."
        self.info.setPlainText(text)
        self._controls()

    def _controls(self):
        idle = not self.running
        enabled = idle and self.available
        self.scan.setVisible(idle)
        self.scan.setEnabled(enabled)
        self.storage.setEnabled(enabled)
        self.cancel.setVisible(self.running)
        self.cancel.setEnabled(not self.stop.is_set())
        self.report.setVisible(bool(self.last_report) and idle)
        self.tabs.setEnabled(idle)
        self.filter.setEnabled(idle and self.inventory is not None)
        self.table.setEnabled(idle)
        self.all.setVisible(self.model.kind == "temp")
        self.all.setText("Снять отметки" if self.model.checked else "Отметить все")
        self.all.setEnabled(enabled and bool(self.model.rows))
        program = self.model.kind == "program"
        chosen = self.model.chosen()
        item = self._current()
        self.action.setEnabled(enabled and (bool(item) if program else bool(chosen)))
        if program:
            self.action.setText("Настройки Ollama" if item and item.action == "ollama" else "Приложения Windows")
            self.action.setVisible(not item or item.action != "steam")
        else:
            self.action.show()
            self.action.setText("Удалить выбранное…" if self.model.kind == "temp" else "Перенести…")
        if idle:
            text = f"Показано · {len(self.model.rows)}"
            if chosen:
                text = f"Выбрано · {len(chosen)}   ·   {quantity(sum(item.size for item in chosen))}"
            self.status.setText(text if self.inventory else "Анализ не запускался")

    def _system(self, section):
        if self.available and not self.running and section in ("appsfeatures", "storagesense"):
            if not QDesktopServices.openUrl(QUrl("ms-settings:" + section)):
                self.status.setText("Откройте «Параметры» Windows вручную.")

    def _act(self):
        if self.running or not self.available or not self.inventory:
            return
        if self.model.kind == "program":
            current = self._current()
            if current and current.action == "ollama":
                self.host.show_page("settings").open_tab("ollama")
            elif current and current.action == "apps":
                self._system("appsfeatures")
            return
        selected = self.model.chosen()
        if not selected:
            return
        inventory = self.inventory
        folder = None
        total = quantity(sum(item.size for item in selected))
        if self.model.kind == "temp":
            verb = "Удалить безвозвратно"
            warning = "Файлы будут удалены без корзины. Восстановить их из ИШ нельзя."
        else:
            path = QFileDialog.getExistingDirectory(self, "Папка на другом локальном диске", "",
                                                   QFileDialog.ShowDirsOnly | QFileDialog.DontResolveSymlinks)
            if not path:
                return
            folder = Path(path)
            verb = "Перенести файлы"
            warning = ("Оригинал удаляется после проверки копии. "
                       "Старые пути и ярлыки перестанут работать. Существующие файлы не заменяются.")
        prompt = f"Выбрано файлов · {len(selected)}   ·   {total}\n{warning}"
        listing = "\n".join(f"{quantity(item.size)}   {item.path}" for item in selected)
        if folder:
            listing = f"Папка назначения · {folder}\n\n" + listing
        if not _dialog(self, verb, prompt, listing, verb) or inventory is not self.inventory:
            return
        self._launch(verb, lambda config, stop, progress: service.apply_selection(
            inventory, selected, config, stop, progress, folder=folder), writing=True)

    def _scan(self):
        self._launch("Анализ диска", service.inspect_disk, writing=False)

    def _launch(self, title, function, *, writing):
        if self.running or self.closed or not self.available:
            return
        if (self.host.closing.is_set() or self.host._database_restore_in_progress or self.host.updates.busy
                or ("settings" in self.host.pages and self.host.settings.stop is not None)):
            self.status.setText("Дождитесь завершения обновления, восстановления или работы с моделями.")
            return
        self.running, self.writing = True, writing
        self.stop = stop = threading.Event()
        self.status.setText(title + "…")
        self.bar.setRange(0, 0)
        self.bar.show()
        self._controls()
        config = {key: self.host.config.get(key, "") for key in
                  ("install_root_dir", "install_dir", "ollama_url", "updates_dir", "backup_dir")}
        progress = self.progress.emit
        try:
            self.host.tasks.submit(title, lambda: function(config, stop, progress), self._done, self._failed)
        except RuntimeError as error:
            self._failed(error)

    def _progress(self, phase, count, size):
        if self.running and not self.stop.is_set():
            label = f"{count} из {size}" if self.writing else f"проверено {count} · найдено {size}"
            self.status.setText(f"{phase} · {label}")

    def request_stop(self):
        self.stop.set()
        self.cancel.setEnabled(False)
        self.status.setText("Остановка после текущей операции…")

    def _show_inventory(self):
        data = self.inventory
        if data.total and data.free is not None:
            self.space.setText(f"Свободно {quantity(data.free)} из {quantity(data.total)} · занято "
                               f"{(1 - data.free / data.total):.0%}")
            self.bar.setRange(0, 1000)
            self.bar.setValue(round(1000 * (data.total - data.free) / data.total))
            self.bar.show()
        else:
            self.bar.hide()
            self.space.setText("Размер диска недоступен.")
        for i, kind in enumerate(KINDS):
            group = [item for item in data.items if item.kind == kind]
            value = str(len(group)) if kind == "program" else quantity(sum(item.size for item in group))
            self.tabs.setTabText(i, f"{TITLES[i]} · {value}")
        self._populate()

    def _done(self, result):
        if self.closed:
            return
        self.running = self.writing = False
        if isinstance(result, service.Result):
            self.inventory = result.inventory
            title = "Остановлено" if result.cancelled else "Готово"
            summary = f"{title} · обработано {result.completed} ({quantity(result.size)}) · пропущено {result.skipped}"
            self.last_report = summary + "\n\n" + result.details
        else:
            self.inventory = result
            summary = f"Проверено {result.visited} · найдено {len(result.items)} · пропущено {result.skipped}"
            if result.notes:
                summary += " · см. отчёт"
            self.last_report = "\n".join([summary, *result.notes,
                "Обход ограничен выбранными категориями. Защищённые и неподдерживаемые пути пропускаются. "
                "Размеры по категориям не гарантируют освобождение такого же объёма на диске."])
        self._show_inventory()
        self.status.setText(summary)

    def _failed(self, error):
        if self.closed:
            return
        if self.writing:
            self.inventory = None
            self.last_report = "Не удалось завершить операцию. Проверьте файлы и повторите анализ."
            self.space.setText(self.last_report)
            for i, title in enumerate(TITLES):
                self.tabs.setTabText(i, title)
            self._populate()
        self.running = self.writing = False
        self.bar.hide()
        if self.inventory:
            self._show_inventory()
        self._controls()
        self.status.setText("Анализ остановлен. Новые результаты не сохранены." if isinstance(error, InterruptedError)
                            else "Не удалось завершить операцию. " + str(error)[:200])

    def _details(self):
        _dialog(self, "Отчёт по диску", "Последняя операция. Отчёт хранится в памяти до следующей операции.",
                self.last_report)

    def shutdown(self):
        self.closed = True
        self.stop.set()
