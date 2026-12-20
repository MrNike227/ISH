"""Read-only history queries and the virtualised Qt conversation sidebar."""
from __future__ import annotations

import sqlite3
import threading
from contextlib import closing
from pathlib import Path

from PySide6.QtCore import QAbstractListModel, QModelIndex, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFontMetrics, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QListView, QPushButton, QStyledItemDelegate, QStyle, QVBoxLayout,
)

from conversation_store import Store, pretty_time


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
