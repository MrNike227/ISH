"""Local history of explicitly applied workshop edits and reversible restores."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from improvement_delivery import _safe_relative_path, _write_text_atomic

_write_lock = threading.Lock()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _plain(path: Path, boundary: Path) -> Path:
    current = path
    while True:
        if current.is_symlink() or (current.exists() and getattr(current.lstat(), "st_file_attributes", 0) & 0x400):
            raise ValueError("Ссылки и точки подключения в пути истории или исходника запрещены.")
        if current == boundary:
            return path
        if current == current.parent:
            raise ValueError("Недопустимый путь.")
        current = current.parent


def _storage(root: Path) -> Path:
    appdata = os.environ.get("APPDATA")
    data = Path(appdata) / "ISH" if appdata else Path.home() / ".ish"
    project = _sha(os.fsencode(os.path.normcase(str(root.resolve()))))[:24]
    return _plain(data / "self_improve_backups" / project, data)


def _replace(target: Path, content: bytes, expected: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(content)
            stream.close()
            shutil.copymode(target, temp)
            if target.read_bytes() != expected:
                raise ValueError("Файл изменился после проверки. Перезапись отменена.")
            os.replace(temp, target)
        finally:
            temp.unlink(missing_ok=True)


def commit_change(
    root: Path, relative: str, original: bytes, updated: bytes, *,
    verify: Callable[[], None] | None = None, undo_of: str = "",
) -> Path:
    """Replace one source atomically, recording only changes that survive verification."""
    root = root.resolve()
    relative = _safe_relative_path(relative).as_posix()
    target = _plain(root / relative, root)
    if not target.is_file() or original == updated:
        raise ValueError("Исходник отсутствует или содержимое не изменилось.")
    with _write_lock:
        folder = _storage(root)
        folder.mkdir(parents=True, exist_ok=True)
        identifier = uuid.uuid4().hex
        backup = folder / f"{identifier}.bak"
        with backup.open("xb") as stream:
            stream.write(original)
        # On Windows multiple commits can fit into one tick of the wall clock.
        # Save the tie-breaker under the write lock instead of relying on UUID directory order.
        record = dict(id=identifier, date=datetime.now(timezone.utc).isoformat(), path=relative,
                      order=time.perf_counter_ns(),
                      before=_sha(original), after=_sha(updated), undo_of=undo_of)
        _replace(target, updated, original)
        try:
            if verify:
                verify()
            if target.read_bytes() != updated:
                raise ValueError("Файл был изменён во время проверки.")
            _write_text_atomic(folder / f"{identifier}.json", json.dumps(record, ensure_ascii=False))
        except Exception as exc:
            try:
                _replace(_plain(target, root), original, updated)
            except (OSError, ValueError) as restore_error:
                raise RuntimeError(f"Файл изменился. Ручное восстановление из {backup}") from restore_error
            raise RuntimeError(f"Исходная версия восстановлена. {exc}") from exc
    return backup


def _record(root: Path, identifier: str) -> dict:
    if not re.fullmatch("[a-f0-9]{32}", identifier):
        raise ValueError("Недопустимый номер записи.")
    folder = _storage(root)
    manifest = _plain(folder / f"{identifier}.json", folder)
    if manifest.stat().st_size > 32_768:
        raise ValueError("Недопустимый размер записи.")
    data = json.loads(manifest.read_text(encoding="utf-8"))
    fields = ("date", "id", "path", "before", "after", "undo_of")
    if not isinstance(data, dict) or not all(isinstance(data.get(k), str) for k in fields):
        raise ValueError("Запись истории повреждена.")
    if data["id"] != identifier or data["path"] != _safe_relative_path(data["path"]).as_posix():
        raise ValueError("Неверная запись истории.")
    if type(data.get("order", 0)) is not int:
        raise ValueError("Неверный порядок записи.")
    datetime.fromisoformat(data["date"])
    return data


def list_changes(root: Path) -> list[dict]:
    rows = []
    for path in _storage(root).glob("*.json"):
        try:
            rows.append(_record(root, path.stem))
        except (ValueError, OSError):
            continue
    return sorted(rows, key=lambda row: (row["date"], row.get("order", 0)), reverse=True)


def rollback_change(root: Path, identifier: str) -> Path:
    """Reverse only the selected edit, and allow the restore itself to be undone."""
    root = root.resolve()
    record = _record(root, identifier)
    folder = _storage(root)
    previous = _plain(folder / f"{identifier}.bak", folder).read_bytes()
    if _sha(previous) != record["before"]:
        raise ValueError("Контрольная сумма резервной копии не совпадает.")
    current = _plain(root / record["path"], root).read_bytes()
    if _sha(current) != record["after"]:
        raise ValueError("Файл изменился позже. Откат отменён, чтобы сохранить новые правки.")
    return commit_change(root, record["path"], current, previous, undo_of=identifier)
