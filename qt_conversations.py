"""Read-only history queries and the virtualised Qt conversation sidebar."""
from __future__ import annotations

import sqlite3
import threading
from collections import deque
from contextlib import closing
from pathlib import Path

from PySide6.QtCore import QAbstractListModel, QModelIndex, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFontMetrics, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QListView, QListWidget, QPushButton, QSizePolicy, QStyledItemDelegate, QStyle, QVBoxLayout,
)

from conversation_store import Store, pretty_time
from history_search import LIMIT, protected_text, search_history, still_available


class HistoryReader(Store):
    """Reuse the Store queries without schema writes or sharing its connection."""

    def __init__(self, path: Path, stop: threading.Event) -> None:
        self._temporary = None
        self.db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        self.db.row_factory = sqlite3.Row
        self.db.create_function("fold", 1, lambda value: str(value or "").casefold())
        self.db.set_progress_handler(stop.is_set, 1000)


def read_history(path, search, temporary, stop):
    if stop.is_set():
        return [], []
    with closing(HistoryReader(path, stop)) as reader:
        rows, folders = reader.list_conversations(search), reader.folders()
    if temporary:
        rows.extend(temporary)
        rows.sort(key=lambda row: (row["pinned"], row["updated_at"]), reverse=True)
    return rows, folders


class ConversationModel(QAbstractListModel):
    Row = Qt.ItemDataRole.UserRole + 1

    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows = []

    def replace(self, rows):
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self.rows):
            return None
        row = self.rows[index.row()]
        if role == self.Row:
            return row
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.AccessibleTextRole):
            return row["title"]
        return None


class ConversationDelegate(QStyledItemDelegate):
    """Only paint visible rows. No per-chat widget or document allocations."""

    def sizeHint(self, option, index):
        return QSize(140, max(68, 2 * option.fontMetrics.height() + 26))

    def paint(self, painter, option, index):
        row = index.data(ConversationModel.Row)
        if row is None:
            return
        painter.save()
        rect = option.rect.adjusted(0, 2, 0, -2)
        selected = option.state & QStyle.StateFlag.State_Selected
        light = option.palette.base().color().lightness() > 128
        if selected or option.state & QStyle.StateFlag.State_MouseOver:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            fill, hover = ("#e6defd", "#eff1fa") if light else ("#393052", "#272e3d")
            painter.setBrush(QColor(fill if selected else hover))
            painter.drawRoundedRect(rect, 8, 8)
        lines = rect.adjusted(10, 8, -10, -8)
        upper = lines.adjusted(0, 0, 0, -lines.height() // 2)
        lower = lines.adjusted(0, lines.height() // 2, 0, 0)
        align = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        title = ("●  " if row["pinned"] else "") + row["title"]
        font = option.font
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(option.palette.text().color())
        painter.drawText(upper, align, QFontMetrics(font).elidedText(
            title, Qt.TextElideMode.ElideRight, upper.width()))
        font.setBold(False)
        painter.setFont(font)
        muted = "#4d5470" if light else "#9daac0"
        painter.setPen(QColor(muted))
        snippet = " ".join((row["snippet"] or row["folder"] or "Нет сообщений").split())
        date = pretty_time(row["updated_at"])[:5]
        painter.drawText(lower, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, date)
        painter.drawText(lower, align, option.fontMetrics.elidedText(
            snippet, Qt.TextElideMode.ElideRight, lower.width() - option.fontMetrics.horizontalAdvance(date) - 10))
        painter.restore()


class ConversationSidebar(QFrame):
    opened = Signal(str)
    created = Signal(bool)
    menu_requested = Signal(str)
    history_requested = Signal()

    def __init__(self, window):
        super().__init__()
        self.host = window
        self.setProperty("role", "panel")
        self.setMinimumWidth(207)
        self.setMaximumWidth(360)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 12, 10, 10)
        new = QPushButton("＋  Новый чат")
        new.setProperty("role", "primary")
        new.setToolTip("Новый диалог (Ctrl+N)")
        new.clicked.connect(lambda: self.created.emit(False))
        layout.addWidget(new)
        temporary = QPushButton("Временный чат")
        temporary.setToolTip("Только локально. История исчезнет после выхода из ISH.")
        temporary.clicked.connect(lambda: self.created.emit(True))
        layout.addWidget(temporary)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Поиск в чатах")
        self.search.setClearButtonEnabled(True)
        layout.addWidget(self.search)
        history = QPushButton("Поиск по смыслу")
        history.setToolTip("Искать по сообщениям в сохранённых диалогах (Ctrl+Shift+F)")
        history.clicked.connect(self.history_requested)
        layout.addWidget(history)
        self.folders = QComboBox()
        self.folders.addItem("Все папки", "")
        self.folders.currentIndexChanged.connect(self._apply_filter)
        layout.addWidget(self.folders)
        header = QHBoxLayout()
        label = QLabel("ДИАЛОГИ")
        label.setProperty("role", "muted")
        header.addWidget(label)
        self.count = QLabel()
        self.count.setProperty("role", "muted")
        header.addWidget(self.count, alignment=Qt.AlignmentFlag.AlignRight)
        layout.addLayout(header)
        self.model = ConversationModel(self)
        self.list = QListView()
        self.list.setModel(self.model)
        self.list.setItemDelegate(ConversationDelegate(self.list))
        self.list.setUniformItemSizes(True)
        self.list.setMouseTracking(True)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.list.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._open_menu)
        self.list.selectionModel().currentChanged.connect(self._open)
        layout.addWidget(self.list, 1)
        self.current_id = None
        self.rows = []
        self._stop = threading.Event()
        self._delay = QTimer(self, singleShot=True, interval=190)
        self._delay.timeout.connect(self.reload)
        self.search.textChanged.connect(self._schedule)

    def _open(self, index):
        row = index.data(ConversationModel.Row)
        if row and row["id"] != self.current_id:
            self.opened.emit(row["id"])

    def _open_menu(self, point):
        row = self.list.indexAt(point).data(ConversationModel.Row)
        if row:
            self.menu_requested.emit(row["id"])

    def select(self, cid):
        self.current_id = cid
        index = next((self.model.index(i) for i, row in enumerate(self.model.rows)
                      if row["id"] == cid), QModelIndex())
        self.list.setCurrentIndex(index)

    def cancel(self):
        self._delay.stop()
        self._stop.set()

    def _schedule(self):
        self.cancel()
        self._delay.start()

    def reload(self):
        self.cancel()
        stop = self._stop = threading.Event()
        store, search = self.host.store, self.search.text().strip()

        def apply(result):
            if stop.is_set():
                return
            self.rows, names = result
            folder = self.folders.currentData()
            self.folders.blockSignals(True)
            self.folders.clear()
            self.folders.addItem("Все папки", "")
            for name in names:
                self.folders.addItem(name, name)
            self.folders.setCurrentIndex(max(0, self.folders.findData(folder)))
            self.folders.blockSignals(False)
            self._apply_filter()

        # In-memory databases are confined to the GUI thread owning the store.
        if str(store.path) == ":memory:":
            apply((store.list_conversations(search), store.folders()))
            return
        transient = store._temporary
        temporary = transient.list_conversations(search) if transient else []
        path = store.path
        self.host.tasks.submit(
            "Поиск в чатах" if search else "Список диалогов",
            lambda: read_history(path, search, temporary, stop), apply,
            lambda exc: None if stop.is_set() else self.host.notify(str(exc)),
        )

    def _apply_filter(self):
        folder = self.folders.currentData()
        self.model.replace([r for r in self.rows if r["folder"] == folder] if folder else self.rows)
        self.count.setText(str(self.model.rowCount()))
        self.select(self.current_id)


class HistoryDialog(QDialog):
    """Search only after an explicit request. Workers own SQL and local embedding calls."""

    selected = Signal(object)

    def __init__(self, parent, host, project, query=""):
        super().__init__(parent)
        self.host = host
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle("Поиск по смыслу")
        self.resize(730, 480)
        self.stop = None
        self.task = None
        self.counts = deque(maxlen=1)
        self.timer = QTimer(self, interval=300)
        self.timer.timeout.connect(self._progress)
        self.finished.connect(self.cancel)
        layout = QVBoxLayout(self)
        heading = QHBoxLayout()
        heading.addWidget(QLabel("Область поиска"))
        self.scope = QComboBox()
        self.scope.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.scope.addItem("Диалоги без проекта", None)
        for row in host.store.workspace.projects():
            self.scope.addItem("Проект · " + row["title"], row["id"])
        self.scope.addItem("Все доступные диалоги", "all")
        if project is not None:
            self.scope.setCurrentIndex(self.scope.findData(project))
        heading.addWidget(self.scope, 1)
        layout.addLayout(heading)
        note = QLabel("Только локальный поиск. Временные и исключённые диалоги, вложения "
                      "и сообщения с распознанными секретами пропускаются.")
        note.setWordWrap(True)
        note.setProperty("role", "muted")
        layout.addWidget(note)
        form = QHBoxLayout()
        self.query = QLineEdit()
        self.query.setPlaceholderText("Что мы обсуждали?")
        self.query.setMaxLength(300)
        self.query.setText(query)
        self.query.setClearButtonEnabled(True)
        self.query.returnPressed.connect(self.start)
        form.addWidget(self.query, 1)
        self.run = QPushButton("Найти")
        self.run.setAutoDefault(False)
        self.run.clicked.connect(self.start)
        self.run.setProperty("role", "primary")
        form.addWidget(self.run)
        layout.addLayout(form)
        self.status = QLabel()
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.matches = QListWidget()
        self.matches.setWordWrap(True)
        self.matches.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.matches.setSpacing(4)
        self.matches.itemActivated.connect(self._show_result)
        layout.addWidget(self.matches, 1)
        footer = QHBoxLayout()
        back = QPushButton("Закрыть")
        back.setAutoDefault(False)
        back.clicked.connect(self.reject)
        footer.addWidget(back)
        footer.addStretch()
        self.jump = QPushButton("Показать сообщение")
        self.jump.setAutoDefault(False)
        self.jump.clicked.connect(self._show_result)
        self.jump.setEnabled(False)
        footer.addWidget(self.jump)
        layout.addLayout(footer)
        self.scope.currentIndexChanged.connect(self._reset)
        self.query.textChanged.connect(self._reset)
        self.query.setFocus()

    def cancel(self):
        if self.stop is not None:
            self.stop.set()
            self.task.cancel()
            self._busy(False)

    def _reset(self):
        self.cancel()
        self.matches.clear()
        self.jump.setEnabled(False)
        self.status.clear()

    def _busy(self, active):
        self.run.setText("Остановить" if active else "Найти")
        self.query.setEnabled(not active)
        self.scope.setEnabled(not active)
        if active:
            self.timer.start()
        else:
            self.stop = self.task = None
            self.timer.stop()

    def _progress(self):
        if self.counts:
            self.status.setText(f"Поиск по истории · просмотрено сообщений {self.counts[-1]}")

    def start(self):
        if self.stop is not None:
            self.cancel()
            self.status.setText("Поиск остановлен.")
            return
        self._reset()
        query = self.query.text().strip()
        if not query or protected_text(query):
            self.status.setText("Введите запрос без личных данных и ключей.")
            return
        path = self.host.store.path
        cfg = self.host.config
        project = self.scope.currentData()
        pressure = getattr(getattr(self.host, "resource_governor", None), "last_snapshot", None)
        settings = dict(
            enabled=cfg.get("memory_semantic_enabled", True),
            pressure=getattr(pressure, "system_pressure", False) is True,
            model=cfg.get("memory_embedding_model", "nomic-embed-text"),
            base=cfg.get("ollama_url", ""),
            project=project, all_projects=project == "all",
        )
        self.status.setText("Ищу в сохранённых сообщениях…")
        self._busy(True)
        counts = self.counts = deque(maxlen=1)
        stop = self.stop = threading.Event()

        def done(result):
            if stop.is_set():
                return
            self._busy(False)
            mode = "Смысловой поиск" if result.semantic else "Поиск по словам"
            text = f"{mode} · проверено сообщений {result.scanned} · показано {len(result.hits)}"
            if len(result.hits) == LIMIT:
                text += " лучших совпадений"
            if not result.hits:
                text = f"Совпадений нет. Проверено сообщений {result.scanned}."
            self.status.setText(" ".join((result.reason, text)).strip())
            for hit in result.hits:
                title = "  ·  ".join(filter(None, (hit.title, hit.project, hit.author, pretty_time(hit.timestamp))))
                self.matches.addItem(title + "\n" + hit.excerpt)
                self.matches.item(self.matches.count() - 1).setData(Qt.UserRole, hit)
            if result.hits:
                self.matches.setCurrentRow(0)
                self.jump.setEnabled(True)
                self.matches.setFocus()

        def failed(_):
            if not stop.is_set():
                self._busy(False)
                self.status.setText("Не удалось прочитать историю. Повторите поиск.")

        self.task = self.host.tasks.submit("Поиск по смыслу", lambda: search_history(
            path, query, stop, progress=counts.append, **settings), done, failed)

    def _show_result(self):
        item = self.matches.currentItem()
        if item is None:
            return
        hit = item.data(Qt.UserRole)
        project = self.scope.currentData()
        if not still_available(self.host.store.db, hit, project, project == "all"):
            self._reset()
            self.status.setText("Сообщение больше недоступно. Повторите поиск.")
            return
        self.selected.emit(hit)
        self.accept()
