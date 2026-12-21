"""Debounced, account-bound drafts. Nothing goes into history, settings or backups."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from PySide6.QtCore import QIODevice, QSaveFile, QTimer
from PySide6.QtGui import QTextCursor

from ai_router import sensitive_text
from secure_storage import dpapi_transform


# Use opaque filenames even when a conversation id comes from an imported history.
_MAX_BYTES = 512 * 1024
_SECRET = re.compile(
    r"(?i)(?:\b(?:github_pat_|gh[pousr]_|sb_secret_)\S+|(?:token|токен)\s*[:=]\s*\S+|"
    r"\b(?:mfa\.[\w-]{30,}|[\w-]{20,}\.[\w-]{6,}\.[\w-]{20,})\b)"
)


def _allowed(text):
    return bool(text.strip() and not sensitive_text(text) and not _SECRET.search(text)
                and "[Контекст файла:" not in text)


class DraftStore:
    """One encrypted file per editor. Fail closed if DPAPI is unavailable."""

    def __init__(self, data_dir):
        self.directory = Path(data_dir) / "Drafts"

    def _path(self, key):
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.directory / (digest + ".dat")

    def remove(self, key):
        self._path(key).unlink(missing_ok=True)

    def _decode(self, path):
        with path.open("rb") as source:
            data = source.read(_MAX_BYTES + 1)
        if len(data) > _MAX_BYTES:
            raise ValueError("Черновик повреждён.")
        item = json.loads(dpapi_transform(data, False))
        if (not isinstance(item, list) or len(item) != 2 or not isinstance(item[0], str)
                or self._path(item[0]) != path or not isinstance(item[1], str)):
            raise ValueError("Некорректный черновик.")
        return item[0], item[1] if _allowed(item[1]) else ""

    def read(self, key):
        try:
            return self._decode(self._path(key))[1]
        except FileNotFoundError:
            return ""

    def latest_chat(self, store):
        # Only unsent drafts are examined. No plaintext index of conversations.
        try:
            files = sorted(self.directory.glob("*.dat"), key=lambda p: p.stat().st_mtime_ns, reverse=True)
        except OSError:
            return None
        # Bound failed decryption attempts when opening a profile from another account.
        for path in files[:16]:
            if path == self._path("workshop") or path.is_symlink() or not path.is_file():
                continue
            try:
                key, text = self._decode(path)
            except (OSError, ValueError, RecursionError):
                continue
            if key.startswith("chat:") and text:
                cid = key[5:]
                if (store.get_conversation(cid) and not store.is_temporary(cid)
                        and not store.options(cid)["excluded"]):
                    return cid
        return None

    def write(self, key, text):
        if not _allowed(text):
            self.remove(key)
            return
        raw = json.dumps([key, text], ensure_ascii=False).encode("utf-8")
        if len(raw) > _MAX_BYTES:
            raise ValueError("Слишком большой черновик.")
        protected = dpapi_transform(raw, True, description="ISH draft")
        if not protected or len(protected) > _MAX_BYTES:
            raise ValueError("Не удалось защитить черновик.")
        self.directory.mkdir(parents=True, exist_ok=True)
        target = QSaveFile(str(self._path(key)))
        if not target.open(QIODevice.WriteOnly):
            raise OSError(target.errorString())
        if target.write(protected) != len(protected) or not target.commit():
            raise OSError(target.errorString())


class DraftBinding:
    """Bind the text editor only. Never serialize a widget, file list or image."""

    def __init__(self, window, editor, *, private=lambda: False, excluded=lambda: False):
        self.window, self.editor, self.private = window, editor, private
        self.store = getattr(window, "draft_store", None)
        self.timer = QTimer(editor, singleShot=True, interval=600)
        self.timer.timeout.connect(self.flush)
        self.key = None
        self.memory_only = set()
        self.withheld = set()
        self.excluded = excluded
        self.private_mode = False
        self.dirty = False
        self.warned = False
        if self.store is not None:
            editor.textChanged.connect(self._changed)

    def _error(self, message):
        if not self.warned:
            self.warned = True
            self.window.notify(message)
            if hasattr(self.window, "record_error"):
                self.window.record_error("Черновики", message)

    def restore(self, key, cached=None):
        self.timer.stop()
        self.key = None  # setPlainText must not enqueue a new write during restoration.
        text = cached or ""
        if cached is None and self.store is not None:
            if self.private():
                self.withheld.add(key)
            else:
                self.withheld.discard(key)
        if cached is None and self.store is not None and key not in self.withheld:
            try:
                text = self.store.read(key)
            except (OSError, ValueError, RecursionError):
                self._error("Не удалось прочитать защищённый черновик для этой учётной записи.")
        # Reset the undo history even when two editors contain identical text.
        self.editor.setPlainText(text)
        self.editor.moveCursor(QTextCursor.MoveOperation.End)
        self.key = key
        self.dirty = False
        self.protect_private()

    def protect_private(self):
        # A draft edited in private mode stays in RAM even after a mode switch.
        self.private_mode = self.store is not None and self.private()
        if self.private_mode and self.key:
            if not self.editor.document().isEmpty():
                self.memory_only.add(self.key)
            self.timer.stop()
            self.dirty = False
            # Explicit exclusion purges a draft. A temporary offline session
            # must leave an unopened draft from a previous session intact.
            if self.excluded():
                self.clear()

    def _changed(self):
        if not self.key:
            return
        if self.editor.document().isEmpty():
            self.memory_only.discard(self.key)
            if self.key not in self.withheld:
                self.clear()
        elif self.private_mode:
            self.memory_only.add(self.key)
        elif self.key not in self.memory_only:
            self.withheld.discard(self.key)
            self.dirty = True
            self.timer.start()

    def clear(self):
        self.withheld.discard(self.key)
        self.timer.stop()
        self.dirty = False
        if self.store is not None and self.key:
            try:
                self.store.remove(self.key)
            except OSError:
                self._error("Не удалось удалить локальный черновик. Проверь доступ к папке данных ИШ.")

    def flush(self):
        self.timer.stop()
        if self.store is None or not self.key or not self.dirty:
            return
        self.protect_private()
        if self.key in self.memory_only or not self.dirty:
            return
        try:
            self.store.write(self.key, self.editor.toPlainText())
            self.dirty = False
        except (OSError, ValueError):
            self._error("Черновик не сохранён. Проверь защиту Windows DPAPI и доступ к папке данных ИШ.")


def bind_workshop(window, prompt):
    binding = DraftBinding(window, prompt)
    binding.restore("workshop")
    return binding
