"""In-memory scan state. An inventory is never written to chat, diagnostics or backups."""
from __future__ import annotations

import ctypes
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path


def system_drive():
    """Use the Windows installation volume, even with a relocated user profile."""
    if os.name == "nt":
        buffer = ctypes.create_unicode_buffer(32768)
        length = ctypes.windll.kernel32.GetWindowsDirectoryW(buffer, len(buffer))
        if 0 < length < len(buffer) and re.match(r"^[A-Za-z]:[\\/]", buffer.value):
            return buffer.value[:2].upper()
    return "C:"


@dataclass(frozen=True)
class Candidate:
    kind: str
    name: str
    path: Path | None
    size: int | None
    detail: str
    stamp: object = None
    action: str = ""


@dataclass(frozen=True)
class Inventory:
    drive: str
    items: tuple[Candidate, ...]
    total: int | None
    free: int | None
    visited: int
    skipped: int
    notes: tuple[str, ...]


class Scan:
    """Bound each category independently so a large library cannot hide the others."""

    def __init__(self, drive=None, stop=None, progress=None, *, limit=100_000, max_items=2000):
        self.drive = drive or system_drive()
        self.stop = stop if stop is not None else threading.Event()
        self.progress = progress
        self.limit, self.max_items = limit, max_items
        self.visited = self.skipped = 0
        self.items = []
        self.notes = []
        self._seen = set()
        self._last = 0
        self.begin("Поиск")

    def begin(self, label):
        self.label = label
        self._start = self.visited
        self._initial = len(self.items)
        self._emit(force=True)

    def _emit(self, *, force=False):
        if self.progress:
            now = time.monotonic()
            if force or now - self._last > .2:
                self.progress(self.label, self.visited, len(self.items))
                self._last = now

    def cancelled(self):
        return self.stop.is_set()

    def visit(self, path):
        if self.cancelled():
            return False
        if self.visited - self._start >= self.limit:
            self.warn(f"{self.label} · показана часть данных, достигнут предел обхода.")
            return False
        self.visited += 1
        self._emit()
        return True

    def add(self, candidate):
        if self.cancelled():
            return False
        if len(self.items) - self._initial >= self.max_items:
            self.warn(f"{self.label} · показаны первые {self.max_items} результатов.")
            return False
        if candidate.kind in ("file", "temp"):
            key = os.path.normcase(str(candidate.path))
            if key in self._seen:
                return True
            self._seen.add(key)
        self.items.append(candidate)
        return True

    def warn(self, message):
        if len(self.notes) < 30 and message not in self.notes:
            self.notes.append(message)

    def skip(self, count=1):
        self.skipped += count
