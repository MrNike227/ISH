"""User-initiated disk maintenance. File actions only accept an explicit preview selection."""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, replace
from pathlib import Path

import disk_personal
import disk_programs
import disk_temporary
import ollama_storage
from disk_inventory import Candidate, Inventory, Scan, system_drive

WINDOWS = os.name == "nt"


def quantity(n):
    if n is None:
        return "—"
    for power, label in ((4, "ТиБ"), (3, "ГиБ"), (2, "МиБ"), (1, "КиБ")):
        if n >= 1024**power:
            return f"{n / 1024**power:.2f} {label}".replace(".", ",")
    return f"{n} Б"


def _space(drive):
    try:
        usage = shutil.disk_usage(drive + "\\")
        return usage.total, usage.free
    except OSError:
        return None, None


def _models(scan, config):
    """Report only local blobs. Do not query the network, hash files or move models here."""
    folder = ollama_storage.source_folder(config.get("ollama_url", ""))
    if not folder.is_absolute() or folder.drive.upper() != scan.drive or folder == folder.parent:
        return
    blobs = folder / "blobs"
    try:
        disk_temporary.check_path(blobs)
    except FileNotFoundError:
        return
    size = 0
    count = 0
    with os.scandir(blobs) as entries:
        for entry in entries:
            if not scan.visit(entry.path):
                return
            if not entry.name.startswith("sha256-"):
                continue
            try:
                size += disk_temporary.check_path(Path(entry.path), directory=False).st_size
                count += 1
            except (OSError, ValueError):
                scan.skip()
    if count:
        scan.add(Candidate("program", "Модели Ollama", folder, size,
                           "Размер файлов весов в папке blobs. Остановите Ollama и откройте «Перенести модели». "
                           "Старая копия останется на диске. Перед её удалением проверьте новую папку и запуск модели.",
                           action="ollama"))


def inspect_disk(config, stop, progress=None):
    if not WINDOWS:
        raise OSError("Анализ системного диска доступен в Windows.")
    scan = Scan(stop=stop, progress=progress)
    total, free = _space(scan.drive)
    sections = (("Временные файлы", disk_temporary.scan), ("Модели Ollama", _models),
                ("Программы", disk_programs.scan), ("Личные файлы", disk_personal.scan))
    for title, collect in sections:
        if scan.cancelled():
            raise InterruptedError()
        scan.begin(title)
        try:
            collect(scan, config)
        except InterruptedError:
            raise
        except (OSError, ValueError):
            scan.warn(f"{title} · часть данных недоступна.")
    if scan.cancelled():
        raise InterruptedError()
    items = sorted(scan.items, key=lambda x: (x.kind, -(x.size or 0), x.name.casefold()))
    return Inventory(scan.drive, tuple(items), total, free, scan.visited, scan.skipped, tuple(scan.notes))


@dataclass(frozen=True)
class Result:
    inventory: Inventory
    completed: int
    size: int
    skipped: int
    cancelled: bool
    details: str


def apply_selection(inventory, selected, config, stop, progress, *, folder=None):
    """Act on the displayed instances only. Each provider also revalidates the live file."""
    kind = "file" if folder is not None else "temp"
    selected = tuple(selected)
    authorized = {id(item) for item in inventory.items if item.kind == kind}
    requested = {id(item) for item in selected}
    if not WINDOWS or inventory.drive != system_drive():
        raise ValueError("Повторите анализ в Windows на текущем компьютере.")
    if (not selected or len(requested) != len(selected) or not requested <= authorized
            or any(item.path is None or item.stamp is None or type(item.size) is not int or item.size < 0
                   for item in selected)):
        raise ValueError("Выберите файлы из последнего анализа.")
    if folder is not None and not folder.is_absolute():
        raise ValueError("Укажите полный путь к папке на другом диске.")
    completed = set()
    processed = 0
    size = 0
    lines = []
    for index, item in enumerate(selected):
        if stop.is_set():
            break
        progress("Перенос" if folder else "Очистка", index, len(selected))
        try:
            if folder is None:
                disk_temporary.remove(item, config)
                lines.append(f"Удалён · {item.path}")
            else:
                target = disk_personal.move(item, folder, config, stop.is_set)
                lines.append(f"Перенесён · {item.path} → {target}")
        except InterruptedError:
            stop.set()
            break
        except (OSError, ValueError, RuntimeError) as error:
            lines.append(f"Пропущен · {item.path}\n{str(error)[:500] or 'Нет доступа к файлу.'}")
        else:
            completed.add(id(item))
            size += item.size
        processed += 1
    if processed < len(selected):
        lines.append(f"Остановлено. Осталось без обработки · {len(selected) - processed}.")
    total, free = _space(inventory.drive)
    remaining = tuple(item for item in inventory.items if id(item) not in completed)
    current = replace(inventory, items=remaining, total=total, free=free)
    return Result(current, len(completed), size, processed - len(completed), processed < len(selected),
                  "\n".join(lines))
