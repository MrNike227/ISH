"""ISH conversations. The GUI owns drafts and SQLite writes. Workers own model requests."""
from __future__ import annotations

import json
import queue
import re
import threading
from contextlib import closing
from copy import copy
from dataclasses import dataclass
from html import escape
from pathlib import Path
from types import SimpleNamespace
from typing import Callable

from PySide6.QtCore import QRect, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor, QCursor, QFont, QImage, QKeySequence, QPixmap, QShortcut, QTextCharFormat, QTextCursor,
)
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFrame, QHBoxLayout,
    QInputDialog, QLabel, QListWidget, QMenu, QMessageBox, QPlainTextEdit, QPushButton,
    QRubberBand, QSizePolicy, QSplitter, QStackedWidget, QTextEdit, QVBoxLayout, QWidget,
)

from ai_router import requires_local, sensitive_text
from app_configuration import DATA_DIR, MAX_ATTACHMENT_CHARS, MAX_CONTEXT_MESSAGES
from attachments import DOCUMENTS, IMAGES, Draft, process_files
from chat_interface import ChatInterfaceMixin
from chat_stream import Generation, Stopped
from chat_tools import export_pdf
from context_engine import trim_conversation_context
from conversation_store import pretty_time
from history_search import protected_text
from improvement_delivery import (
    build_improvement_chat_context, resolve_updates_directory, save_chat_improvement_idea,
)
from project_memory import chat_memory_config, chat_project, remember_chat
from qt_conversations import ConversationSidebar, HistoryDialog, HistoryReader
from qt_drafts import DraftBinding
from qt_memory import add_memory_actions
from research_interface import ResearchInterfaceMixin
from web_research import format_research_digest, search_and_fetch
from windows_control import handle_voice_command

FILE_MARKER = "\n\n[Контекст файла: "
PAGE_SIZE = 50


@dataclass
class ReplyRequest:
    """Snapshot pending input before submitting work. Never dereference a widget here."""

    job: Generation
    history: list
    config: dict
    ask: Callable
    plugins: object
    library: object
    private: bool
    images: list
    plain: bool
    web: str = ""

    def run(self):
        job, config = self.job, self.config
        job.check()
        prompt = self.history[-1]["content"]
        sensitive = any(sensitive_text(item["content"]) for item in self.history)
        protected = self.private or sensitive
        if self.plain and not protected and not self.web:
            action = handle_voice_command(prompt)
            if action.handled:
                return action.message, "Windows", []
            reply = self.plugins.try_handle_command(prompt)
            if reply is not None:
                return reply, "Плагин", []
        job.check()
        system = ChatInterfaceMixin._build_system_prompt(
            SimpleNamespace(config=config, plugin_manager=self.plugins), prompt)
        if not protected:
            try:
                updates = resolve_updates_directory(config.get("updates_dir"), config.get("install_root_dir"),
                                                    config.get("install_dir"), DATA_DIR)
                if self.plain:
                    save_chat_improvement_idea(updates, prompt)
                proposal = build_improvement_chat_context(updates, prompt, history=self.history[-8:])
                if proposal:
                    system += "\n\n" + proposal
            except (OSError, ValueError):
                pass  # Optional context should not prevent chatting.
            if config.get("use_research_library", True) and self.library:
                context = self.library.build_context(prompt, max_chars=7000, limit=3)
                if context:
                    self.history[-1]["content"] += "\n\n" + context
        messages = trim_conversation_context(
            [{"role": "system", "content": system}, *self.history],
            max_chars=18_000, max_messages=MAX_CONTEXT_MESSAGES + 1,
        )
        documents = []
        job.check()
        if self.web and not protected:
            if config.get("confirm_online", True):
                job.approve("Запрос поисковой системе", self.web)
            documents = search_and_fetch(self.web, max_results=int(config.get("research_results_limit", 10)),
                                         fetch_pages=int(config.get("research_fetch_pages", 5)))
            job.check()
            messages[-1]["content"] += "\n\n" + ResearchInterfaceMixin._format_research_context(
                self.web, documents)
        try:
            answer = self.ask(
                messages, local_only=protected or bool(self.images) or config.get("mode") == "Только локально",
                images=self.images, job=job,
                sensitive_input=sensitive, memory=[] if protected else config.get("memory", []),
                memory_metadata=[] if protected else config.get("memory_metadata", []),
            )
        except Stopped:
            raise
        except Exception:
            job.check()
            if not documents:
                raise
            return (format_research_digest(self.web, documents, note="Модель недоступна."),
                    "Интернет · выдержки", documents)
        source = getattr(job, "source", "ISH")
        return answer, ("Интернет · " if documents else "") + source, documents


def button(text, callback, *, primary=False):
    item = QPushButton(text)
    if primary:
        item.setProperty("role", "primary")
    item.clicked.connect(lambda: callback())
    return item


def label(text="", *, muted=False):
    item = QLabel(text)
    item.setTextFormat(Qt.TextFormat.PlainText)
    if muted:
        item.setProperty("role", "muted")
    item.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    return item


class HeaderLine(QLabel):
    """Fit user titles and model names without increasing the minimum window width."""

    def __init__(self, *, muted=False):
        super().__init__()
        self.full_text = ""
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        if muted:
            self.setProperty("role", "muted")

    def show_text(self, text):
        self.full_text = text
        self.setToolTip("<qt>" + escape(text) + "</qt>")
        self._fit()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def _fit(self):
        value = " ".join(self.full_text.splitlines())
        self.setText(self.fontMetrics().elidedText(value, Qt.ElideRight, self.contentsRect().width()))


def add_text(cursor, text, *, color=None, bold=False, code=False):
    fmt = QTextCharFormat()
    if color:
        fmt.setForeground(QColor(color))
    if bold:
        fmt.setFontWeight(QFont.Weight.DemiBold)
    if code:
        fmt.setFontFamilies(["Cascadia Mono", "Consolas", "DejaVu Sans Mono", "monospace"])
        fmt.setBackground(QColor(119, 124, 149, 38))
    cursor.insertText(text, fmt)


class Composer(QPlainTextEdit):
    send = Signal()
    files = Signal(list)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not (
                event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
            if not event.isAutoRepeat():
                self.send.emit()
            return
        super().keyPressEvent(event)

    def canInsertFromMimeData(self, data):
        return data.hasImage() or data.hasUrls() or super().canInsertFromMimeData(data)

    def insertFromMimeData(self, data):
        paths = [Path(url.toLocalFile()) for url in data.urls() if url.isLocalFile()]
        if paths:
            self.files.emit(paths)
        elif data.hasImage():
            from PIL import Image
            image = QImage(data.imageData()).convertToFormat(QImage.Format.Format_RGBA8888)
            if not image.isNull():
                self.files.emit([Image.frombytes("RGBA", (image.width(), image.height()),
                                                 bytes(image.constBits()))])
        else:
            super().insertFromMimeData(data)


class ImagePreview(QLabel):
    def __init__(self, thumb):
        super().__init__()
        self.setPixmap(QPixmap.fromImage(QImage(thumb.convert("RGB").tobytes(), *thumb.size,
                                                thumb.width * 3, QImage.Format.Format_RGB888)))
        self.setFixedSize(*thumb.size)
        self.selection = QRubberBand(QRubberBand.Shape.Rectangle, self)
        self.start = self.end = None
        self.setCursor(Qt.CursorShape.CrossCursor)

    def mousePressEvent(self, event):
        self.start = self.end = event.position().toPoint()
        self.selection.setGeometry(QRect(self.start, self.end))
        self.selection.show()

    def mouseMoveEvent(self, event):
        if self.start is not None and event.buttons():
            self.end = event.position().toPoint()
            self.selection.setGeometry(QRect(self.start, self.end).normalized())

    def points(self):
        return tuple((p.x(), p.y()) if p is not None else None for p in (self.start, self.end))


def preview(parent, title, caption, content, ok, callback):
    """Asynchronous confirmation. Render all untrusted text literally, including HTML."""
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    layout = QVBoxLayout(dialog)
    header = label(caption)
    header.setWordWrap(True)
    layout.addWidget(header)
    if isinstance(content, str):
        viewer = QPlainTextEdit()
        viewer.setReadOnly(True)
        viewer.setPlainText(content)
        layout.addWidget(viewer, 1)
        dialog.resize(640, 450)
    else:
        layout.addWidget(content, alignment=Qt.AlignmentFlag.AlignCenter)
        dialog.setMinimumWidth(max(400, content.width() + 28))
    controls = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    controls.button(QDialogButtonBox.StandardButton.Ok).setText(ok)
    controls.button(QDialogButtonBox.StandardButton.Cancel).setText("Отмена")
    controls.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
    controls.accepted.connect(dialog.accept)
    controls.rejected.connect(dialog.reject)
    layout.addWidget(controls)
    dialog.finished.connect(lambda result: callback(result == QDialog.DialogCode.Accepted))
    dialog.open()
    return dialog


class ChatPage(QWidget):
    def __init__(self, window):
        super().__init__()
        self.host, self.store = window, window.store
        requested = getattr(window, "initial_chat_id", None)
        drafts = getattr(window, "draft_store", None)
        if requested and self.store.get_conversation(requested):
            self.current_id = requested
        else:
            latest = drafts.latest_chat(self.store) if drafts and not requires_local(window.config) else None
            self.current_id = latest or self.store.ensure_conversation()
        self.drafts, self.texts = {}, {}
        self.events = queue.Queue()
        self.generation = None
        self._approval = None
        self._find_stop = threading.Event()
        self.history_dialog = None
        self._pages = [None]
        self._closed = False
        self._poll = QTimer(self, interval=32)
        self._poll.timeout.connect(self._receive)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.split = QSplitter()
        self.split.setChildrenCollapsible(False)
        layout.addWidget(self.split)
        self.sidebar = ConversationSidebar(window)
        self.sidebar.opened.connect(self.open_chat)
        self.sidebar.created.connect(self.new_chat)
        self.sidebar.history_requested.connect(self.find_history)
        self.sidebar.menu_requested.connect(self._context_menu)
        self.split.addWidget(self.sidebar)
        main = QWidget()
        column = QVBoxLayout(main)
        column.setContentsMargins(9, 8, 9, 8)
        column.setSpacing(10)
        self.split.addWidget(main)
        self.split.setStretchFactor(1, 1)
        self.split.setSizes([252, 820])
        header = QHBoxLayout()
        toggle = button("☰", self.toggle_sidebar)
        toggle.setToolTip("Скрыть или показать историю (Ctrl+B)")
        toggle.setAccessibleName(toggle.toolTip())
        header.addWidget(toggle)
        descriptions = QVBoxLayout()
        descriptions.setSpacing(2)
        self.title = HeaderLine()
        font = self.title.font()
        font.setBold(True)
        font.setPointSize(14)
        self.title.setFont(font)
        descriptions.addWidget(self.title)
        self.subtitle = HeaderLine(muted=True)
        descriptions.addWidget(self.subtitle)
        header.addLayout(descriptions, 1)
        self.older = button("Раньше", self._older)
        self.newer = button("Позже", self._newer)
        header.addWidget(self.older)
        header.addWidget(self.newer)
        menu = button("•••", self._menu)
        menu.setToolTip("Действия с диалогом")
        menu.setAccessibleName(menu.toolTip())
        header.addWidget(menu)
        column.addLayout(header)
        self.stack = QStackedWidget()
        self.transcript = QTextEdit()
        self.transcript.setReadOnly(True)
        self.transcript.setUndoRedoEnabled(False)
        self.transcript.document().setDocumentMargin(16)
        self.stack.addWidget(self.transcript)
        welcome = QWidget()
        center = QVBoxLayout(welcome)
        center.addStretch()
        self.greeting = label("Чем могу помочь?")
        font = self.greeting.font()
        font.setPointSize(22)
        font.setBold(True)
        self.greeting.setFont(font)
        self.greeting.setAlignment(Qt.AlignmentFlag.AlignCenter)
        center.addWidget(self.greeting)
        self.hint = label(muted=True)
        self.hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.hint.setWordWrap(True)
        center.addWidget(self.hint)
        center.addSpacing(14)
        prompts = QHBoxLayout()
        for caption, prompt in (("Составить план", "Помоги составить план для "),
                                ("Разобрать код", "Проверь этот код и объясни, что можно улучшить.\n"),
                                ("Найти ответ", "Объясни простыми словами, ")):
            prompts.addWidget(button(caption, lambda text=prompt: self.set_prompt(text)))
        prompts.setAlignment(Qt.AlignmentFlag.AlignCenter)
        center.addLayout(prompts)
        center.addStretch()
        self.stack.addWidget(welcome)
        column.addWidget(self.stack, 1)
        card = QFrame()
        card.setProperty("role", "panel")
        compose = QVBoxLayout(card)
        compose.setContentsMargins(10, 10, 10, 10)
        self.files_row = QWidget()
        files = QHBoxLayout(self.files_row)
        files.setContentsMargins(0, 0, 0, 0)
        self.names = HeaderLine(muted=True)
        files.addWidget(self.names, 1)
        files.addWidget(button("Просмотр", self.review_files))
        files.addWidget(button("Убрать", self.remove_files))
        compose.addWidget(self.files_row)
        self.input = Composer()
        self.input.setPlaceholderText("Сообщение для ISH…    Shift+Enter — новая строка")
        self.input.setFixedHeight(78)
        self.input.send.connect(self.send)
        self.input.files.connect(self.start_files)
        self.message_draft = DraftBinding(
            window, self.input, private=self._private,
            excluded=lambda: bool(self.store.options(self.current_id)["excluded"]),
        )
        self.message_draft.restore("chat:" + self.current_id)
        compose.addWidget(self.input)
        tools = QHBoxLayout()
        tools.setSpacing(4)
        attach = QPushButton("＋ Файл")
        attachments = QMenu(attach)
        attachments.addAction("Документы и изображения (OCR)", lambda: self.choose_files(False))
        attachments.addAction("Изображения для Vision", lambda: self.choose_files(True))
        attach.setMenu(attachments)
        tools.addWidget(attach)
        tools.addWidget(button("Голос", lambda: window.windows.start_voice_input()))
        self.mode = QComboBox()
        self.mode.addItems(["Авто", "Только локально", "Только онлайн"])
        self.mode.activated.connect(lambda: self._change_mode())
        tools.addWidget(self.mode)
        tools.addStretch()
        self.send_button = button("Отправить", self._send_or_stop, primary=True)
        tools.addWidget(self.send_button)
        compose.addLayout(tools)
        column.addWidget(card)
        for key, command in (("Ctrl+N", self.new_chat), ("Ctrl+Shift+N", lambda: self.new_chat(True)),
                             ("Ctrl+F", self.find), ("Ctrl+Shift+F", self.find_history),
                             ("Ctrl+B", self.toggle_sidebar)):
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(command)
        self.refresh()

    def _change_mode(self):
        self.host.save_config({"mode": self.mode.currentText()})
        self._heading()

    def toggle_sidebar(self):
        if not self.sidebar.isHidden():
            self.visible_widths = self.split.sizes()
        self.sidebar.setVisible(self.sidebar.isHidden())

    def set_prompt(self, text):
        self.input.setPlainText(text)
        self.input.moveCursor(QTextCursor.MoveOperation.End)
        self.input.setFocus()

    def new_chat(self, temporary=False):
        self.sidebar.search.clear()
        self.sidebar.folders.setCurrentIndex(0)
        self.open_chat(self.store.create_temporary() if temporary else self.store.create_conversation())
        self.sidebar.reload()

    def open_chat(self, cid):
        if not self.store.get_conversation(cid):
            self.sidebar.reload()
            return
        if self.current_id != cid:
            if getattr(self.host, "voice_busy", False):
                self.host.windows.cancel_recording()
            previous = self.input.toPlainText()
            if self.store.get_conversation(self.current_id):
                self.message_draft.flush()
                if previous:
                    self.texts[self.current_id] = previous
            else:
                self.message_draft.clear()
            self.current_id = cid
            self._find_stop.set()
            self._pages = [None]
            self.message_draft.restore("chat:" + cid, self.texts.pop(cid, None))
            self.input.setFocus()
        self.sidebar.select(cid)
        self._render()

    def refresh(self):
        if not self.store.get_conversation(self.current_id):
            self.open_chat(self.store.ensure_conversation())
        self.message_draft.protect_private()
        if getattr(self.host, "voice_busy", False) and self._private():
            self.host.windows.cancel_recording()
        self.sidebar.current_id = self.current_id
        self.sidebar.reload()
        self._render()

    def _private(self):
        return bool(self.store.options(self.current_id)["excluded"]) or requires_local(self.host.config)

    def _heading(self):
        cid = self.current_id
        temp = self.store.is_temporary(cid)
        opts = self.store.options(cid)
        private = self._private() or bool(self.drafts.get(cid) and self.drafts[cid].images())
        self.mode.setCurrentText("Только локально" if private else self.host.config.get("mode", "Авто"))
        self.mode.setEnabled(not private and not self.generation)
        title = self.store.get_conversation(cid)["title"]
        self.title.show_text(title)
        prefix = ("Временный чат · " if temp else "Без синхронизации · " if opts["excluded"] else "")
        model_key = "online_model" if self.mode.currentText() == "Только онлайн" else "ollama_model"
        model = self.host.config.get(model_key, "")
        if self.drafts.get(cid) and self.drafts[cid].images():
            model = self.host.config.get("vision_model", "")
        _, project = chat_project(self.store, cid)
        self.subtitle.show_text(prefix + " · ".join(filter(None, [
            "Проект «" + project + "»" if project else "", self.mode.currentText(), model, opts["folder"],
        ])))
        self.hint.setText("Этот диалог хранится в памяти до выхода из ISH. Ответит локальная модель."
                          if temp else "Задайте вопрос или прикрепите файл для анализа.")
        self.send_button.setText("Остановить" if self.generation else "Отправить")
        self._show_files()

    def _render(self, focus_hit=None):
        self._heading()
        cid = self.current_id
        page = self.store.get_message_page(cid, before_id=self._pages[-1], limit=PAGE_SIZE + 1)
        self.older.setVisible(len(page) > PAGE_SIZE)
        self.newer.setVisible(len(self._pages) > 1)
        rows = page[-PAGE_SIZE:]
        self._first = rows[0]["id"] if rows else None
        self.stack.setCurrentIndex(0 if rows else 1)
        self.transcript.clear()
        cursor = QTextCursor(self.transcript.document())
        cursor.beginEditBlock()
        light = self.transcript.palette().base().color().lightness() > 128
        user_color, reply_color, muted = (("#6945ad", "#077662", "#545f74") if light else
                                          ("#c6b4ff", "#84dfc9", "#9daac0"))
        focus = None
        for row in rows:
            if focus_hit is not None and row["id"] == focus_hit.message:
                focus = cursor.position()
            user = row["role"] == "user"
            who = "Вы" if user else self.host.config.get("assistant_name") or "ISH"
            add_text(cursor, who, color=user_color if user else reply_color, bold=True)
            details = "  ·  ".join(filter(None, [row["source"], pretty_time(row["created_at"])]))
            add_text(cursor, "    " + details + "\n", color=muted)
            text = row["content"]
            if user and FILE_MARKER in text:
                text, meta = text.split(FILE_MARKER, 1)
                text += "\nВложение · " + meta.partition("]\n")[0][:240]
            for i, segment in enumerate(text.split("```")):
                add_text(cursor, segment, code=bool(i % 2))
            add_text(cursor, "\n\n")
        if self.generation and self.generation.cid == cid and len(self._pages) == 1:
            add_text(cursor, "ISH  ·  Готовлю ответ…\n", color=reply_color, bold=True)
            add_text(cursor, self.generation.partial)
        cursor.endEditBlock()
        if focus is not None:
            # Scroll to the matching passage, even inside a long answer.
            fragment = focus_hit.excerpt.strip("…")[:75]
            match = self.transcript.document().find(fragment, focus)
            if match.isNull():
                cursor.setPosition(focus)
                cursor.movePosition(QTextCursor.EndOfBlock, QTextCursor.KeepAnchor)
            else:
                cursor = match
        self.transcript.setTextCursor(cursor)
        self.transcript.ensureCursorVisible()

    def _older(self):
        if self._first:
            self._pages.append(self._first)
            self._render()

    def _newer(self):
        if len(self._pages) > 1:
            self._pages.pop()
            self._render()

    def _menu(self):
        action = QMenu(self)
        opts = self.store.options(self.current_id)
        action.addAction("Найти сообщение…", self.find)
        action.addAction("Поиск по смыслу…", self.find_history)
        action.addAction("Копировать ответ", self._copy)
        action.addAction("Озвучить ответ", self._speak)
        action.addSeparator()
        add_memory_actions(action, self)
        action.addAction("Изменить вопрос в новой ветке", lambda: self.revise(True))
        action.addAction("Повторить ответ", lambda: self.revise(False))
        action.addSeparator()
        action.addAction("Открепить" if opts["pinned"] else "Закрепить",
                         lambda: self._options(pinned=not opts["pinned"]))
        action.addAction("Переименовать…", self._rename)
        if not self.store.is_temporary(self.current_id):
            action.addAction("Переместить в папку…", self._folder)
            action.addAction("Включить синхронизацию" if opts["excluded"] else "Исключить из синхронизации",
                             lambda: self._exclude(not opts["excluded"]))
        action.addAction("Экспортировать…", self.export)
        action.addSeparator()
        action.addAction("Очистить историю…", lambda: self._delete(False))
        action.addAction("Удалить диалог…", lambda: self._delete(True))
        action.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        action.popup(QCursor.pos())

    def _context_menu(self, cid):
        self.open_chat(cid)
        self._menu()

    def _changed(self, cid):
        if not self.store.options(cid)["excluded"]:
            self.host.backups.mark_dirty()

    def _options(self, **changes):
        self.store.set_options(self.current_id, **changes)
        self._changed(self.current_id)
        self.refresh()

    def _exclude(self, exclude):
        if self.generation and self.generation.cid == self.current_id:
            self.host.notify("Сначала остановите ответ.")
            return
        warning = ("Новые сообщения не попадут в синхронизацию истории. Уже отправленные копии "
                   "сохранятся. Полные резервные копии базы по-прежнему включают этот чат."
                   if exclude else "Вся история диалога будет доступна для синхронизации.")
        if QMessageBox.question(self, "Синхронизация", warning) == QMessageBox.StandardButton.Yes:
            self._options(excluded=exclude)

    def _rename(self):
        value, ok = QInputDialog.getText(self, "Переименовать", "Название", text=self.title.full_text)
        if ok and value.strip():
            self.store.rename_conversation(self.current_id, value)
            self._changed(self.current_id)
            self.refresh()

    def _folder(self):
        current = self.store.options(self.current_id)["folder"]
        names = ["", *self.store.folders()]
        value, ok = QInputDialog.getItem(self, "Папка", "Выберите или введите название",
                                         names, names.index(current), True)
        if ok:
            self._options(folder=value)

    def _delete(self, entire):
        if self.generation and self.generation.cid == self.current_id:
            self.host.notify("Сначала остановите ответ.")
            return
        question = "Удалить диалог?" if entire else "Удалить все сообщения?"
        if QMessageBox.question(self, question, "Это действие нельзя отменить.",
                                defaultButton=QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        self.remove_files()
        self.message_draft.clear()
        self.input.clear()
        self._pages = [None]
        self._changed(self.current_id)
        if entire:
            self.store.delete_conversation(self.current_id)
        else:
            self.store.clear_messages(self.current_id)
        self.refresh()

    def _copy(self):
        answer = self.store.last_answer(self.current_id)
        if answer:
            QApplication.clipboard().setText(answer)
            self.host.notify("Ответ скопирован")

    def _speak(self):
        answer = self.store.last_answer(self.current_id)
        if answer:
            self.host.windows.speak(answer)

    def export(self):
        path, kind = QFileDialog.getSaveFileName(self, "Экспорт диалога", "ISH", "Markdown (*.md);;PDF (*.pdf)")
        if not path:
            return
        pdf = kind.startswith("PDF")
        target = Path(path)
        if not target.suffix:
            target = target.with_suffix(".pdf" if pdf else ".md")
            if target.exists() and QMessageBox.question(
                self, "Файл существует", "Заменить существующий файл?",
                defaultButton=QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return
        cid, db = self.current_id, self.store.path
        snapshot = self.store.export_markdown(cid) if self.store.is_temporary(cid) or str(db) == ":memory:" else None

        def write():
            if snapshot is None:
                with closing(HistoryReader(db, threading.Event())) as reader:
                    markdown = reader.export_markdown(cid)
            else:
                markdown = snapshot
            if pdf:
                export_pdf(target, markdown)
            else:
                target.write_text(markdown, encoding="utf-8")

        self.host.tasks.submit("Экспорт диалога", write, lambda _: self.host.notify("Диалог сохранён"))

    def find_history(self):
        if self.history_dialog is not None:
            self.history_dialog.raise_()
            return
        if self.store.options(self.current_id)["excluded"] or str(self.store.path) == ":memory:":
            self.host.notify("Для поиска по истории откройте обычный сохранённый диалог.")
            return
        project, _ = chat_project(self.store, self.current_id)
        dialog = self.history_dialog = HistoryDialog(self, self.host, project, self.sidebar.search.text())
        dialog.selected.connect(self._jump_to_hit)
        dialog.finished.connect(lambda: setattr(self, "history_dialog", None))
        dialog.open()

    def _jump_to_hit(self, hit):
        if self._closed:
            return
        self.sidebar.search.clear()
        self.sidebar.folders.setCurrentIndex(0)
        self.open_chat(hit.conversation)
        self._pages = [None, hit.message + 1]
        self._render(hit)
        self.transcript.setFocus()

    def find(self):
        query, ok = QInputDialog.getText(self, "Поиск в диалоге", "Слово или фраза")
        if not ok or not query.strip():
            return
        self._find_stop.set()
        stop = self._find_stop = threading.Event()
        cid, db = self.current_id, self.store.path

        def search():
            with closing(HistoryReader(db, stop)) as reader:
                return reader.search_messages(query, conversation_id=cid, limit=200)

        def display(rows):
            if stop.is_set():
                return
            if not rows:
                self.host.notify("Совпадений нет")
                return
            viewer = QDialog(self)
            viewer.setWindowTitle("Поиск по сообщениям")
            viewer.resize(640, 380)
            layout = QVBoxLayout(viewer)
            matches = QListWidget()
            for row in rows:
                text = row["content"]
                start = max(0, text.casefold().find(query.strip().casefold()) - 25)
                matches.addItem(pretty_time(row["created_at"]) + "  ·  " +
                                " ".join(text[start:start + 125].split()))
            matches.setCurrentRow(0)
            matches.itemActivated.connect(viewer.accept)
            layout.addWidget(matches)
            layout.addWidget(button("Показать сообщение", viewer.accept, primary=True))
            if viewer.exec() and not stop.is_set():
                self._pages = [None, rows[matches.currentRow()]["id"] + 1]
                self._render()
            viewer.deleteLater()

        if self.store.is_temporary(cid) or str(db) == ":memory:":
            display(self.store.search_messages(query, conversation_id=cid, limit=200))
        else:
            self.host.tasks.submit("Поиск сообщения", search, display,
                                   lambda exc: None if stop.is_set() else self.host.notify(str(exc)))

    def revise(self, edit):
        if self.host.busy or self.drafts.get(self.current_id, Draft()).busy:
            self.host.notify("Дождитесь завершения операции.")
            return
        rows = self.store.get_message_page(self.current_id, before_id=self._pages[-1], limit=PAGE_SIZE)
        user = next((row for row in reversed(rows) if row["role"] == "user"), None)
        if not user:
            self.host.notify("На странице нет вопроса")
            return
        if user["source"] == "Vision":
            self.host.notify("Прикрепите изображение заново. Исходные пиксели не сохраняются.")
            return
        if edit:
            prompt, sep, attachment = user["content"].partition(FILE_MARKER)
            branch = self.store.branch_before(self.current_id, user["id"])
            self.open_chat(branch)
            self.set_prompt(prompt)
            if sep:
                name, _, text = attachment.partition("]\n")
                self.attach_material(name, text)
            self.sidebar.reload()
        else:
            self._begin(through=user["id"])

    def attach_material(self, title, content):
        draft = self.drafts.setdefault(self.current_id, Draft())
        if draft.busy or len(draft.files) >= 10 or not content:
            self.host.notify("Проверьте содержимое и дождитесь обработки. Лимит — 10 файлов.")
            return False
        if len(content) > MAX_ATTACHMENT_CHARS:
            content = content[:MAX_ATTACHMENT_CHARS] + "\n[Текст сокращён до лимита вложения.]"
            self.host.notify(f"Вложение сокращено до {MAX_ATTACHMENT_CHARS} символов")
        draft.files.append((str(title), content, None))
        self._heading()
        self.input.setFocus()
        return True

    def choose_files(self, vision):
        if vision and not self.host.config.get("vision_model", "").strip():
            self.host.notify("Сначала укажите модель Vision в настройках Ollama.")
            return
        mask = "Изображения (" + IMAGES + ")" if vision else f"Файлы ({DOCUMENTS} {IMAGES})"
        paths, _ = QFileDialog.getOpenFileNames(self, "Прикрепить файлы", "", mask)
        self.start_files([Path(path) for path in paths], vision)

    def start_files(self, sources, vision=False):
        if not sources:
            return
        cid, events = self.current_id, self.events
        draft = self.drafts.setdefault(cid, Draft())
        if draft.busy or len(sources) + len(draft.files) > 10:
            self.host.notify("Дождитесь обработки. Лимит — 10 файлов.")
            return
        draft.busy, draft.progress = True, "Подготовка…"
        self._show_files()
        self._poll.start()

        def failed(error):
            draft.busy = False
            if not draft.stop.is_set():
                self.host.notify(str(error))
                self._show_files()

        self.host.tasks.submit("Обработка вложений", lambda: process_files(events, cid, draft, sources, vision),
                               None, failed)

    def _show_files(self):
        draft = self.drafts.get(self.current_id)
        visible = bool(draft and (draft.busy or draft.files))
        self.files_row.setVisible(visible)
        if visible:
            names = draft.progress if draft.busy else draft.content()[0]
            self.names.show_text(names)

    def remove_files(self):
        draft = self.drafts.pop(self.current_id, None)
        if draft:
            draft.stop.set()
        self._heading()

    def review_files(self):
        draft = self.drafts.get(self.current_id)
        if not draft or draft.busy or not draft.files:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Вложения")
        dialog.resize(640, 450)
        layout = QVBoxLayout(dialog)
        names = QComboBox()
        pages = QStackedWidget()
        for name, text, encoded in draft.files:
            names.addItem(name)
            editor = QPlainTextEdit()
            editor.setPlainText(text)
            editor.setReadOnly(bool(encoded))
            pages.addWidget(editor)
        names.currentIndexChanged.connect(pages.setCurrentIndex)
        layout.addWidget(names)
        layout.addWidget(pages)
        actions = QHBoxLayout()
        actions.addStretch()
        actions.addWidget(button("Отмена", dialog.reject))
        actions.addWidget(button("Применить", dialog.accept, primary=True))
        layout.addLayout(actions)
        if dialog.exec():
            for i, (name, _, encoded) in enumerate(draft.files):
                text = pages.widget(i).toPlainText()
                draft.files[i] = name, text[:MAX_ATTACHMENT_CHARS], encoded
        dialog.deleteLater()

    def _attachment_event(self, cid, draft, kind, value):
        if self.drafts.get(cid) is not draft or draft.stop.is_set():
            return
        if kind == "progress":
            draft.progress = value
        elif kind == "preview":
            name, thumb, vision, reply = value
            if cid != self.current_id:
                reply.put(None)
                return
            image = ImagePreview(thumb)
            preview(self, "Vision" if vision else "Распознавание текста",
                    name + "\nВыделите область мышью или используйте всё изображение.",
                    image, "Использовать", lambda ok: reply.put(image.points() if ok else None))
        elif kind == "error":
            self.host.notify(value)
        elif kind == "file":
            draft.files.append(value)
        elif kind == "done":
            draft.busy = False
        if cid == self.current_id:
            self._heading()

    def _send_or_stop(self):
        if self.generation:
            self.stop()
        else:
            self.send()

    def send(self):
        if self.host.busy or self._closed:
            return
        cid = self.current_id
        prompt = self.input.toPlainText().strip()
        draft = self.drafts.get(cid, Draft())
        if draft.busy:
            self.host.notify("Идёт обработка вложений")
            return
        if not (prompt or draft.files):
            return
        images = draft.images()
        if re.match(r"^/агент(?:\s|$)", prompt, re.I):
            task = prompt[len("/агент"):].strip()
            if draft.files or self.store.options(cid)["excluded"] or protected_text(task):
                self.host.notify("Для агента нужен обычный чат без вложений и личных данных.")
            elif not task:
                self.host.notify("После /агент опишите задание для саморазвития.")
            elif self.host.show_page("workshop").start_agent(task) is not False:
                self.input.clear()
            return
        if re.match(r"^/(?:иш|ish)(?:\s|$)", prompt, re.I):
            if draft.files or self._private() or sensitive_text(prompt):
                self.host.notify("Для локального навыка нужен обычный чат без вложений и секретных данных.")
                return
            self.host.workshop.command(prompt)
            self.input.clear()
            return
        content = prompt
        if draft.files:
            if len(prompt) > 16000:
                self.host.notify("Сократите вопрос до 16 000 символов. Вложения сохранены в черновике.")
                return
            names, text = draft.content()
            content = (prompt or ("Опиши изображение и объясни важные детали." if images
                                  else "Проанализируй прикреплённый файл.")) + FILE_MARKER + names + "]\n" + text
        self.store.add_message(cid, "user", content, "Vision" if images else "")
        self._changed(cid)
        self.input.clear()
        self.remove_files()
        self._begin(images=images, plain=not draft.files)

    def _begin(self, *, through=None, images=None, plain=False):
        cid = self.current_id
        rows = self.store.get_message_page(cid, before_id=through + 1 if through else None,
                                           limit=MAX_CONTEXT_MESSAGES)
        history = [dict(role=row["role"], content=row["content"])
                   for row in rows if row["role"] in ("user", "assistant")]
        prompt = history[-1]["content"]
        config = self.host.config
        private = self._private()
        web = ""
        protected = private or any(sensitive_text(item["content"]) for item in history)
        if plain and not protected:
            self.host.workshop.observe(prompt)
            if config.get("auto_memory", True):
                remember_chat(self.host, cid, prompt)
            if config.get("web_search_enabled", True) and config.get("mode") != "Только локально":
                web = ResearchInterfaceMixin._extract_web_query(SimpleNamespace(config=config), prompt)
        job = self.generation = Generation(self.events, cid)
        self.host.busy = True
        self.host.resource_governor.set_foreground_busy(True)
        self._pages = [None]
        self.refresh()
        self.host.notify("Ищу в интернете…" if web else "Готовлю ответ…")
        self._poll.start()
        snapshot = chat_memory_config(self.host, cid, protected)
        request = ReplyRequest(job, history, snapshot, self.host.ask, self.host.plugin_manager,
                               copy(self.host.research_library), private, images or [], plain, web)
        submit = getattr(self.host.tasks, "submit_chat", self.host.tasks.submit)
        submit("Ответ на сообщение", request.run,
               lambda result: self._finish(job, result),
               lambda error: self._finish(job, error=error))

    def _receive(self):
        tokens = []
        for _ in range(256):
            try:
                kind, payload = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "attachment":
                self._attachment_event(*payload)
                continue
            job, event, data = payload
            if job.cancel.is_set():
                continue
            if event == "latency":
                # A queued completion signal may arrive before this timer drains the events.
                provider, elapsed = data
                self.host.latencies[provider] = elapsed
                continue
            if job is not self.generation:
                continue
            if event == "approve":
                title, messages, reply = data
                text = messages if isinstance(messages, str) else json.dumps(
                    messages, ensure_ascii=False, indent=2)
                self._approval = preview(self, "Подтверждение отправки",
                                         "Разрешить отправку?\n" + title, text, "Отправить", reply.put)
                self._approval.finished.connect(self._approved)
            elif event == "token":
                tokens.append(data)
            elif event == "route" and self.current_id == job.cid:
                self.subtitle.show_text(data)
        active = self.generation
        if tokens and active:
            chunk = "".join(tokens)
            active.partial += chunk
            if self.current_id == active.cid and len(self._pages) == 1:
                scroll = self.transcript.verticalScrollBar()
                follow = scroll.maximum() - scroll.value() < 24
                cursor = QTextCursor(self.transcript.document())
                cursor.movePosition(QTextCursor.MoveOperation.End)
                add_text(cursor, chunk)
                if follow:
                    scroll.setValue(scroll.maximum())
        if not active and not any(d.busy for d in self.drafts.values()) and self.events.empty():
            self._poll.stop()

    def _approved(self):
        self._approval = None

    def _finish(self, job, result=None, error=None):
        if self.generation is not job:
            return
        self.generation = None
        self.host.busy = False
        self.host.resource_governor.set_foreground_busy(False)
        if self._approval:
            self._approval.reject()
        if self._closed:
            return
        if error is not None or job.cancel.is_set():
            cancelled = isinstance(error, Stopped) or job.cancel.is_set()
            if not cancelled and hasattr(self.host, "record_error"):
                self.host.record_error("Диалоги", error)
            self.host.notify("Ответ остановлен" if cancelled else "Не удалось ответить. " + str(error))
        elif self.store.get_conversation(job.cid):
            answer, source, documents = result
            self.store.add_message(job.cid, "assistant", answer, source)
            self._changed(job.cid)
            self.host.notify(source)
            if documents:
                self.host.research.store_documents(documents)
            if (self.host.config.get("voice_tts") and self.current_id == job.cid
                    and not self._private() and not sensitive_text(answer)):
                self.host.windows.speak(answer)
        self.sidebar.reload()
        if self.current_id == job.cid:
            self._render()
        else:
            self._heading()

    def stop(self):
        job = self.generation
        if job:
            job.stop()
            self._finish(job, error=Stopped())

    def shutdown(self):
        if self._closed:
            return
        self._closed = True
        self.message_draft.flush()
        self.sidebar.cancel()
        if self.history_dialog is not None:
            self.history_dialog.reject()
        self._find_stop.set()
        self._poll.stop()
        self.stop()
        for draft in self.drafts.values():
            draft.stop.set()
