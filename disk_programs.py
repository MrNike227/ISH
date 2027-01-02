"""Read-only Windows inventory. Registry strings never become commands or filesystem probes."""
from __future__ import annotations

import os
import re
from pathlib import Path, PureWindowsPath

from disk_inventory import Candidate


_WINDOWS = os.name == "nt"
_UNINSTALL = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
_PACKAGES = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
_LIMIT = 4096  # per registry view, even when most entries have no location
_INVALID = re.compile(r"[\x00-\x1f\x7f<>\u202a-\u202e\u2066-\u2069]")
_PACKAGE = re.compile(r"([\w.-]+)_(?:\d+\.){3}\d+_(?:x64|x86|arm64|arm|neutral)__[a-z0-9]{13}", re.I | re.ASCII)
_COMPONENT = re.compile(
    r"\b(?:KB\d{5,}|redistributable|runtime|driver|драйвер|hotfix|security update)\b"
    r"|^Microsoft\.(?:VCLibs|NET\.Native|UI\.Xaml|WindowsAppRuntime|WinUI|Services\.Store\.Engagement)",
    re.I,
)

_CLASSIC = (
    "Обычная программа. Перенос не подтверждён. Проверьте настройки программы и инструкцию издателя. "
    "Если установщик поддерживает другой диск, сохраните данные и лицензию перед переустановкой. "
    "Не переносите папку программы вручную."
)
_STORE = (
    "Пакет MSIX или AppX. Откройте список приложений Windows и найдите этот пакет. "
    "Используйте «Переместить», только если кнопка доступна. Возможность переноса определяет Windows. "
    "Не меняйте содержимое WindowsApps вручную."
)
_STEAM = (
    "Игра Steam. В Steam откройте «Настройки → Хранилище», добавьте библиотеку на другом диске "
    "и выберите игру. Используйте «Переместить», если эта команда доступна. "
    "Предварительно сохраните резервную копию локальных сохранений."
)


def _path(raw, drive):
    if not isinstance(raw, str) or not raw or len(raw) > 1024 or _INVALID.search(raw):
        return None
    # PureWindowsPath does not touch UNC paths, icons, missing folders or junctions.
    location = PureWindowsPath(raw)
    if (not location.is_absolute() or location.drive.casefold() != drive.casefold()
            or len(location.parts) < 2 or location.parts[1].casefold() in {"windows", "programdata"}):
        return None
    for part in location.parts[1:]:
        if part.rstrip(" .") != part or re.search(r'[:"*?|%]', part):
            return None
    return location


def _text(reg, key, field):
    try:
        value, kind = reg.QueryValueEx(key, field)
    except OSError:
        return ""
    if kind not in (reg.REG_SZ, reg.REG_EXPAND_SZ) or not isinstance(value, str) or _INVALID.search(value):
        return ""
    return value.strip()


def _number(reg, key, field):
    try:
        value, kind = reg.QueryValueEx(key, field)
    except OSError:
        return 0
    return value if kind == reg.REG_DWORD and type(value) is int and value > 0 else 0


def _installed(reg, key, identifier, drive, packaged):
    if _number(reg, key, "SystemComponent"):
        return None
    name = _text(reg, key, "DisplayName")
    size = None
    action = "apps"
    if packaged:
        # Resource packs are not stand-alone programs. Never assume a Store
        # package is movable merely because it has a WindowsApps directory.
        package = _PACKAGE.fullmatch(identifier)
        if not package or _COMPONENT.search(package[1]):
            return None
        if any(_number(reg, key, flag) for flag in ("IsFramework", "IsResourcePackage", "NonRemovable")):
            return None
        path = _path(_text(reg, key, "PackageRootFolder"), drive)
        if not path or path.name.casefold() != identifier.casefold() or path.parent.name.casefold() != "windowsapps":
            return None
        if not name or name.startswith("@") or name.casefold().startswith("ms-resource:"):
            name = package[1]
        detail = _STORE
    else:
        if not name or _COMPONENT.search(name) or _text(reg, key, "ParentKeyName"):
            return None
        if _text(reg, key, "ReleaseType").casefold() in {"hotfix", "update", "security update", "update rollup"}:
            return None
        path = _path(_text(reg, key, "InstallLocation"), drive)
        if not path or any(part.casefold() in {"windowsapps", "common files"} for part in path.parts):
            return None
        if re.fullmatch(r"Steam App [0-9]+", identifier, re.I):
            if tuple(part.casefold() for part in path.parts[-3:-1]) != ("steamapps", "common"):
                return None
            detail, action = _STEAM, "steam"
        else:
            detail = _CLASSIC
        # EstimatedSize in the uninstall registry is in KiB. Zero and unknown
        # sentinel values must never appear as guaranteed space savings.
        kib = _number(reg, key, "EstimatedSize")
        if 0 < kib < 0xFFFFFFFF:
            size = kib * 1024
    if not name or len(name) > 200:
        return None
    estimate = ("Размер оценён установщиком. Фактически освободившееся место может отличаться."
                if size is not None else "Размер не указан.")
    return Candidate(kind="program", name=name, path=Path(str(path)), size=size,
                     detail=detail + " " + estimate, action=action)


def _scan_registry(scan, reg):
    seen = set()
    views = [
        (hive, _UNINSTALL, view)
        for hive in (reg.HKEY_CURRENT_USER, reg.HKEY_LOCAL_MACHINE)
        for view in (reg.KEY_WOW64_64KEY, reg.KEY_WOW64_32KEY)
    ]
    views.append((reg.HKEY_CURRENT_USER, _PACKAGES, reg.KEY_WOW64_64KEY))
    for hive, branch, view in views:
        if scan.cancelled():
            return
        try:
            with reg.OpenKey(hive, branch, 0, reg.KEY_READ | view) as parent:
                count = reg.QueryInfoKey(parent)[0]
                if count > _LIMIT:
                    scan.warn("Список приложений ограничен. Часть записей реестра пропущена.")
                for i in range(min(count, _LIMIT)):
                    if scan.cancelled():
                        return
                    try:
                        identifier = reg.EnumKey(parent, i)
                        with reg.OpenKey(parent, identifier, 0, reg.KEY_READ | view) as key:
                            entry = _installed(reg, key, identifier, scan.drive, branch == _PACKAGES)
                    except OSError:
                        scan.skip()
                        continue
                    if not entry:
                        continue
                    signature = (entry.name.casefold(), str(entry.path).casefold())
                    if signature not in seen:
                        seen.add(signature)
                        if not scan.visit(entry.path) or not scan.add(entry):
                            return
        except FileNotFoundError:
            continue
        except OSError:
            scan.warn("Часть списка приложений Windows недоступна для чтения.")


def scan(scan, config):
    """Report known installation locations for this user and machine without elevation."""
    if not _WINDOWS:
        return
    import winreg
    _scan_registry(scan, winreg)
