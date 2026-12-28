"""Reversible source changes. The unit of verification, history and undo is a complete bundle."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from improvement_delivery import (
    MAX_PROPOSAL_FILES, MAX_PROPOSAL_FILE_BYTES, MAX_PROPOSAL_TOTAL_BYTES,
    _is_test_module_path, _safe_relative_path, _write_text_atomic,
)

_write_lock = threading.Lock()


def _sha(data: bytes | None) -> str:
    return "absent" if data is None else hashlib.sha256(data).hexdigest()


def _plain(path: Path, boundary: Path) -> Path:
    current = path
    while True:
        try:
            info = current.lstat()
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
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


def _read(path: Path, boundary: Path) -> bytes | None:
    _plain(path, boundary)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_PROPOSAL_FILE_BYTES:
        raise ValueError(f"Недоступный файл, жёсткая ссылка или превышен лимит размера. {path.name}")
    return path.read_bytes()


def _replace(target: Path, content: bytes | None, expected: bytes | None, root: Path) -> None:
    _plain(target, root)
    if content is None:
        # Only undo of a previously created test may remove a file.
        if expected is None or _read(target, root) != expected:
            raise ValueError("Новый файл изменился. Удаление отменено.")
        target.unlink()
        return
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            if _read(target, root) != expected:
                raise ValueError("Файл изменился после проверки. Перезапись отменена.")
            if expected is not None:
                shutil.copymode(target, temp)
                os.replace(temp, target)
            elif os.name == "nt":
                # Windows rename and POSIX link both refuse an intervening file.
                os.rename(temp, target)
            else:
                os.link(temp, target)
        finally:
            temp.unlink(missing_ok=True)


def _summary(files: list[dict]) -> dict:
    """Bind the whole set to the existing single-entry history format."""
    if len(files) == 1:
        return files[0]
    def digest(key):
        return _sha(json.dumps([(row["path"], row[key]) for row in files]).encode())
    return dict(path=", ".join(row["path"] for row in files), before=digest("before"), after=digest("after"))


def _validate(files: list[dict]) -> None:
    if not isinstance(files, list) or not 1 <= len(files) <= MAX_PROPOSAL_FILES:
        raise ValueError("Недопустимый размер записи истории.")
    seen = set()
    for row in files:
        if not isinstance(row, dict) or not all(isinstance(row.get(k), str) for k in ("path", "before", "after")):
            raise ValueError("Запись файла повреждена.")
        relative = row["path"]
        if (relative != _safe_relative_path(relative).as_posix() or relative.casefold() in seen
                or len(relative) > 240 or row["before"] == row["after"]):
            raise ValueError("Некорректный или повторяющийся файл в истории.")
        seen.add(relative.casefold())
        for key in ("before", "after"):
            if row[key] == "absent" and len(files) > 1 and _is_test_module_path(relative):
                continue
            if not re.fullmatch("[0-9a-f]{64}", row[key]):
                raise ValueError("Некорректная контрольная сумма файла.")


def commit_changes(
    root: Path, changes: dict[str, tuple[bytes | None, bytes | None]], *,
    verify: Callable[[], None] | None = None, undo_of: str = "",
) -> Path:
    """Preflight every destination, back up all originals, then replace and verify as a group."""
    root = root.resolve()
    files = [dict(path=p, before=_sha(old), after=_sha(new)) for p, (old, new) in changes.items()]
    _validate(files)
    sizes = [len(value) for pair in changes.values() for value in pair if value is not None]
    if (sum(sizes) > MAX_PROPOSAL_TOTAL_BYTES or max(sizes) > MAX_PROPOSAL_FILE_BYTES
            or any(new is None and not undo_of for old, new in changes.values())):
        raise ValueError("Запрещено удаление исходников или превышен размер пакета.")
    with _write_lock:
        for relative, (before, _) in changes.items():
            target = root / relative
            if _read(target, root) != before or not target.parent.is_dir():
                raise ValueError(f"Файл изменился или недоступен. Перезапись отменена. {relative}")
        folder = _storage(root)
        folder.mkdir(parents=True, exist_ok=True)
        identifier = uuid.uuid4().hex
        group = len(files) > 1
        backup = folder / (identifier if group else f"{identifier}.bak")
        record = dict(id=identifier, date=datetime.now(timezone.utc).isoformat(),
                      order=time.perf_counter_ns(), undo_of=undo_of, **_summary(files))
        if group:
            record["files"] = files
            backup.mkdir()
            # Preserve the path map outside the applied history even after an interrupted write.
            _write_text_atomic(backup / "manifest.json", json.dumps(record, ensure_ascii=False))
        for index, (old, _) in enumerate(changes.values()):
            if old is not None:
                copy = backup / f"{index}.bak" if group else backup
                with _plain(copy, folder).open("xb") as stream:
                    stream.write(old)
                    stream.flush()
                    os.fsync(stream.fileno())
                if _read(copy, folder) != old:
                    raise ValueError("Резервная копия не прошла проверку.")
        written = []
        try:
            for relative, (old, new) in changes.items():
                _replace(root / relative, new, old, root)
                written.append(relative)
            if verify:
                verify()
            for relative, (_, new) in changes.items():
                if _read(root / relative, root) != new:
                    raise ValueError(f"Файл изменился во время проверки. {relative}")
            _write_text_atomic(folder / f"{identifier}.json", json.dumps(record, ensure_ascii=False))
        except Exception as exc:
            conflicts = []
            for relative in reversed(written):
                old, new = changes[relative]
                try:
                    _replace(root / relative, old, new, root)
                except (OSError, ValueError):
                    # Restore all other files, but never overwrite an intervening edit.
                    conflicts.append(relative)
            if conflicts:
                raise RuntimeError(f"Не удалось восстановить {', '.join(conflicts)}. Копии сохранены в {backup}") from exc
            raise RuntimeError(f"Исходная версия восстановлена. {exc}") from exc
    return backup


def commit_change(
    root: Path, relative: str, original: bytes, updated: bytes, *,
    verify: Callable[[], None] | None = None, undo_of: str = "",
) -> Path:
    """Preserve the single-file API and the original .bak path convention."""
    relative = _safe_relative_path(relative).as_posix()
    return commit_changes(root, {relative: (original, updated)}, verify=verify, undo_of=undo_of)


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
    files = data.get("files", [data])
    _validate(files)
    if data["id"] != identifier or any(data[k] != value for k, value in _summary(files).items()):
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
    """Reverse a complete transaction only if all targets and backups are unchanged."""
    root = root.resolve()
    record = _record(root, identifier)
    folder = _storage(root)
    changes = {}
    files = record.get("files", [record])
    for index, row in enumerate(files):
        backup = folder / identifier / f"{index}.bak" if len(files) > 1 else folder / f"{identifier}.bak"
        previous = _read(backup, folder)
        if _sha(previous) != row["before"]:
            raise ValueError("Контрольная сумма резервной копии не совпадает.")
        current = _read(root / row["path"], root)
        if _sha(current) != row["after"]:
            raise ValueError("Файл изменился позже. Откат отменён, чтобы сохранить новые правки.")
        changes[row["path"]] = (current, previous)
    return commit_changes(root, changes, undo_of=identifier)
