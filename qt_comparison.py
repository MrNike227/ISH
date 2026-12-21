"""Read-only comparison of validated ISH changes, with virtualized, aligned source rows."""
from __future__ import annotations

import re
from bisect import bisect_right
from dataclasses import dataclass
from difflib import SequenceMatcher
from itertools import groupby

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt
from PySide6.QtGui import QColor, QFontDatabase, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QHBoxLayout, QHeaderView, QLabel, QPushButton,
    QSizePolicy, QStyle, QStyledItemDelegate, QTableView, QVBoxLayout,
)

from self_improvement import split_multi_file_unified_diff
from workshop_service import validate_patch


@dataclass(frozen=True)
class Block:
    row: int
    left: int
    right: int
    removed: int
    added: int


class Comparison:
    """Only store offsets for changed blocks, not Qt items or line pairs for the full file."""

    def __init__(self, source, result, section):
        self.created = source is None
        self.lines = ((source or "").splitlines(keepends=True), result.splitlines(keepends=True))
        before, after = self.lines
        self.width = max((len(_display(text)) for side in self.lines for text in side), default=0)
        self.blocks = []
        left = right = row = 0

        # Use the hunk boundaries of the validated patch, including pure insertions.
        # A whole-file SequenceMatcher can be quadratic and misalign repeated lines.
        for hunk in re.split(r"(?m)^@@ -", section)[1:]:
            header, _, body = hunk.partition("\n")
            operations = []
            for line in body.splitlines(keepends=True):
                if line.startswith("\\"):
                    operations[-1] = operations[-1].removesuffix("\n")
                else:
                    operations.append(line)
            old = [line[1:] for line in operations if line[0] != "+"]
            start = int(header.split(" ", 1)[0].split(",", 1)[0])
            if old:
                start = max(0, start - 1)
                if start < left or before[start:start+len(old)] != old:
                    # validate_patch has already proved that a relocated match is unique.
                    start = before.index(old[0], left)
                    while before[start:start+len(old)] != old:
                        start = before.index(old[0], start + 1)
            gap = start - left
            row += gap
            left += gap
            right += gap
            for changed, group in groupby(operations, key=lambda op: op[0] != " "):
                items = list(group)
                removed = sum(item[0] != "+" for item in items)
                added = sum(item[0] != "-" for item in items)
                if changed:
                    self.blocks.append(Block(row, left, right, removed, added))
                row += max(removed, added)
                left += removed
                right += added
        if not self.blocks or len(before) - left != len(after) - right:
            raise ValueError("Не удалось выровнять строки. Открой исходный diff.")
        self.rows = row + len(before) - left
        self.starts = [b.row for b in self.blocks]
        self.removed = sum(b.removed for b in self.blocks)
        self.added = sum(b.added for b in self.blocks)

    def locate(self, row):
        """Return source indexes, using None on the empty side of an insert or delete."""
        index = bisect_right(self.starts, row) - 1
        if index < 0:
            return row, row, False
        block = self.blocks[index]
        delta = row - block.row
        extent = max(block.removed, block.added)
        if delta < extent:
            return (block.left + delta if delta < block.removed else None,
                    block.right + delta if delta < block.added else None, True)
        unchanged = delta - extent
        return block.left + block.removed + unchanged, block.right + block.added + unchanged, False


def compare_patch(patch):
    """Read and replay the entire snapshot on a worker. Never import or write proposed code."""
    if len(patch) > 2 << 20 or len(patch.encode("utf-8")) > 2 << 20:
        raise ValueError("Diff превышает ограничение в 2 МБ.")
    sources, results = validate_patch(patch)
    sections = split_multi_file_unified_diff(patch)
    return {path: Comparison(sources[path], results[path], sections[path]) for path in results}


def _display(text):
    return text.removesuffix("\n").expandtabs(4) + ("" if text.endswith("\n") else " ⟵ нет перевода строки")


def changed_spans(before, after, side):
    # Bound character matching even for long, repetitive literal data.
    if max(len(before), len(after)) > 4096:
        return []  # Keep the whole-row highlight for exceptionally long lines.
    if max(len(before), len(after)) > 300:
        left, right = 0, 0
        limit = min(len(before), len(after))
        while left < limit and before[left] == after[left]:
            left += 1
        while right < limit-left and before[-1-right] == after[-1-right]:
            right += 1
        return [(left, len((before, after)[side])-right)]
    return [op[1 + 2*side:3 + 2*side] for op in SequenceMatcher(None, before, after, autojunk=False).get_opcodes()
            if op[0] != "equal"]


class Lines(QAbstractTableModel):
    def __init__(self, side, parent):
        super().__init__(parent)
        self.side = side
        self.file = None

    def load(self, file):
        self.beginResetModel()
        self.file = file
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return self.file.rows if self.file and not parent.isValid() else 0

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else 1

    def headerData(self, section, orientation, role):
        if self.file and orientation == Qt.Vertical and role == Qt.DisplayRole:
            pair = self.file.locate(section)
            number = pair[self.side]
            if number is not None:
                marker = ("−", "+")[self.side] if pair[2] else ""
                return f"{marker}{number+1}"

    def data(self, index, role):
        if index.isValid() and role in (Qt.DisplayRole, Qt.AccessibleTextRole):
            number = self.file.locate(index.row())[self.side]
            if number is not None:
                return _display(self.file.lines[self.side][number])


class Highlights(QStyledItemDelegate):
    def paint(self, painter, option, index):
        model = index.model()
        side, file = model.side, model.file
        left, right, changed = file.locate(index.row())
        rect = option.rect
        palette = option.palette
        light = palette.base().color().lightness() > 128
        painter.save()
        painter.setClipRect(rect)
        painter.setFont(option.font)
        if changed:
            fill = ("#ffe7e8", "#dbf6e8") if light else ("#42242e", "#17372e")
            painter.fillRect(rect, QColor(fill[side]) if (left, right)[side] is not None
                             else palette.alternateBase())
        if option.state & QStyle.State_Selected:
            painter.fillRect(rect.x(), rect.y(), 3, rect.height(), palette.link())
        text = index.data() or ""
        x = rect.x() + 6
        if changed and left is not None and right is not None:
            a = _display(file.lines[0][left])
            b = _display(file.lines[1][right])
            emphasis = ("#ffb8bd", "#99e3be") if light else ("#853748", "#226b50")
            for start, end in changed_spans(a, b, side):
                if start != end:
                    pos = x + option.fontMetrics.horizontalAdvance(text[:start])
                    width = option.fontMetrics.horizontalAdvance(text[start:end])
                    painter.fillRect(pos, rect.y(), width, rect.height(), QColor(emphasis[side]))
        painter.setPen(palette.text().color())
        baseline = rect.center().y() + (option.fontMetrics.ascent() - option.fontMetrics.descent()) // 2
        painter.drawText(x, baseline, text)
        painter.restore()


class ComparisonDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("До / После · Саморазвитие")
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.resize(1100, 680)
        screen = self.screen().availableGeometry()
        self.resize(min(self.width(), screen.width() - 48), min(self.height(), screen.height() - 64))
        self.files = {}
        self.job = None
        self.current = 0
        layout = QVBoxLayout(self)
        controls = QHBoxLayout()
        self.paths = QComboBox()
        self.paths.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.paths.currentTextChanged.connect(self.select)
        controls.addWidget(self.paths, 1)
        self.position = QLabel()
        controls.addWidget(self.position)
        self.previous = QPushButton("↑ Назад")
        self.next = QPushButton("↓ Далее")
        for button, delta, shortcut in ((self.previous, -1, "Shift+F7"), (self.next, 1, "F7")):
            button.setEnabled(False)
            button.setToolTip(f"Перейти к изменению · {shortcut}")
            button.clicked.connect(lambda checked=False, step=delta: self.jump(step))
            QShortcut(QKeySequence(shortcut), self, activated=button.click)
            controls.addWidget(button)
        layout.addLayout(controls)
        self.status = QLabel("Проверяю файлы и подготавливаю сравнение…")
        self.status.setTextFormat(Qt.PlainText)
        self.status.setProperty("role", "muted")
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.status)
        panes = QHBoxLayout()
        self.views = []
        self.labels = []
        for side in range(2):
            column = QVBoxLayout()
            label = QLabel()
            self.labels.append(label)
            column.addWidget(label)
            view = QTableView()
            view.setModel(Lines(side, view))
            view.setItemDelegate(Highlights(view))
            font = QFontDatabase.systemFont(QFontDatabase.FixedFont)
            font.setPointSize(max(10, self.font().pointSize()-1))
            view.setFont(font)
            view.setEditTriggers(QAbstractItemView.NoEditTriggers)
            view.setShowGrid(False)
            view.setWordWrap(False)
            view.horizontalHeader().hide()
            view.verticalHeader().setSectionResizeMode(QHeaderView.Fixed)
            view.verticalHeader().setDefaultSectionSize(view.fontMetrics().height() + 7)
            view.verticalHeader().setDefaultAlignment(Qt.AlignRight | Qt.AlignVCenter)
            view.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
            view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
            view.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
            column.addWidget(view)
            panes.addLayout(column, 1)
            self.views.append(view)
        for left, right in (self.views, self.views[::-1]):
            left.verticalScrollBar().valueChanged.connect(right.verticalScrollBar().setValue)
            left.horizontalScrollBar().valueChanged.connect(right.horizontalScrollBar().setValue)
            left.clicked.connect(self._clicked)
        layout.addLayout(panes, 1)
        close = QPushButton("Закрыть")
        close.clicked.connect(self.close)
        layout.addWidget(close, alignment=Qt.AlignRight)
        self.finished.connect(self._stop)

    def _stop(self):
        if self.job:
            self.job.cancel()

    def loaded(self, files):
        self.files = files
        self.paths.addItems(list(files))

    def failed(self, error):
        self.status.setText("Сравнение недоступно. Проверь исходники и обнови diff.\n" + str(error)[:450])

    def select(self, path):
        if path not in self.files:
            return
        self.file = file = self.files[path]
        self.paths.setToolTip(path)
        self.labels[0].setText(f"До   ·   −{file.removed}" if not file.created else "До   ·   Новый файл")
        self.labels[1].setText(f"После   ·   +{file.added}")
        self.status.setText("Просмотр без записи на диск. F7 — следующее изменение, Shift+F7 — предыдущее.")
        for view in self.views:
            metrics = view.fontMetrics()
            view.model().load(file)
            view.verticalHeader().setFixedWidth(metrics.horizontalAdvance("0" * (len(str(file.rows)) + 1)) + 20)
            view.setColumnWidth(0, max(view.viewport().width(), metrics.horizontalAdvance("M") * file.width + 12))
            view.horizontalScrollBar().setValue(0)
        self.current = 0
        self.jump(0)
        for button in (self.previous, self.next):
            button.setEnabled(len(file.blocks) > 1)

    def _clicked(self, index):
        self.current = max(0, bisect_right(self.file.starts, index.row()) - 1)
        self._position()
        for view in self.views:
            view.selectRow(index.row())

    def _position(self):
        self.position.setText(f"Фрагмент {self.current + 1} из {len(self.file.blocks)}")

    def jump(self, delta):
        if not self.files:
            return
        self.current = (self.current + delta) % len(self.file.blocks)
        self._position()
        row = self.file.starts[self.current]
        horizontal = self.views[0].horizontalScrollBar().value()
        for view in self.views:
            view.selectRow(row)
            view.scrollTo(view.model().index(row, 0), QAbstractItemView.PositionAtCenter)
        # PositionAtCenter also centers a very wide column. Preserve the code's left edge.
        for view in self.views:
            view.horizontalScrollBar().setValue(horizontal)


def open_comparison(parent, tasks, patch):
    dialog = ComparisonDialog(parent)
    dialog.open()
    dialog.job = tasks.submit("Сравнение изменений", lambda: compare_patch(patch), dialog.loaded, dialog.failed)
    return dialog
