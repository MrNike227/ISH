"""Ollama model storage for the current Windows user. No model files live in ISH's backup."""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from offline import local_url
from resource_governor import psutil

WINDOWS = os.name == "nt"
VARIABLE = "OLLAMA_MODELS"
RESTART = ("Полностью закрой Ollama через значок в трее и запусти из меню «Пуск». "
           "Затем нажми «Проверить папку».")
# Rounded estimates from the default Ollama registry manifests, decimal MB.
DOWNLOAD_MB = {
    "qwen3:14b": 9277, "qwen3:8b": 5226, "qwen3:4b": 2498,
    "qwen2.5-coder:7b": 4684, "qwen2.5-coder:3b": 1930,
    "qwen2.5:3b": 1930, "qwen2.5:1.5b": 987,
}


def configured_folder(*, default=True):
    """Read the persistent user setting even if ISH started before the change."""
    value = os.environ.get(VARIABLE, "")
    if WINDOWS:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                value, kind = winreg.QueryValueEx(key, VARIABLE)
                if kind == winreg.REG_EXPAND_SZ:
                    value = winreg.ExpandEnvironmentStrings(value)
        except FileNotFoundError:
            pass
    value = str(value).strip().strip('"')
    if value:
        return Path(value)
    return Path.home() / ".ollama" / "models" if default else None


def _save_folder(folder):
    import winreg
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, VARIABLE, 0, winreg.REG_SZ, str(folder))
    # Ask Explorer to refresh the environment inherited by newly launched apps.
    try:
        ctypes.windll.user32.SendMessageTimeoutW(
            0xffff, 0x001a, 0, ctypes.c_wchar_p("Environment"), 0x0002, 2000, None)
    except OSError:
        pass  # The user variable is persisted and will apply at next sign-in.


def server_folder(base):
    """Check the listener itself. Ollama Desktop can override the user's setting."""
    if not psutil or not local_url(base):
        return None
    url = urlsplit(base)
    host = "127.0.0.1" if url.hostname == "localhost" else url.hostname
    try:
        port = url.port or 11434
        pids = {c.pid for c in psutil.net_connections(kind="tcp")
                if c.status == psutil.CONN_LISTEN and c.laddr.port == port
                and c.laddr.ip in {host, "::", "0.0.0.0"}}
        if len(pids) != 1 or None in pids:
            return None
        proc = psutil.Process(pids.pop())
        if proc.name().lower() not in ("ollama.exe", "ollama") or proc.username() != psutil.Process().username():
            return None
        setting = next((v for k, v in proc.environ().items() if k.upper() == VARIABLE), "")
        value = setting.strip().strip('"')
        if not value:
            return Path.home() / ".ollama" / "models"
        return Path(value) if Path(value).is_absolute() else None
    except (psutil.Error, OSError, ValueError, NotImplementedError):
        return None


def source_folder(base):
    """Use Ollama Desktop's own location when there is no user variable."""
    return configured_folder(default=False) or server_folder(base) or configured_folder()


def _free(folder):
    # The default store may not have been created yet on a fresh install.
    while not folder.exists() and folder != folder.parent:
        folder = folder.parent
    return shutil.disk_usage(folder).free


def inspect_folder(base):
    actual = server_folder(base)
    configured = configured_folder(default=False) or actual or configured_folder()
    free = _free(configured) / 1e9
    status = f"Выбрано · {configured}  ·  свободно {free:.1f} ГБ"
    if actual is None:
        return status + "\nПапка сервера не подтверждена. Проверь запуск локальной Ollama и адрес."
    if actual.resolve() != configured.resolve():
        return status + f"\nСервер использует {actual}. " + RESTART
    return status + "\nOllama использует эту папку."


def check_download(base, missing, notify):
    if not WINDOWS:
        return
    configured = configured_folder(default=False)
    actual = server_folder(base)
    if actual is None and configured and missing:
        raise RuntimeError(f"Не удалось подтвердить папку сервера {configured}. Загрузка остановлена. " + RESTART)
    if configured and actual is not None and actual.resolve() != configured.resolve():
        # A manually configured Ollama Desktop path can take priority over OLLAMA_MODELS.
        raise RuntimeError(f"Ollama использует {actual}. Выбрано {configured}. " + RESTART
                           + " Если путь не изменился, проверь папку моделей в настройках самой Ollama.")
    if not missing:
        return
    folder = actual or configured_folder()
    try:
        free = _free(folder)
    except OSError as exc:
        raise RuntimeError(f"Диск для моделей недоступен. Проверь папку {folder}.") from exc
    needed = sum(DOWNLOAD_MB[name] for name in set(missing)) * 1_000_000
    detail = f"{folder} · свободно {free / 1e9:.1f} ГБ, для загрузки ориентировочно {needed / 1e9:.1f} ГБ."
    if free < needed:
        raise RuntimeError("Недостаточно места. " + detail + " Выбери папку на другом диске.")
    notify(detail)


def _check_path(path):
    if not path.is_absolute() or path == path.parent or path.drive.startswith("\\\\"):
        raise ValueError("Выбери отдельную папку на локальном диске.")
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"Выбери обычную папку без ссылок и точек подключения. Обнаружено {path}.")
    if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
        raise ValueError(f"Необычный тип файла {path}.")


def _inventory(source):
    files = {}
    for part in ("blobs", "manifests"):
        root = source / part
        if not os.path.lexists(root):
            continue
        _check_path(root)
        if not root.is_dir():
            raise ValueError(f"Ожидалась папка {root}.")
        pending = [root]
        while pending:
            for path in pending.pop().iterdir():
                _check_path(path)
                if path.is_dir():
                    pending.append(path)
                elif part != "blobs" or re.fullmatch("sha256-[a-fA-F0-9]{64}", path.name):
                    info = path.stat()
                    files[path.relative_to(source)] = (info.st_size, info.st_mtime_ns)
    return files


def _verify_manifest(path, files):
    try:
        manifest = json.loads(path.read_bytes())
        parts = [manifest.get("config") or {}, *manifest.get("layers", [])]
        for part in parts:
            digest = part.get("digest")
            if digest and (not re.fullmatch(r"sha256:[a-f0-9]{64}", digest)
                           or Path("blobs", digest.replace(":", "-")) not in files):
                raise ValueError()
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError(f"Манифест {path.name} повреждён или отсутствуют файлы модели.") from exc


def _copy_models(source, target, stop, notify):
    _check_path(source)
    files = _inventory(source)
    if not any(path.parts[0] == "manifests" for path in files):
        raise ValueError("Не нашёл готовых моделей. Для новой установки выбери папку без копирования.")
    size = sum(item[0] for item in files.values())
    free = _free(target)
    if free < size:
        raise ValueError(f"Для копии нужно {size / 1e9:.2f} ГБ, свободно {free / 1e9:.2f} ГБ.")
    done, last = 0, -1
    # Stage on the destination volume only. Publish manifests after their blobs.
    with tempfile.TemporaryDirectory(dir=target, prefix=".ish-copy-") as temp:
        stage = Path(temp)
        for relative in files:
            if stop.is_set():
                raise InterruptedError()
            src, dst = source / relative, stage / relative
            _check_path(src)
            dst.parent.mkdir(parents=True, exist_ok=True)
            blob = relative.parts[0] == "blobs"
            digest = hashlib.sha256()
            with src.open("rb") as reader, dst.open("xb") as writer:
                while data := reader.read(4 * 1024**2):
                    if stop.is_set():
                        raise InterruptedError()
                    writer.write(data)
                    if not blob:
                        digest.update(data)
                    done += len(data)
                    percent = int(done * 100 / max(1, size * 2))
                    if percent != last:
                        notify(f"Копирование в {target} · {percent}%")
                        last = percent
            expected = relative.name[7:].lower() if blob else digest.hexdigest()
            digest = hashlib.sha256()
            with dst.open("rb") as reader:
                while data := reader.read(4 * 1024**2):
                    if stop.is_set():
                        raise InterruptedError()
                    digest.update(data)
                    done += len(data)
                    percent = int(done * 100 / max(1, size * 2))
                    if percent != last:
                        notify(f"Проверка копии · {percent}%")
                        last = percent
            if digest.hexdigest() != expected or dst.stat().st_size != files[relative][0]:
                raise ValueError(f"Не совпала контрольная сумма {relative.name}. Проверь исходную модель.")
            if not blob:
                _verify_manifest(dst, files)
        if _inventory(source) != files or any(path != stage for path in target.iterdir()):
            raise ValueError("Во время копирования папки изменились. Заверши загрузки и повтори попытку.")
        if stop.is_set():
            raise InterruptedError()
        for part in ("blobs", "manifests"):
            if (stage / part).exists():
                (stage / part).rename(target / part)


def switch_folder(source, target, copy, stop, notify, *, base=""):
    """Write the user setting only after a successful copy or explicit folder selection."""
    _check_path(target)
    if not target.is_dir():
        raise ValueError("Выбери папку.")
    old, new = source.resolve(), target.resolve()
    if old == new or old in new.parents or new in old.parents:
        raise ValueError("Выбери отдельную папку вне прежнего хранилища.")
    entries = {item.name for item in target.iterdir()}
    if copy and entries:
        raise ValueError("Для копирования нужна пустая папка. Существующие файлы сохранены.")
    model_dirs = entries.intersection({"blobs", "manifests"})
    if entries and not model_dirs:
        raise ValueError("Выбери пустую папку или папку с моделями Ollama.")
    for name in model_dirs:
        _check_path(target / name)
        if not (target / name).is_dir():
            raise ValueError("Неверная структура папки моделей.")
    with tempfile.TemporaryFile(dir=target):
        pass
    if copy:
        if not source.is_dir():
            raise ValueError("Исходной папки пока нет. Для новой установки нажми «Папка моделей Ollama».")
        _copy_models(source, target, stop, notify)
    if stop.is_set():
        raise InterruptedError()
    if source != source_folder(base):
        raise ValueError("Папка Ollama изменилась во время настройки. Проверь её и повтори попытку.")
    _save_folder(target)
