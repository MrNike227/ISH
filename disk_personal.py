"""Find standalone personal media and archives, then move one confirmed file on Windows."""
from __future__ import annotations

import ctypes
import hashlib
import os
import re
import shutil
import stat
import uuid
from collections import deque
from contextlib import contextmanager
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

from disk_inventory import Candidate, system_drive
from disk_temporary import FileStamp, check_handle, exclusive_file, snapshot
from ollama_storage import configured_folder

WINDOWS = os.name == "nt"
if WINDOWS:
    import msvcrt


MIN_BYTES = 100 * 1024**2
_BLOCK = 2 * 1024**2
# KNOWNFOLDERIDs. A redirected folder, even on C:, is outside this tool's scope.
_PROFILE = "5E6C858F-0E22-4760-9AFE-EA3317B67173"
_FOLDERS = {
    "Downloads": ("Загрузки", "374DE290-123F-4565-9164-39C4925E467B"),
    "Videos": ("Видео", "18989B1D-99B5-455B-841C-AB7C74E4DDFC"),
    "Pictures": ("Изображения", "33E28130-4E1E-4676-835A-98395C3BC3BB"),
    "Music": ("Музыка", "4BD8D571-6D19-48D3-BE97-422220080E43"),
    "Documents": ("Документы", "FDD39AD0-238F-46AF-ADB4-6C85480369C7"),
    "Desktop": ("Рабочий стол", "B4BFCC3A-DB2C-424C-B029-7FE99A87C641"),
}
_EXTENSIONS = {
    ".mp4", ".mkv", ".mov", ".avi", ".webm", ".wmv", ".m4v", ".mpg", ".mpeg",
    ".mp3", ".flac", ".m4a", ".wav", ".ogg", ".aac",
    ".png", ".jpg", ".jpeg", ".heic", ".webp", ".tif", ".tiff",
    ".zip", ".rar", ".7z", ".tar", ".tgz",
}
_PROTECTED = {
    "windows", "windows.old", "program files", "program files (x86)", "programdata", "appdata",
    "recovery", "system volume information", "windowsapps", "msixvc", "wpsystem",
    "steam", "steamapps", "steamlibrary", "epic games", "xboxgames", "games", "игры", "node_modules",
    "my games", "saved games", "virtual machines", "virtualbox vms", "venv", "__pycache__",
    "ish_backups", "ish_container", "temp", "tmp",
}
_CLOUD = ("onedrive", "dropbox", "google drive", "googledrive", "icloud", "nextcloud", "yandex",
          "яндекс", "мой диск", "облако", "megasync", "owncloud")
_PROJECT_MARKERS = {".git", ".svn", ".venv", "package.json", "pyproject.toml", "node_modules", "steamapps",
                    "cargo.toml", "cmakelists.txt", "go.mod", "build.gradle", "pom.xml", "composer.json"}
_PROGRAM = {".dll", ".exe", ".msi", ".appx", ".msix", ".sys", ".py", ".jar", ".sln", ".vhd", ".vhdx",
            ".vmdk", ".vdi", ".bat", ".cmd", ".ps1", ".vbs", ".com", ".scr", ".csproj", ".pak"}
_UNSAFE_ATTRIBUTES = (
    stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_SYSTEM | stat.FILE_ATTRIBUTE_HIDDEN
    | stat.FILE_ATTRIBUTE_ENCRYPTED | stat.FILE_ATTRIBUTE_OFFLINE | stat.FILE_ATTRIBUTE_READONLY
    | stat.FILE_ATTRIBUTE_SPARSE_FILE | stat.FILE_ATTRIBUTE_TEMPORARY
    | 0x40000 | 0x400000  # recall on open/data access
)


def _known(guid):
    shell = ctypes.WinDLL("shell32")
    known = shell.SHGetKnownFolderPath
    known.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.HANDLE, ctypes.POINTER(ctypes.c_wchar_p)]
    known.restype = ctypes.c_long
    pointer = ctypes.c_wchar_p()
    try:
        # KF_FLAG_DONT_VERIFY avoids touching a redirected network folder.
        if known(uuid.UUID(guid).bytes_le, 0x4000, None, ctypes.byref(pointer)) != 0 or not pointer.value:
            raise OSError("Не удалось определить локальную папку Windows.")
        return Path(pointer.value)
    finally:
        if pointer:
            ctypes.windll.ole32.CoTaskMemFree(pointer)


def _fixed(path):
    if not path.is_absolute() or not re.fullmatch(r"[a-zA-Z]:", path.drive):
        return False
    return ctypes.windll.kernel32.GetDriveTypeW(str(path.anchor)) == 3  # DRIVE_FIXED


def _roots(drive):
    if not WINDOWS:
        return {}
    profile = _known(_PROFILE)
    if profile.drive.casefold() != drive.casefold() or not _fixed(profile):
        return {}
    result = {}
    for folder, (label, guid) in _FOLDERS.items():
        try:
            root = _known(guid)
        except OSError:
            continue
        if root == profile / folder:
            result[root] = label
    return result


def _protected_paths(config):
    paths = [config.get(key) for key in ("install_dir", "install_root_dir", "updates_dir", "backup_dir")]
    paths.extend(os.environ.get(key) for key in (
        "OneDrive", "OneDriveCommercial", "OneDriveConsumer", "APPDATA", "LOCALAPPDATA",
        "ProgramData", "ProgramFiles", "ProgramFiles(x86)", "SystemRoot", "MOYA_TEMP_ROOT",
        "ISH_PROJECT_DIR", "MOYA_PROJECT_DIR", "OLLAMA_MODELS",
    ))
    paths.append(configured_folder())
    return tuple(Path(p) for p in paths if p and Path(p).is_absolute())


def _plain_name(name):
    return (not name.startswith((".", "$")) and name == name.rstrip(" .")
            and not re.search(r'[<>:"/\\|?*\x00-\x1f\u200b-\u200f\u202a-\u202e\u2066-\u2069]', name)
            and not re.match(r"^(?:con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³]) *(?:\.|$)", name, re.I))


def _personal_name(path):
    return (_plain_name(path.name) and path.suffix.casefold() in _EXTENSIONS
            and not any(ext.casefold() in _PROGRAM for ext in path.suffixes)
            and not re.search(r"\.part\d+\.rar$|\.\d+\.(?:zip|7z|rar)$", path.name, re.I))


def _split_archive(path):
    # Older split ZIP/RAR sets use an ordinary .zip or .rar for one volume.
    parts = {".zip": (".z01", ".zip.001"), ".rar": (".r00", ".r01"), ".7z": (".7z.001",)}
    return any(os.path.lexists(path.with_suffix(part)) for part in parts.get(path.suffix.casefold(), ()))


def _ordinary(info, *, directory):
    attrs = getattr(info, "st_file_attributes", 0)
    if directory:
        # Windows marks even normal personal folders read-only to retain their icon.
        attrs &= ~stat.FILE_ATTRIBUTE_READONLY
    return not (attrs & _UNSAFE_ATTRIBUTES) and (
        stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    )


def _check_node(part):
    name = part.name.casefold()
    if (not _plain_name(part.name) or name in _PROTECTED or name.startswith(_CLOUD)
            or not _ordinary(part.lstat(), directory=True)):
        raise ValueError("Недопустимая папка, ссылка или точка подключения.")


def _check_folder(path, protected):
    if (not path.is_absolute() or path == path.parent
            or any(path == p or p in path.parents for p in protected)):
        raise ValueError("Нужна отдельная локальная папка вне каталогов программ и облака.")
    for part in (*reversed(path.parents), path):
        if part != part.parent:
            _check_node(part)


def _application_marker(name):
    return name.casefold() in _PROJECT_MARKERS or Path(name).suffix.casefold() in _PROGRAM


def scan(scan, config):
    """Metadata only. Process a whole subdirectory before offering any of its files."""
    protected = _protected_paths(config)
    roots = _roots(scan.drive)
    if not roots:
        scan.warn("На этом диске нет доступных стандартных личных папок Windows.")
        return
    pending = deque((path, path) for path in roots)
    while pending and not scan.cancelled():
        folder, root = pending.popleft()
        try:
            _check_folder(folder, protected)
            children, files = [], []
            with os.scandir(folder) as entries:
                for entry in entries:
                    path = Path(entry.path)
                    if not scan.visit(path):
                        return
                    if folder != root and _application_marker(entry.name):
                        children.clear()
                        files.clear()
                        scan.skip()
                        break
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            children.append((path, root))
                        elif _personal_name(path):
                            # Windows DirEntry.stat may omit st_nlink. Recheck large files by name.
                            if (entry.stat(follow_symlinks=False).st_size >= MIN_BYTES
                                    and _ordinary(path.lstat(), directory=False) and not _split_archive(path)):
                                files.append(path)
                    except OSError:
                        scan.skip()
            pending.extend(children)
            for path in files:
                if scan.cancelled():
                    return
                try:
                    stamp = snapshot(path)
                    if stamp.size < MIN_BYTES:
                        continue
                    date = datetime.fromtimestamp(stamp.mtime_ns / 1e9).strftime("%d.%m.%Y")
                except (OSError, ValueError, OverflowError):
                    scan.skip()
                    continue
                detail = f"{roots[root]} · {path.suffix[1:].upper()} · изменён {date}"
                if not scan.add(Candidate("file", path.name, path, stamp.size, detail, stamp)):
                    return
        except (OSError, ValueError):
            scan.skip()


def _check_stop(cancelled):
    if cancelled():
        raise InterruptedError("Перенос отменён. Исходный файл сохранён.")


def _validate(item, target, config, cancelled):
    if not WINDOWS:
        raise OSError("Перенос доступен в Windows.")
    path = item.path
    if (item.kind != "file" or not isinstance(item.stamp, FileStamp)
            or not isinstance(path, Path) or not _personal_name(path)
            or item.name != path.name or item.size != item.stamp.size or item.size < MIN_BYTES):
        raise ValueError("Сначала выберите личный файл из результатов сканирования.")
    drive = system_drive()
    root = next((p for p in _roots(drive) if p in path.parents), None)
    if root is None or not _fixed(target) or target.drive.casefold() == drive.casefold():
        raise ValueError("Выберите папку на другом локальном жёстком диске или SSD.")
    protected = _protected_paths(config)
    _check_folder(path.parent, protected)
    _check_folder(target, protected)
    for folder in (target, *path.parents):
        if folder == root:
            break
        with os.scandir(folder) as entries:
            for entry in entries:
                _check_stop(cancelled)
                if _application_marker(entry.name):
                    raise ValueError("Папка используется программой или проектом. Перенос пропущен.")
    if not _ordinary(path.lstat(), directory=False) or _split_archive(path) or snapshot(path) != item.stamp:
        raise ValueError("Файл изменился после анализа. Повторите сканирование.")
    if os.path.lexists(target / path.name):
        raise FileExistsError("В выбранной папке уже есть объект с таким именем.")
    if shutil.disk_usage(target).free < item.size:
        raise OSError("Недостаточно места на выбранном диске.")


def _set_info(handle, kind, value):
    api = ctypes.WinDLL("kernel32", use_last_error=True).SetFileInformationByHandle
    api.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    api.restype = wintypes.BOOL
    if not api(handle, kind, ctypes.byref(value), ctypes.sizeof(value)):
        raise ctypes.WinError(ctypes.get_last_error())


def _publish(handle, destination, mtime_ns):
    """Rename the verified, still locked file without replacing a late arrival."""
    modified = ctypes.c_uint64(mtime_ns // 100 + 116444736000000000)
    api = ctypes.WinDLL("kernel32", use_last_error=True).SetFileTime
    api.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    api.restype = wintypes.BOOL
    if not api(handle, None, None, ctypes.byref(modified)):
        raise ctypes.WinError(ctypes.get_last_error())

    name = str(destination).encode("utf-16-le")

    class RenameInfo(ctypes.Structure):
        _fields_ = (("replace", wintypes.BOOL), ("root", wintypes.HANDLE),
                    ("length", wintypes.DWORD), ("name", ctypes.c_char * (len(name) + 2)))

    info = RenameInfo(False, None, len(name))
    ctypes.memmove(ctypes.addressof(info) + RenameInfo.name.offset, name, len(name))
    _set_info(handle, 3, info)  # FileRenameInfo


@contextmanager
def _destination(path):
    """CREATE_NEW + no sharing. On failure delete only our unpublished file by handle."""
    api = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
    api.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    api.restype = wintypes.HANDLE
    stage = path.with_name("ISH-" + uuid.uuid4().hex + ".part")
    handle = api(str(stage), 0xC0010000, 0, None, 1, 0x00200000, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
    except BaseException:
        ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(handle))
        raise
    with os.fdopen(fd, "w+b", buffering=0) as writer:
        published = False

        def publish(stamp):
            nonlocal published
            _publish(handle, path, stamp.mtime_ns)
            published = True
            if check_handle(handle, path).size != stamp.size:
                raise ValueError("Проверка записанного файла не пройдена. Исходный файл сохранён.")

        try:
            identity = check_handle(handle, stage)
            yield writer, identity.dev, publish
        finally:
            if not published:
                _set_info(handle, 4, ctypes.c_ubyte(1))  # FileDispositionInfo


def _copy_and_check(source, writer, expected, cancelled):
    hasher = hashlib.sha256()
    remaining = expected
    while remaining:
        _check_stop(cancelled)
        data = source.read(min(remaining, _BLOCK))
        if remaining == expected and data.startswith(b"MZ"):
            raise ValueError("Файл похож на программу. Перенос отменён.")
        if not data or writer.write(data) != len(data):
            raise OSError("Не удалось полностью записать файл.")
        remaining -= len(data)
        hasher.update(data)
    if source.read(1):
        raise OSError("Размер исходного файла изменился.")
    writer.flush()
    os.fsync(writer.fileno())
    writer.seek(0)
    actual = hashlib.sha256()
    while True:
        _check_stop(cancelled)
        block = writer.read(_BLOCK)
        if not block:
            break
        actual.update(block)
    if actual.digest() != hasher.digest():
        raise OSError("Контрольная сумма копии не совпадает. Исходный файл сохранён.")


def move(item, target_folder: Path, config, cancelled) -> Path:
    """One explicit selection per transfer. The verified copy survives any later error."""
    _check_stop(cancelled)
    _validate(item, target_folder, config, cancelled)
    destination = target_folder / item.name
    with exclusive_file(item.path, item.stamp) as source, _destination(destination) as (writer, volume, publish):
        if volume == item.stamp.dev:
            raise ValueError("Назначение находится на том же томе.")
        _copy_and_check(source, writer, item.size, cancelled)
        _check_stop(cancelled)
        _check_folder(target_folder, _protected_paths(config))
        publish(item.stamp)
        os.fsync(writer.fileno())
        _check_stop(cancelled)
        source.remove_verified()
    return destination
