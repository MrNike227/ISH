"""Conservative cleanup of old, individual scratch files in two known locations.

All mutations use a Windows handle which remains open from identity checks until
deletion. Nothing here requests elevation, invokes a shell or removes directories.
"""
from __future__ import annotations

import ctypes
import os
import re
import stat
import time
from contextlib import contextmanager
from ctypes import wintypes as wt
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from disk_inventory import Candidate, system_drive

WINDOWS = os.name == "nt"
MIN_AGE_NS = 7 * 86400 * 10**9
# Reparse points, offline files and placeholders whose access could trigger a download.
_UNSAFE = stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_OFFLINE | 0x40000 | 0x400000
_SPECIAL = (_UNSAFE | stat.FILE_ATTRIBUTE_DIRECTORY | stat.FILE_ATTRIBUTE_SYSTEM
            | stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_READONLY
            | stat.FILE_ATTRIBUTE_ENCRYPTED | stat.FILE_ATTRIBUTE_SPARSE_FILE)


@dataclass(frozen=True)
class FileStamp:
    size: int
    mtime_ns: int
    ctime_ns: int
    dev: int
    ino: int
    changed_ns: int = 0


class _FileInfo(ctypes.Structure):
    _fields_ = [
        ("attributes", wt.DWORD), ("created", wt.FILETIME), ("accessed", wt.FILETIME),
        ("modified", wt.FILETIME), ("volume", wt.DWORD), ("size_high", wt.DWORD),
        ("size_low", wt.DWORD), ("links", wt.DWORD), ("index_high", wt.DWORD),
        ("index_low", wt.DWORD),
    ]


def _bind(dll, name, result, *args):
    function = getattr(dll, name)
    function.restype, function.argtypes = result, list(args)
    return function


if WINDOWS:
    _k = ctypes.WinDLL("kernel32", use_last_error=True)
    _a = ctypes.WinDLL("advapi32", use_last_error=True)
    _ptr, _dword, _handle = ctypes.c_void_p, wt.DWORD, wt.HANDLE
    _attributes = _bind(_k, "GetFileAttributesW", _dword, wt.LPCWSTR)
    _open = _bind(_k, "CreateFileW", _handle, wt.LPCWSTR, _dword, _dword, _ptr, _dword, _dword, _handle)
    _close = _bind(_k, "CloseHandle", wt.BOOL, _handle)
    _info = _bind(_k, "GetFileInformationByHandle", wt.BOOL, _handle, _ptr)
    _info_ex = _bind(_k, "GetFileInformationByHandleEx", wt.BOOL, _handle, ctypes.c_int, _ptr, _dword)
    _final_name = _bind(_k, "GetFinalPathNameByHandleW", _dword, _handle, wt.LPWSTR, _dword, _dword)
    _read = _bind(_k, "ReadFile", wt.BOOL, _handle, _ptr, _dword, _ptr, _ptr)
    _set_info = _bind(_k, "SetFileInformationByHandle", wt.BOOL, _handle, ctypes.c_int, _ptr, _dword)
    _owner = _bind(_a, "GetSecurityInfo", _dword, _handle, _dword, _dword, _ptr, _ptr, _ptr, _ptr, _ptr)
    _token = _bind(_a, "GetTokenInformation", wt.BOOL, _handle, ctypes.c_int, _ptr, _dword, _ptr)
    _equal = _bind(_a, "EqualSid", wt.BOOL, _ptr, _ptr)
    _free = _bind(_k, "LocalFree", _ptr, _ptr)
    _folder = _bind(ctypes.WinDLL("shell32"), "SHGetFolderPathW", wt.LONG, _handle, ctypes.c_int,
                    _handle, _dword, wt.LPWSTR)


def check_path(path: Path, *, directory=True):
    """Check all ancestors without resolve(), which could silently cross a junction."""
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Нужен абсолютный локальный путь без переходов в родительский каталог.")
    if WINDOWS and not re.fullmatch(r"[A-Za-z]:", path.drive):
        raise ValueError("Допустим только локальный диск.")
    for part in (*reversed(path.parents), path):
        if WINDOWS:
            if (part != Path(path.anchor) and (":" in part.name or part.name.endswith((" ", "."))
                                                or part.is_reserved())):
                raise ValueError("Недопустимое имя файла или папки.")
            attributes = _attributes(str(part))
            if attributes == 0xFFFFFFFF:
                raise ctypes.WinError(ctypes.get_last_error())
            if attributes & _UNSAFE:
                raise ValueError("Ссылки, точки подключения и облачные файлы пропускаются.")
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & _UNSAFE:
            raise ValueError("Путь содержит ссылку или точку подключения.")
        valid = stat.S_ISREG(info.st_mode) if part == path and not directory else stat.S_ISDIR(info.st_mode)
        if not valid:
            raise ValueError("Необычный тип файла или папки.")
    return info


def _owned(handle):
    owner, descriptor = ctypes.c_void_p(), ctypes.c_void_p()
    # SE_FILE_OBJECT, OWNER_SECURITY_INFORMATION
    error = _owner(handle, 1, 1, ctypes.byref(owner), None, None, None, ctypes.byref(descriptor))
    if error:
        raise ctypes.WinError(error)
    try:
        # TOKEN_USER begins with a SID pointer. -4 is GetCurrentProcessToken()
        # on Windows 10 and 11. Never infer ownership from a profile folder name.
        data, needed = ctypes.create_string_buffer(1024), wt.DWORD()
        if not _token(-4, 1, data, len(data), ctypes.byref(needed)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not owner.value or not _equal(owner, ctypes.c_void_p.from_buffer(data)):
            raise ValueError("Файл принадлежит другой учётной записи.")
    finally:
        _free(descriptor)


def _ns(value):
    return (((value.dwHighDateTime << 32) | value.dwLowDateTime) - 116444736000000000) * 100


def check_handle(handle: int, path: Path) -> FileStamp:
    """Verify the opened object itself, including owner and the complete stream list."""
    if not WINDOWS:
        raise OSError("Для работы с файлами нужна Windows.")
    info = _FileInfo()
    if not _info(handle, ctypes.byref(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    if info.attributes & _SPECIAL or info.links != 1 or not (info.index_high or info.index_low):
        raise ValueError("Особый файл или несколько жёстких ссылок.")
    name = ctypes.create_unicode_buffer(32768)
    length = _final_name(handle, name, len(name), 0)
    if not 0 < length < len(name) or name.value.removeprefix("\\\\?\\") != str(path):
        raise ValueError("Фактический путь не совпадает с выбранным.")
    _owned(handle)
    # FileStreamInfo. A larger response or a nonzero next offset means there
    # may be additional streams. Fail closed even when enumeration is unsupported.
    streams = ctypes.create_string_buffer(128)
    if not _info_ex(handle, 7, streams, len(streams)):
        raise ctypes.WinError(ctypes.get_last_error())
    default = "::$DATA".encode("utf-16-le")
    if (int.from_bytes(streams[:4], "little") != 0
            or int.from_bytes(streams[4:8], "little") != len(default)
            or streams[24:24+len(default)] != default):
        raise ValueError("Дополнительные потоки данных. Файл пропущен.")
    # FileBasicInfo exposes NTFS ChangeTime, including edits with preserved mtime.
    basic = (ctypes.c_longlong * 5)()
    if not _info_ex(handle, 0, basic, ctypes.sizeof(basic)):
        raise ctypes.WinError(ctypes.get_last_error())
    return FileStamp((info.size_high << 32) | info.size_low, _ns(info.modified), _ns(info.created),
                     info.volume, (info.index_high << 32) | info.index_low,
                     (basic[3] - 116444736000000000) * 100)


class _ExclusiveFile:
    def __init__(self, path, handle, stamp):
        self.path, self.handle, self.stamp = path, handle, stamp

    def read(self, n):
        if not self.handle or not 0 < n <= 16 << 20:
            raise ValueError("Неверный размер блока или файл уже закрыт.")
        buffer, count = ctypes.create_string_buffer(n), wt.DWORD()
        if not _read(self.handle, buffer, n, ctypes.byref(count), None):
            raise ctypes.WinError(ctypes.get_last_error())
        return buffer[:count.value]

    def remove_verified(self):
        if not WINDOWS or not self.handle or self.stamp != check_handle(self.handle, self.path):
            raise ValueError("Файл изменился. Повтори анализ.")
        # FileDispositionInfo on the same exclusive handle. No path-based unlink.
        flag = ctypes.c_ubyte(1)
        if not _set_info(self.handle, 4, ctypes.byref(flag), ctypes.sizeof(flag)):
            raise ctypes.WinError(ctypes.get_last_error())


@contextmanager
def _opened(path: Path, stamp: FileStamp | None = None):
    if not WINDOWS:
        raise OSError("Изменения файлов доступны только в Windows.")
    check_path(path, directory=False)
    # GENERIC_READ | DELETE, no sharing, OPEN_EXISTING, OPEN_REPARSE_POINT | OPEN_NO_RECALL.
    handle = _open(str(path), 0x80010000, 0, None, 3, 0x00300000, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    source = None
    try:
        actual = check_handle(handle, path)
        if stamp is not None and actual != stamp:
            raise ValueError("Файл изменился после анализа. Повтори проверку.")
        source = _ExclusiveFile(path, handle, actual)
        yield source
    finally:
        if source:
            source.handle = None
        _close(handle)


def exclusive_file(path: Path, stamp: FileStamp):
    """Return a context manager for a file which was already inspected."""
    if not isinstance(stamp, FileStamp):
        raise ValueError("Сначала выполни анализ файла.")
    return _opened(path, stamp)


def _check_scratch_header(source):
    # Executables, MSI/compound documents, cabinet files and zipped packages can
    # have a bare random .tmp name while being staged by an installer.
    prefix = source.read(8)
    if len(prefix) != min(8, source.stamp.size) or prefix.startswith(
            (b"MZ", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", b"MSCF", b"PK\x03\x04")):
        raise ValueError("Не удалось подтвердить, что это временный файл. Удаление пропущено.")


def snapshot(path: Path, *, temporary=False) -> FileStamp:
    if WINDOWS:
        with _opened(path) as source:
            if temporary:
                _check_scratch_header(source)
            return source.stamp
    info = check_path(path, directory=False)
    if info.st_nlink != 1:
        raise ValueError("Несколько жёстких ссылок.")
    return FileStamp(info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_dev, info.st_ino)


def _known_folder(csidl):
    # No creation, no reading or expansion of the process's TEMP/TMP variables.
    folder = ctypes.create_unicode_buffer(260)
    if _folder(None, csidl | 0x4000, None, 0, folder) != 0 or not folder.value:  # DONT_VERIFY
        raise OSError("Не удалось определить системную папку Windows.")
    return Path(folder.value)


def _roots(config):
    if not WINDOWS:
        return {}
    drive = system_drive()
    profile, local = _known_folder(0x28), _known_folder(0x1C)
    roots = {}
    if profile.parent == Path(drive + "/Users") and local == profile / "AppData" / "Local":
        roots[local / "Temp"] = "Временные файлы пользователя"

    # A configured path alone is not proof that the directory is an ISH scratch
    # folder. Require an exact match to the running application's container.
    container = Path(str(config.get("install_root_dir") or ""))
    scratch = container / "Temp"
    if (container.drive.upper() != drive or not container.is_absolute()
            or container.parent == container or ".." in container.parts
            or container != Path(os.environ.get("MOYA_CONTAINER_ROOT", ""))
            or scratch != Path(os.environ.get("MOYA_TEMP_ROOT", ""))):
        return roots
    if (container.parts[1].casefold() in {
        "windows", "program files", "program files (x86)", "programdata",
        "system volume information", "$recycle.bin", "recovery",
    } or (container.parts[1].casefold() == "users" and profile not in container.parents)):
        return roots
    try:
        # Windows and Program Files may have non-default physical locations.
        if any(scratch.is_relative_to(_known_folder(code)) for code in (0x24, 0x26, 0x23)):
            return roots
    except OSError:
        return roots
    roots.setdefault(scratch, "Временные файлы ИШ")
    return roots


def _allowed_name(path):
    name = path.name.casefold()
    return (path.suffix.casefold() in (".tmp", ".temp")
            and not name.startswith((".", "~"))
            and not any(part in name for part in ("setup", "install", "update", "msi", "cache", "restore",
                                                  "backup", "recovery", "download", "crdownload", ".part.",
                                                  ".exe.", ".dll.", ".msix.", ".zip.", ".msu.", ".cab.")))


def _old(stamp, now):
    # Include the time of creation and the metadata change time, not just
    # LastWriteTime inherited from a recently copied/downloaded file.
    return max(stamp.ctime_ns, stamp.mtime_ns, stamp.changed_ns) <= now - MIN_AGE_NS


def scan(scan, config):
    """Do not descend into app workspaces, installer trees, caches or profiles."""
    try:
        roots = _roots(config)
    except OSError:
        scan.warn("Не удалось определить папки временных файлов Windows.")
        return
    now = time.time_ns()
    for root, label in roots.items():
        if scan.cancelled():
            return
        try:
            check_path(root)
            with os.scandir(root) as files:
                for entry in files:
                    path = root / entry.name
                    if not scan.visit(path):
                        return
                    if not _allowed_name(path):
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                        if (not stat.S_ISREG(info.st_mode) or info.st_mtime_ns > now - MIN_AGE_NS
                                or getattr(info, "st_file_attributes", 0) & _SPECIAL):
                            continue
                        stamp = snapshot(path, temporary=True)
                        if not _old(stamp, now):
                            continue
                        date = datetime.fromtimestamp(stamp.mtime_ns / 10**9)
                    except (OSError, ValueError, OverflowError):
                        scan.skip()
                        continue
                    if not scan.add(Candidate("temp", path.name, path, stamp.size,
                                              f"{label} · изменён {date:%d.%m.%Y} · удаление без корзины", stamp)):
                        return
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            scan.skip()
            scan.warn(f"{label} · папка недоступна или содержит ссылку.")


def remove(item, config):
    """Only the exact selected file may be deleted. No wildcard, path or directory API."""
    if not isinstance(item, Candidate):
        raise ValueError("Выбери файл из результатов анализа.")
    path = item.path
    if (item.kind != "temp" or not isinstance(path, Path) or path.name != item.name
            or not isinstance(item.stamp, FileStamp) or item.stamp.size != item.size
            or not _allowed_name(path) or path.parent not in _roots(config)):
        raise ValueError("Разрешена очистка только проверенных временных файлов. Повтори анализ.")
    with exclusive_file(path, item.stamp) as source:
        if not _old(source.stamp, time.time_ns()):
            raise ValueError("Файл использовался недавно. Удаление пропущено.")
        _check_scratch_header(source)
        source.remove_verified()
