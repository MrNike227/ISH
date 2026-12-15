# -*- coding: utf-8 -*-
"""Windows updater helpers.

A separate PowerShell process performs the EXE replacement after the GUI exits.
The helper is written under the selected installation container's Temp directory,
so the running EXE is never asked to replace itself while it is locked by Windows.
"""
from __future__ import annotations

# Standard library
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any

from temporary_storage import get_temp_directory


WINDOWS_GENERATED_METADATA_FILES = frozenset({"desktop.ini", "thumbs.db", "ehthumbs.db"})
FILE_HASH_CHUNK_BYTES = 8 * 1024 * 1024
APPLICATION_DIRECTORY_NAMES = frozenset({"ish"})


def user_install_dir() -> Path:
    """Default per-user install directory (used only when the user has not chosen one)."""
    local = os.environ.get("LOCALAPPDATA")
    base = Path(local) if local else Path.home() / "AppData" / "Local"
    return base / "Programs" / "ISH"


def resolve_install_dir(configured: str | Path | None = None, running_exe: str | Path | None = None) -> Path:
    """Resolve the persistent install folder.

    Priority: explicitly saved folder, current frozen EXE folder, then per-user default.
    The folder is deliberately independent from APPDATA, which is reserved for user data.
    """
    if configured:
        value = os.path.expandvars(str(configured).strip())
        if value:
            return Path(value).expanduser().resolve()
    if running_exe:
        exe = Path(running_exe).expanduser().resolve()
        if exe.suffix.lower() == ".exe" and exe.parent.name.casefold() != "update_staging":
            return exe.parent
    return user_install_dir().resolve()


def ensure_install_dir_writable(directory: str | Path) -> Path:
    """Create and verify a selected installation directory before staging an install."""
    path = Path(directory).expanduser().resolve()
    if path == Path(path.anchor):
        raise ValueError(r"Нельзя устанавливать приложение непосредственно в корень диска. Выбери отдельную папку, например C:\ISH.")
    path.mkdir(parents=True, exist_ok=True)
    probe = path / f".moya_write_test_{os.getpid()}"
    try:
        probe.write_text("ok", encoding="ascii")
    finally:
        probe.unlink(missing_ok=True)
    return path


def install_from_source(staged_path: str | Path, install_dir: str | Path | None = None) -> Path:
    """Install the downloaded standalone EXE when the app was run from source."""
    staged = Path(staged_path).resolve()
    if not staged.is_file() or staged.suffix.lower() != ".exe":
        raise FileNotFoundError(f"Проверенный EXE не найден: {staged}")

    destination_dir = Path(install_dir) if install_dir else user_install_dir()
    destination_dir.mkdir(parents=True, exist_ok=True)
    target = destination_dir / "ISH.exe"
    temporary = destination_dir / "ISH.new.exe"

    # Copy to the destination volume first, then atomically rename into place.
    shutil.copy2(staged, temporary)
    if temporary.stat().st_size != staged.stat().st_size:
        temporary.unlink(missing_ok=True)
        raise IOError("Скопированный EXE имеет неверный размер.")
    os.replace(temporary, target)
    return target


def sha256_file(path: str | Path) -> str:
    """Calculate SHA-256 without loading the whole EXE into RAM."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(FILE_HASH_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _looks_like_ish_executable(filename: str) -> bool:
    """Recognize current ISH and updater EXE names case-insensitively."""
    name = filename.casefold()
    exact_names = {
        "ish.exe", "ish_update.exe",
        "ish.previous.exe", "ish.rollback.exe", "ish.installing.exe",
    }
    return name in exact_names or (name.startswith("ish_") and name.endswith(".exe"))


def _is_reparse_point(path: Path) -> bool:
    """Detect symlinks and Windows junction/reparse points without following them."""
    try:
        info = path.lstat()
    except OSError:
        return True
    return path.is_symlink() or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _is_complete_application_directory(executable: Path) -> bool:
    """Return true only for a recognizable self-contained onedir installation."""
    directory = executable.parent
    if _is_reparse_point(directory):
        return False
    manifest_path = directory / "build_manifest.json"
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            entrypoint = str(manifest.get("entrypoint", "")).casefold()
            return entrypoint == executable.name.casefold() and isinstance(manifest.get("files"), list)
        except (OSError, ValueError, AttributeError):
            return False
    internal = directory / "_internal"
    return (
        executable.name.casefold() == "ish.exe"
        and internal.is_dir()
        and (internal / "python311.dll").is_file()
    )


def _directory_contains_reparse_points(directory: Path) -> bool:
    for current, dirnames, filenames in os.walk(directory, topdown=True, followlinks=False):
        root = Path(current)
        for name in [*dirnames, *filenames]:
            if _is_reparse_point(root / name):
                return True
    return False


def _version_hint_from_path(path: Path) -> str:
    candidates = [path.stem, *reversed(path.parts[:-1])]
    for value in candidates:
        match = re.search(r"(?<!\d)v?(\d+\.\d+(?:\.\d+){0,2})(?!\d)", value, re.IGNORECASE)
        if match:
            return match.group(1)
    return "Не определена"


def scan_application_copies(
    configured_install_dir: str | Path | None = None,
    current_exe: str | Path | None = None,
    data_dir: str | Path | None = None,
    *,
    local_app_data: str | Path | None = None,
    roaming_app_data: str | Path | None = None,
    user_home: str | Path | None = None,
) -> list[dict[str, str | int | bool]]:
    """Find duplicate ISH installations in bounded known locations.

    It does not crawl entire drives and recognizes only current ISH executable names.
    """
    home = Path(user_home or Path.home()).expanduser()
    local = Path(local_app_data or os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
    roaming = Path(roaming_app_data or os.environ.get("APPDATA", home / "AppData" / "Roaming"))
    running = Path(current_exe).expanduser().resolve() if current_exe else None
    roots: list[tuple[Path, int]] = []

    def add_root(path: Path, depth: int) -> None:
        roots.append((path, depth))

    configured = Path(configured_install_dir).expanduser() if configured_install_dir else None
    if configured:
        add_root(configured, 3)
    if running:
        add_root(running.parent, 2)

    # Look for exact ISH-named sibling folders without crawling entire drives.
    anchors: list[Path] = []
    for value in (configured, running.parent if running else None):
        if value:
            anchors.extend((value, value.parent, value.parent.parent))
    seen_anchors: set[str] = set()
    for anchor in anchors:
        try:
            resolved_anchor = anchor.resolve()
            anchor_key = os.path.normcase(str(resolved_anchor))
            if anchor_key in seen_anchors:
                continue
            seen_anchors.add(anchor_key)
            for name in APPLICATION_DIRECTORY_NAMES:
                candidate = resolved_anchor / name
                add_root(candidate, 4)
            try:
                for sibling in resolved_anchor.iterdir():
                    sibling_name = sibling.name.casefold()
                    if (
                        sibling_name.startswith(("app.previous.", "ish.previous."))
                        and sibling.is_dir()
                        and not _is_reparse_point(sibling)
                    ):
                        add_root(sibling, 4)
            except OSError:
                pass
        except (OSError, RuntimeError):
            continue

    roots.extend([
        (local / "Programs", 5),
        (local / "ISH", 4),
        (roaming / "ISH", 4),
        (roaming / "ISH" / "update_staging", 3),
        (home / "ISH", 4),
        (home / "Desktop", 3),
        (home / "Downloads", 3),
    ])
    if data_dir:
        roots.append((Path(data_dir).expanduser() / "update_staging", 3))
    for environment_key in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(environment_key)
        if base:
            roots.extend((Path(base) / name, 4) for name in APPLICATION_DIRECTORY_NAMES)

    found: dict[str, dict[str, str | int | bool]] = {}
    scanned_roots: set[str] = set()
    prune_names = {
        "$recycle.bin", "windows", "system volume information", "node_modules",
        ".git", "__pycache__", "temp", "tmp",
    }
    for raw_root, max_depth in roots:
        try:
            if not raw_root.is_dir() or _is_reparse_point(raw_root):
                continue
            root = raw_root.resolve()
            root_key = os.path.normcase(str(root))
            if root_key in scanned_roots:
                continue
            scanned_roots.add(root_key)
        except (OSError, RuntimeError):
            continue
        for directory, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
            current_dir = Path(directory)
            try:
                depth = len(current_dir.relative_to(root).parts)
            except ValueError:
                depth = max_depth + 1
            safe_dirs = []
            for name in dirnames:
                candidate_dir = current_dir / name
                if name.casefold() in prune_names or depth >= max_depth or _is_reparse_point(candidate_dir):
                    continue
                safe_dirs.append(name)
            dirnames[:] = safe_dirs
            for filename in filenames:
                if not _looks_like_ish_executable(filename):
                    continue
                candidate = current_dir / filename
                try:
                    if _is_reparse_point(candidate):
                        continue
                    resolved = candidate.resolve(strict=True)
                    if not resolved.is_file() or (running and resolved == running):
                        continue
                    stat_result = resolved.stat()
                    key = os.path.normcase(str(resolved))
                    if any(part.casefold() == "update_staging" for part in resolved.parts):
                        category = "Временный файл обновления"
                    elif _is_complete_application_directory(resolved):
                        category = "Папка старой установки"
                    elif "programs" in {part.casefold() for part in resolved.parts}:
                        category = "Копия в папке программ"
                    else:
                        category = "Отдельная копия"
                    found[key] = {
                        "path": str(resolved),
                        "version": _version_hint_from_path(resolved),
                        "category": category,
                        "size": int(stat_result.st_size),
                        "modified": _dt.datetime.fromtimestamp(stat_result.st_mtime).strftime("%d.%m.%Y %H:%M"),
                        "is_current": False,
                    }
                except (OSError, RuntimeError):
                    continue
    return sorted(found.values(), key=lambda item: str(item["path"]).casefold())


def delete_application_copy(path: str | Path, current_exe: str | Path | None = None) -> None:
    """Delete an obsolete app copy, including its onedir folder when verified safe."""
    raw_target = Path(path).expanduser()
    if _is_reparse_point(raw_target) or _is_reparse_point(raw_target.parent):
        raise ValueError("Нельзя удалять файл или папку через ссылку/reparse point.")
    target = raw_target.resolve(strict=True)
    if not target.is_file() or not _looks_like_ish_executable(target.name):
        raise ValueError("Выбранный файл не распознан как исполняемый файл ISH.")
    running = Path(current_exe).expanduser().resolve() if current_exe else None
    if running and target == running:
        raise ValueError("Нельзя удалить приложение, которое сейчас запущено.")

    app_directory = target.parent
    running_inside_directory = bool(
        running and (running == app_directory or app_directory in running.parents)
    )
    if _is_complete_application_directory(target) and not running_inside_directory:
        if _directory_contains_reparse_points(app_directory):
            raise ValueError("В старой папке приложения есть ссылки/reparse points. Автоматическое удаление отменено.")
        shutil.rmtree(app_directory)
        if app_directory.exists():
            raise OSError("Папка старой версии осталась после удаления.")
        return

    target.unlink()
    # Legacy one-file folders are removed only when the executable was their
    # last item; any unrelated files are intentionally preserved.
    if app_directory.name.casefold() in APPLICATION_DIRECTORY_NAMES:
        try:
            app_directory.rmdir()
        except OSError:
            pass


def cleanup_old_application_copies(
    configured_install_dir: str | Path | None = None,
    current_exe: str | Path | None = None,
    data_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Automatically remove detected old installations after a verified update."""
    copies = scan_application_copies(
        configured_install_dir=configured_install_dir,
        current_exe=current_exe,
        data_dir=data_dir,
    )
    deleted = 0
    errors: list[str] = []
    for item in copies:
        path = Path(str(item.get("path", "")))
        if item.get("category") == "Временный файл обновления" or "_update" in path.stem.casefold():
            continue
        try:
            delete_application_copy(path, current_exe=current_exe)
            deleted += 1
        except Exception as exc:
            errors.append(f"{path}: {exc}")
    return {"found": len(copies), "deleted": deleted, "errors": errors}

def validate_app_directory(app_dir: str | Path, expected_version: str | None = None) -> dict[str, Any]:
    """Verify every manifest file and reject unexpected files except Windows shell caches."""
    root = Path(app_dir).resolve()
    try:
        manifest = json.loads((root / "build_manifest.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Манифест сборки отсутствует или повреждён: {exc}") from exc
    version = str(manifest.get("version", "")).strip()
    if not version or (expected_version and version != expected_version.lstrip("v")):
        raise RuntimeError(f"Версия папки не совпадает с ожидаемой: {version or 'не указана'}.")
    if manifest.get("entrypoint") != "ISH.exe":
        raise RuntimeError("Неверная точка входа в манифесте.")
    files = manifest.get("files")
    if not isinstance(files, list) or not files or len(files) > 20000:
        raise RuntimeError("Манифест содержит неверный список файлов.")

    seen: set[str] = set()
    exe_hash = ""
    for item in files:
        if not isinstance(item, dict):
            raise RuntimeError("Повреждена запись файла в манифесте.")
        relative = PurePosixPath(str(item.get("path", "")).replace("\\", "/"))
        if relative.is_absolute() or not relative.parts or any(
            part in {"", ".", ".."} or ":" in part for part in relative.parts
        ):
            raise RuntimeError("Манифест содержит небезопасный путь.")
        key = relative.as_posix().casefold()
        if key in seen:
            raise RuntimeError(f"Повторяющийся файл в манифесте: {relative}.")
        seen.add(key)
        path = root.joinpath(*relative.parts).resolve()
        if root not in path.parents or not path.is_file():
            raise RuntimeError(f"Файл отсутствует или выходит за пределы папки: {relative}.")
        if path.stat().st_size != int(item.get("size", -1)):
            raise RuntimeError(f"Размер файла не совпадает: {relative}.")
        expected = str(item.get("sha256", "")).lower()
        actual_hash = sha256_file(path).lower()
        if len(expected) != 64 or actual_hash != expected:
            raise RuntimeError(f"SHA-256 не совпадает: {relative}.")
        if key == "ish.exe":
            exe_hash = actual_hash

    actual_files: set[str] = set()
    for path in root.rglob("*"):
        if path.is_symlink():
            raise RuntimeError(f"Символическая ссылка запрещена в пакете: {path.relative_to(root)}.")
        if not path.is_file():
            continue
        relative_name = path.relative_to(root).as_posix()
        if relative_name.casefold() == "build_manifest.json":
            continue
        key = relative_name.casefold()
        # Explorer may create these harmless cache/customization files after
        # extraction or first folder access. They are not app payload files.
        if key not in seen and path.name.casefold() in WINDOWS_GENERATED_METADATA_FILES:
            continue
        actual_files.add(key)

    if actual_files != seen:
        missing = sorted(seen - actual_files)
        extra = sorted(actual_files - seen)
        details = []
        if missing:
            details.append("отсутствуют: " + ", ".join(missing[:8]))
        if extra:
            details.append("лишние: " + ", ".join(extra[:8]))
        raise RuntimeError("Состав папки не совпадает с манифестом (" + "; ".join(details) + ").")

    if not exe_hash or exe_hash != str(manifest.get("exe_sha256", "")).lower():
        raise RuntimeError("Главный EXE не прошёл проверку SHA-256.")
    for name in ("python311.dll", "vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll"):
        if not (root / "_internal" / name).is_file():
            raise RuntimeError(f"В папке отсутствует _internal/{name}.")
    return manifest


def _directory_updater_script() -> str:
    """PowerShell 5.1 transaction for folder replacement with backup and rollback."""
    return r'''param(
        [Parameter(Mandatory=$true)][string]$StagedDir,
        [Parameter(Mandatory=$true)][string]$TargetDir,
        [Parameter(Mandatory=$true)][int]$ParentPid,
        [Parameter(Mandatory=$true)][string]$ExpectedVersion,
        [Parameter(Mandatory=$true)][string]$LogPath,
        [Parameter(Mandatory=$true)][string]$ReceiptPath
    )
    $ErrorActionPreference = 'Stop'
    $StagedDir = [IO.Path]::GetFullPath($StagedDir)
    $TargetDir = [IO.Path]::GetFullPath($TargetDir)
    $Parent = Split-Path -Parent $TargetDir
    $Name = Split-Path -Leaf $TargetDir
    # Keep TargetDir itself in place. Some Windows processes (Explorer,
    # antivirus/indexers or shell handles) can hold a directory open and make
    # renaming the whole installation folder fail with "folder is in use".
    $AttemptId = [guid]::NewGuid().ToString('N')
    $BackupDir = Join-Path $Parent ($Name + '.previous.' + (Get-Date -Format 'yyyyMMddHHmmssfff') + '.' + $AttemptId)
    $TargetChanged = $false
    $BackupReady = $false
    $HadPrevious = $false
    $PreviousExeHash = ''
    $NewProcess = $null
    $ExeHash = ''

    function Log([string]$Message) {
        try {
            Add-Content -LiteralPath $LogPath -Value ("{0}  {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message) -Encoding UTF8
        } catch {}
    }

    # Keep Windows Forms responsive while the installer hashes/copies files.
    # Only the STA thread touches controls. A UI failure must never abort a copy.
    $status = [hashtable]::Synchronized(@{
        Stage = 'Ждём закрытия ISH…'; Version = $ExpectedVersion; Done = $false
    })
    $drawWindow = {
        param($state)
        $ErrorActionPreference = 'Stop'
        Add-Type -AssemblyName System.Windows.Forms, System.Drawing
        [System.Windows.Forms.Application]::EnableVisualStyles()
        $form = [System.Windows.Forms.Form]::new()
        $timer = [System.Windows.Forms.Timer]::new()
        try {
            $form.Text = "Обновление ISH $($state.Version)"
            $form.StartPosition = 'CenterScreen'
            $form.FormBorderStyle = 'FixedDialog'
            $form.ControlBox = $false
            $form.AutoSize = $true
            $form.AutoSizeMode = 'GrowAndShrink'
            $form.Padding = [System.Windows.Forms.Padding]::new(20)
            $panel = [System.Windows.Forms.FlowLayoutPanel]::new()
            $panel.FlowDirection = 'TopDown'
            $panel.WrapContents = $false
            $panel.AutoSize = $true
            $panel.AutoSizeMode = 'GrowAndShrink'
            $label = [System.Windows.Forms.Label]::new()
            $label.AutoSize = $true
            $label.Font = [System.Drawing.Font]::new('Segoe UI', 12)
            $label.Text = $state.Stage
            $bar = [System.Windows.Forms.ProgressBar]::new()
            $bar.Width = 385
            $bar.Style = 'Marquee'
            $bar.Margin = [System.Windows.Forms.Padding]::new(3, 14, 3, 12)
            $hint = [System.Windows.Forms.Label]::new()
            $hint.AutoSize = $true
            $hint.Text = 'Не выключайте компьютер до завершения обновления.'
            $panel.Controls.AddRange(@($label, $bar, $hint))
            $form.Controls.Add($panel)
            $timer.Interval = 150
            $timer.Add_Tick({
                if ($state.Done) { $form.Close() }
                else { $label.Text = $state.Stage }
            })
            $form.Add_Shown({ $state.Shown = $true })
            $timer.Start()
            if (-not $state.Done) { [void]$form.ShowDialog() }
        } finally {
            $timer.Dispose()
            $form.Dispose()
        }
    }
    try {
        $uiThread = [runspacefactory]::CreateRunspace()
        $uiThread.ApartmentState = 'STA'
        $uiThread.ThreadOptions = 'ReuseThread'
        $uiThread.Open()
        $ui = [powershell]::Create()
        $ui.Runspace = $uiThread
        [void]$ui.AddScript($drawWindow.ToString()).AddArgument($status)
        $uiTask = $ui.BeginInvoke()
    } catch { Log "Не удалось показать окно установки: $($_.Exception.Message)" }

    # Some Windows PowerShell installations cannot load Get-FileHash.
    # Stream each file directly through .NET, including empty files.
    function FileSha256([string]$FilePath) {
        $hasher = [Security.Cryptography.SHA256]::Create()
        try {
            $inputFile = [IO.File]::OpenRead($FilePath)
            try {
                return [BitConverter]::ToString($hasher.ComputeHash($inputFile)).Replace('-', '').ToLowerInvariant()
            } finally { $inputFile.Dispose() }
        } finally { $hasher.Dispose() }
    }

    function VerifyFolder([string]$Folder) {
        $manifestPath = Join-Path $Folder 'build_manifest.json'
        if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) { throw 'Не найден build_manifest.json.' }
        $manifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ([string]$manifest.version -ne $ExpectedVersion) { throw "Ожидалась версия $ExpectedVersion, получена $($manifest.version)." }
        if ([string]$manifest.entrypoint -ne 'ISH.exe') { throw 'Неверная точка входа.' }
        $items = @($manifest.files)
        if ($items.Count -lt 1 -or $items.Count -gt 20000) { throw 'Неверное число файлов в манифесте.' }

        $base = [IO.Path]::GetFullPath($Folder).TrimEnd('\') + '\'
        $manifestFullPath = [IO.Path]::GetFullPath($manifestPath)
        $expectedPaths = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
        foreach ($item in $items) {
            $relative = ([string]$item.path).Replace('/', '\')
            if ([string]::IsNullOrWhiteSpace($relative) -or [IO.Path]::IsPathRooted($relative) -or $relative -match '(^|\\)\.\.(\\|$)|:') {
                throw "Небезопасный путь в манифесте: $relative"
            }
            $path = [IO.Path]::GetFullPath((Join-Path $Folder $relative))
            if (-not $path.StartsWith($base, [StringComparison]::OrdinalIgnoreCase)) { throw "Путь вне пакета: $relative" }
            $key = $relative.Replace('\', '/')
            if (-not $expectedPaths.Add($key)) { throw "Повторяющийся путь в манифесте: $relative" }
        }

        # Enumerate the tree once. The previous implementation performed two
        # recursive scans and then re-hashed the entire installation three times.
        $treeItems = @(Get-ChildItem -LiteralPath $Folder -Force -Recurse -ErrorAction Stop)
        $actualPaths = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
        $reparsePoints = 0
        foreach ($entry in $treeItems) {
            if (($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
                $reparsePoints++
                continue
            }
            if ($entry.PSIsContainer) { continue }
            $fullPath = [IO.Path]::GetFullPath($entry.FullName)
            if ($fullPath -ieq $manifestFullPath) { continue }
            $relativePath = $entry.FullName.Substring($base.Length).Replace('\', '/')
            [void]$actualPaths.Add($relativePath)
        }
        if ($reparsePoints -gt 0) { throw "В папке приложения обнаружены символические ссылки/reparse points: $reparsePoints." }

        $missing = @()
        foreach ($expectedPath in $expectedPaths) {
            if (-not $actualPaths.Contains($expectedPath)) { $missing += $expectedPath }
        }
        $extra = @()
        $ignoredMetadata = @()
        foreach ($actualPath in $actualPaths) {
            if ($expectedPaths.Contains($actualPath)) { continue }
            $leaf = ($actualPath -split '/')[-1].ToLowerInvariant()
            if ($leaf -in @('desktop.ini', 'thumbs.db', 'ehthumbs.db')) {
                $ignoredMetadata += $actualPath
            } else {
                $extra += $actualPath
            }
        }
        if ($missing.Count -gt 0 -or $extra.Count -gt 0) {
            $details = @()
            if ($missing.Count -gt 0) { $details += "нет файлов ($($missing.Count)): $(($missing | Select-Object -First 6) -join ', ')" }
            if ($extra.Count -gt 0) { $details += "лишние файлы ($($extra.Count)): $(($extra | Select-Object -First 6) -join ', ')" }
            throw ("Фактический состав папки не совпадает с build_manifest.json: " + ($details -join '; '))
        }
        if ($ignoredMetadata.Count -gt 0) {
            Log "Пропущены служебные файлы Проводника Windows: $(($ignoredMetadata | Select-Object -First 5) -join ', ')"
        }

        $exeHash = ''
        foreach ($item in $items) {
            $relative = ([string]$item.path).Replace('/', '\')
            $path = [IO.Path]::GetFullPath((Join-Path $Folder $relative))
            if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "Отсутствует файл: $relative" }
            $file = Get-Item -LiteralPath $path -ErrorAction Stop
            if ([long]$file.Length -ne [long]$item.size) { throw "Размер не совпадает: $relative" }
            $expectedHash = ([string]$item.sha256).ToLowerInvariant()
            if ($expectedHash -notmatch '^[a-f0-9]{64}$') { throw "Неверная SHA-256 в манифесте: $relative" }
            $actualHash = FileSha256 $path
            if ($actualHash -ne $expectedHash) { throw "SHA-256 не совпадает: $relative" }
            if ($relative -ieq 'ISH.exe') { $exeHash = $actualHash }
        }
        if (-not $exeHash -or $exeHash -ne ([string]$manifest.exe_sha256).ToLowerInvariant()) {
            throw 'Главный EXE не прошёл проверку SHA-256 из манифеста.'
        }
        foreach ($dll in @('python311.dll','vcruntime140.dll','vcruntime140_1.dll','msvcp140.dll')) {
            if (-not (Test-Path -LiteralPath (Join-Path $Folder ('_internal\' + $dll)) -PathType Leaf)) { throw "Не найден _internal\$dll" }
        }
        return $exeHash
    }

    function CopyDirectoryContents([string]$Source, [string]$Destination, [string]$Purpose) {
        if (-not (Test-Path -LiteralPath $Source -PathType Container)) {
            throw ($Purpose + ': не найдена исходная папка ' + $Source)
        }
        New-Item -ItemType Directory -Force -Path $Destination | Out-Null
        $copy = Join-Path $env:SystemRoot 'System32\robocopy.exe'
        # Use more workers on modern multi-core PCs, while capping concurrency
        # to avoid overwhelming slower disks and lower-end Windows machines.
        $threads = [Math]::Max(8, [Math]::Min(32, [Environment]::ProcessorCount))
        & $copy $Source $Destination /E /COPY:DAT /DCOPY:DAT /R:2 /W:1 ("/MT:{0}" -f $threads) /XJ /NFL /NDL /NJH /NJS /NP | Out-Null
        $copyCode = $LASTEXITCODE
        if ($copyCode -gt 7) {
            throw ($Purpose + ': robocopy завершился с кодом ' + $copyCode + '.')
        }
        return $copyCode
    }

    function ClearDirectoryContents([string]$Folder) {
        New-Item -ItemType Directory -Force -Path $Folder | Out-Null
        $entries = @(Get-ChildItem -LiteralPath $Folder -Force -ErrorAction Stop)
        foreach ($entry in $entries) {
            $removed = $false
            for ($attempt = 0; $attempt -lt 8; $attempt++) {
                try {
                    Remove-Item -LiteralPath $entry.FullName -Recurse -Force -ErrorAction Stop
                    $removed = $true
                    break
                } catch {
                    if ($attempt -ge 7) { throw }
                    Start-Sleep -Milliseconds 400
                }
            }
            if (-not $removed -and (Test-Path -LiteralPath $entry.FullName)) {
                throw "Не удалось освободить файл или папку: $($entry.FullName)"
            }
        }
    }

    function VerifyBackupCopy([string]$Source, [string]$Backup) {
        $sourceBase = [IO.Path]::GetFullPath($Source).TrimEnd('\') + '\'
        $backupBase = [IO.Path]::GetFullPath($Backup).TrimEnd('\') + '\'
        $sourceFiles = @(Get-ChildItem -LiteralPath $Source -File -Force -Recurse -ErrorAction Stop)
        $backupFiles = @(Get-ChildItem -LiteralPath $Backup -File -Force -Recurse -ErrorAction Stop)
        if ($sourceFiles.Count -ne $backupFiles.Count) {
            throw 'Число файлов в резервной копии не совпадает с исходной установкой.'
        }
        $backupPaths = [System.Collections.Generic.Dictionary[string,string]]::new([System.StringComparer]::OrdinalIgnoreCase)
        foreach ($file in $backupFiles) {
            $relative = $file.FullName.Substring($backupBase.Length)
            $backupPaths[$relative] = $file.FullName
        }
        foreach ($file in $sourceFiles) {
            $relative = $file.FullName.Substring($sourceBase.Length)
            if (-not $backupPaths.ContainsKey($relative)) {
                throw "В резервной копии отсутствует файл: $relative"
            }
            $saved = Get-Item -LiteralPath $backupPaths[$relative] -ErrorAction Stop
            if ([long]$saved.Length -ne [long]$file.Length) {
                throw "Размер резервной копии не совпадает: $relative"
            }
            $sourceHash = FileSha256 $file.FullName
            $backupHash = FileSha256 $saved.FullName
            if ($sourceHash -ne $backupHash) {
                throw "SHA-256 резервной копии не совпадает: $relative"
            }
        }
    }

    function Rollback([string]$Reason) {
        Log "Откат: $Reason"
        if ($NewProcess -and -not $NewProcess.HasExited) {
            try {
                Stop-Process -Id $NewProcess.Id -Force -ErrorAction SilentlyContinue
                [void]$NewProcess.WaitForExit(15000)
            } catch {}
            try { $NewProcess.Refresh() } catch {}
        }
        if ($TargetChanged) {
            try {
                $status.Stage = 'Отменяем изменения…'
                ClearDirectoryContents $TargetDir
                if ($BackupReady -and (Test-Path -LiteralPath $BackupDir -PathType Container)) {
                    $status.Stage = 'Восстанавливаем предыдущую версию…'
                    [void](CopyDirectoryContents $BackupDir $TargetDir 'Восстановление резервной копии')
                    $restoredExe = Join-Path $TargetDir 'ISH.exe'
                    if (-not (Test-Path -LiteralPath $restoredExe -PathType Leaf)) {
                        throw 'После отката не найден прежний ISH.exe.'
                    }
                    $restoredHash = FileSha256 $restoredExe
                    if ($PreviousExeHash -and $restoredHash -ne $PreviousExeHash) {
                        throw 'SHA-256 прежнего EXE после отката не совпадает.'
                    }
                    Log "Резервная копия восстановлена внутри существующей папки: $TargetDir"
                    Remove-Item Env:MOYA_UPDATE_RECEIPT -ErrorAction SilentlyContinue
                    Remove-Item Env:MOYA_UPDATE_VERSION -ErrorAction SilentlyContinue
                    Remove-Item Env:MOYA_UPDATE_SHA256 -ErrorAction SilentlyContinue
                    Remove-Item Env:MOYA_UPDATE_TARGET -ErrorAction SilentlyContinue
                    Start-Process -FilePath $restoredExe -WorkingDirectory $TargetDir | Out-Null
                    Log 'Предыдущая версия восстановлена и запущена.'
                } else {
                    Log 'Предыдущей установки не было; временные файлы новой версии удалены.'
                }
            } catch {
                Log "КРИТИЧЕСКАЯ ОШИБКА ОТКАТА: $($_.Exception.Message)"
            }
        }
    }

    try {
        Log "Начата установка onedir ${ExpectedVersion}: $StagedDir -> $TargetDir"
        if (-not (Test-Path -LiteralPath $StagedDir -PathType Container)) { throw "Не найдена папка обновления: $StagedDir" }
        $runningDeadline = (Get-Date).AddSeconds(120)
        while ((Get-Date) -lt $runningDeadline -and (Get-Process -Id $ParentPid -ErrorAction SilentlyContinue)) {
            Start-Sleep -Milliseconds 300
        }
        if (Get-Process -Id $ParentPid -ErrorAction SilentlyContinue) { throw 'Программа не закрылась за 120 секунд.' }

        $running = Get-CimInstance Win32_Process -Filter "Name='ISH.exe'" -ErrorAction SilentlyContinue |
            Where-Object { $_.ExecutablePath -and ([IO.Path]::GetFullPath($_.ExecutablePath) -ieq (Join-Path $TargetDir 'ISH.exe')) }
        foreach ($entry in @($running)) {
            if (-not $entry) { continue }
            $proc = Get-Process -Id ([int]$entry.ProcessId) -ErrorAction SilentlyContinue
            if ($proc) {
                [void]$proc.CloseMainWindow()
                if (-not $proc.WaitForExit(20000)) { throw 'Другой экземпляр не закрылся; обновление отменено.' }
            }
        }

        $status.Stage = 'Проверяем файлы обновления…'
        $verifyTimer = [System.Diagnostics.Stopwatch]::StartNew()
        Log "Проверяю загруженную папку по манифесту ($StagedDir)."
        $stagedHash = VerifyFolder $StagedDir
        Log "Загруженная папка проверена за $([math]::Round($verifyTimer.Elapsed.TotalSeconds, 1)) сек."


        $HadPrevious = $false
        if (Test-Path -LiteralPath $TargetDir -PathType Container) {
            $oldItems = @(Get-ChildItem -LiteralPath $TargetDir -Force -ErrorAction Stop)
            $HadPrevious = ($oldItems.Count -gt 0)
            if ($HadPrevious -and -not (
                (Test-Path -LiteralPath (Join-Path $TargetDir 'ISH.exe') -PathType Leaf) -or
                (Test-Path -LiteralPath (Join-Path $TargetDir 'build_manifest.json') -PathType Leaf)
            )) {
                throw 'Целевая папка уже содержит другие файлы и не распознана как установка ISH. Выбери отдельную папку.'
            }
        }

        # Take and verify a full backup before touching the current installation.
        # The target directory itself is never moved or renamed.
        if ($HadPrevious) {
            $status.Stage = 'Создаём резервную копию…'
            $previousExe = Join-Path $TargetDir 'ISH.exe'
            if (-not (Test-Path -LiteralPath $previousExe -PathType Leaf)) {
                throw 'В прежней установке отсутствует ISH.exe; замена отменена.'
            }
            $PreviousExeHash = FileSha256 $previousExe
            [void](CopyDirectoryContents $TargetDir $BackupDir 'Создание резервной копии')
            $status.Stage = 'Проверяем резервную копию…'
            VerifyBackupCopy $TargetDir $BackupDir
            $BackupReady = $true
            Log "Проверенная резервная копия сохранена: $BackupDir"
        }

        # Replace the contents inside the stable installation folder. This avoids
        # renaming D:\ISH itself, which can fail when Windows holds a directory
        # handle even after the application's process has exited.
        $status.Stage = 'Устанавливаем обновление…'
        $TargetChanged = $true
        ClearDirectoryContents $TargetDir
        [void](CopyDirectoryContents $StagedDir $TargetDir 'Установка новой версии')
        $targetExe = Join-Path $TargetDir 'ISH.exe'
        if (-not (Test-Path -LiteralPath $targetExe -PathType Leaf)) {
            throw 'После копирования в папку установки не найден ISH.exe.'
        }
        $status.Stage = 'Проверяем установленные файлы…'
        $ExeHash = VerifyFolder $TargetDir
        if ($ExeHash -ne $stagedHash) {
            throw 'SHA-256 установленного EXE после копирования не совпадает.'
        }

        if (Test-Path -LiteralPath $ReceiptPath) { Remove-Item -LiteralPath $ReceiptPath -Force }
        $env:MOYA_UPDATE_RECEIPT = $ReceiptPath
        $env:MOYA_UPDATE_VERSION = $ExpectedVersion
        $env:MOYA_UPDATE_SHA256 = $ExeHash
        $env:MOYA_UPDATE_TARGET = Join-Path $TargetDir 'ISH.exe'
        $status.Stage = 'Ждём подтверждения запуска ISH…'
        # The executable path is unchanged, but its PyInstaller runtime was replaced.
        # Start an independent application, including on a subsequent rollback.
        $env:PYINSTALLER_RESET_ENVIRONMENT = '1'
        $NewProcess = Start-Process -FilePath $env:MOYA_UPDATE_TARGET -WorkingDirectory $TargetDir -PassThru -ErrorAction Stop
        Log "Новая программа запущена PID $($NewProcess.Id); проверяю подтверждение."
        # Give slow first-run migrations and large local histories more room, but
        # keep a bounded rollback timeout. Log periodic liveness and the last
        # checkpoint written by the new app so a missing receipt is diagnosable.
        $limit = (Get-Date).AddSeconds(180)
        $nextStartupDiagnostic = (Get-Date).AddSeconds(10)
        $confirmed = $false
        while ((Get-Date) -lt $limit) {
            if (Test-Path -LiteralPath $ReceiptPath -PathType Leaf) {
                try {
                    $receipt = Get-Content -LiteralPath $ReceiptPath -Raw -Encoding UTF8 | ConvertFrom-Json
                    if ($receipt.confirmed -eq $true -and [string]$receipt.version -eq $ExpectedVersion -and
                        [string]$receipt.sha256 -eq $ExeHash -and [string]$receipt.target -ieq (Join-Path $TargetDir 'ISH.exe')) {
                        $confirmed = $true
                        break
                    }
                    if ($receipt.confirmed -eq $false) { throw "Приложение отклонило запуск: $($receipt.message)" }
                } catch {
                    if ($_.Exception.Message -like 'Приложение отклонило запуск:*') { throw }
                }
            }
            $NewProcess.Refresh()
            if ($NewProcess.HasExited) {
                $code = $NewProcess.ExitCode
                $hex = '0x{0:X8}' -f $code
                throw "Новая версия завершилась до подтверждения запуска.`nКод завершения $code ($hex)."
            }

            if ((Get-Date) -ge $nextStartupDiagnostic) {
                $lastCheckpoint = 'журнал запуска ещё не создан'
                try {
                    if ($env:APPDATA) {
                        $diagnosticLog = Join-Path (Join-Path $env:APPDATA 'ISH') 'startup_crash.log'
                        if (Test-Path -LiteralPath $diagnosticLog -PathType Leaf) {
                            $diagnosticLines = @(Get-Content -LiteralPath $diagnosticLog -Tail 8 -ErrorAction SilentlyContinue)
                            if ($diagnosticLines.Count -gt 0) {
                                $lastCheckpoint = [string]$diagnosticLines[-1]
                            }
                        }
                    }
                } catch {}
                $receiptState = if (Test-Path -LiteralPath $ReceiptPath -PathType Leaf) { 'файл ответа есть, формат/проверка не завершены' } else { 'файл ответа отсутствует' }
                Log "Ожидание подтверждения: PID $($NewProcess.Id) работает; $receiptState; последний этап: $lastCheckpoint"
                $nextStartupDiagnostic = (Get-Date).AddSeconds(15)
            }
            Start-Sleep -Milliseconds 400
        }
        if (-not $confirmed) {
            $NewProcess.Refresh()
            $processState = if ($NewProcess.HasExited) { "процесс завершился с кодом $($NewProcess.ExitCode)" } else { 'процесс остался запущен' }
            $lastCheckpoint = 'журнал запуска ещё не создан'
            try {
                if ($env:APPDATA) {
                    $diagnosticLog = Join-Path (Join-Path $env:APPDATA 'ISH') 'startup_crash.log'
                    if (Test-Path -LiteralPath $diagnosticLog -PathType Leaf) {
                        $diagnosticLines = @(Get-Content -LiteralPath $diagnosticLog -Tail 8 -ErrorAction SilentlyContinue)
                        if ($diagnosticLines.Count -gt 0) { $lastCheckpoint = [string]$diagnosticLines[-1] }
                    }
                }
            } catch {}
            throw "Новая версия не подтвердила запуск за 180 секунд; PID $($NewProcess.Id): $processState; последний этап: $lastCheckpoint."
        }
        $status.Stage = 'Запуск подтверждён. Завершаем установку…'
        # The startup receipt is the rollback boundary. Only after it has been
        # verified may the previous installation and this attempt's staging data
        # be removed. Cleanup failures are warnings, not installation failures.
        Remove-Item -LiteralPath $ReceiptPath -Force -ErrorAction SilentlyContinue
        if ($BackupReady -and (Test-Path -LiteralPath $BackupDir -PathType Container)) {
            try {
                Remove-Item -LiteralPath $BackupDir -Recurse -Force -ErrorAction Stop
                if (Test-Path -LiteralPath $BackupDir) { throw 'Папка резервной копии осталась после удаления.' }
                Log "Резервная папка старой версии удалена: $BackupDir"
            } catch {
                Log "ПРЕДУПРЕЖДЕНИЕ: не удалось удалить резервную папку $BackupDir : $($_.Exception.Message)"
            }
        }
        Remove-Item -LiteralPath $StagedDir -Recurse -Force -ErrorAction SilentlyContinue
        $stagingAttemptDir = Split-Path -Parent $StagedDir
        if ((Split-Path -Leaf $stagingAttemptDir) -like 'ISH_update_*') {
            try {
                if (Test-Path -LiteralPath $stagingAttemptDir -PathType Container) {
                    Remove-Item -LiteralPath $stagingAttemptDir -Recurse -Force -ErrorAction Stop
                }
            } catch {
                Log "ПРЕДУПРЕЖДЕНИЕ: не удалось удалить временную папку $stagingAttemptDir : $($_.Exception.Message)"
            }
        }
        Log "УСПЕХ: версия $ExpectedVersion работает; временные копии обновления очищены."
        try { Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue } catch {}
        exit 0
    } catch {
        $message = $_.Exception.Message
        Log "ОШИБКА установки: $message"
        try {
            $failed = [ordered]@{
                confirmed = $false; version = $ExpectedVersion; target = $TargetDir
                sha256 = $ExeHash; message = $message; timestamp = (Get-Date).ToString('o')
            }
            $tempReceipt = "$ReceiptPath.tmp"
            [IO.File]::WriteAllText($tempReceipt, ($failed | ConvertTo-Json -Depth 4), [Text.UTF8Encoding]::new($false))
            Move-Item -LiteralPath $tempReceipt -Destination $ReceiptPath -Force
        } catch {}
        $status.Stage = 'Ошибка установки. Подробности в update.log'
        Rollback $message
        if (-not $TargetChanged) { Start-Sleep -Seconds 3 }
        try { Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue } catch {}
        exit 1
    } finally {
        $status.Done = $true
        try {
            if ($uiTask -and $uiTask.AsyncWaitHandle.WaitOne(3000)) {
                [void]$ui.EndInvoke($uiTask)
                if ($status.Shown) { Log 'Окно установки отображено.' }
            }
        } catch { Log "Ошибка окна установки: $($_.Exception.Message)" }
        if ($ui) { $ui.Dispose() }
        if ($uiThread) { $uiThread.Dispose() }
    }
    '''


def launch_windows_directory_replacement(
    staged_app_dir: str | Path,
    target_dir: str | Path,
    parent_pid: int,
    log_path: str | Path,
    expected_version: str,
    receipt_path: str | Path | None = None,
    *,
    platform_name: str | None = None,
    staged_verified: bool = False,
) -> Path:
    """Launch a detached Windows helper to replace the entire onedir folder.

    Set staged_verified only when the caller has just validated this exact staging
    directory. The detached PowerShell helper always revalidates it before install.
    """
    if (platform_name or os.name) != "nt":
        raise OSError("Замена папки приложения поддерживается только в Windows.")
    staged = Path(staged_app_dir).resolve()
    target = ensure_install_dir_writable(target_dir)
    if staged == target or target in staged.parents or staged in target.parents:
        raise ValueError("Папка обновления и папка установки должны быть разными.")
    if not expected_version.strip():
        raise ValueError("Не указана ожидаемая версия.")
    if not staged.is_dir():
        raise FileNotFoundError(f"Папка обновления не найдена: {staged}")
    if not staged_verified:
        validate_app_directory(staged, expected_version)

    log = Path(log_path).resolve()
    receipt = Path(receipt_path).resolve() if receipt_path else log.with_name("update_confirmation.json")
    log.parent.mkdir(parents=True, exist_ok=True)
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.unlink(missing_ok=True)
    helper_fd, helper_name = tempfile.mkstemp(
        prefix="ISH_DirUpdater_", suffix=".ps1", dir=str(get_temp_directory("installers"))
    )
    os.close(helper_fd)
    helper = Path(helper_name)
    try:
        with helper.open("w", encoding="utf-8-sig", newline="\r\n") as stream:
            stream.write(_directory_updater_script())
        payload = helper.read_bytes()
        if b"\r\n" not in payload or b"\n" in payload.replace(b"\r\n", b""):
            raise OSError("Не удалось создать PowerShell-скрипт с CRLF.")

        system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        candidates = [
            system_root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe",
            system_root / "Sysnative" / "WindowsPowerShell" / "v1.0" / "powershell.exe",
        ]
        powershell = next((str(path) for path in candidates if path.is_file()), shutil.which("powershell.exe"))
        if not powershell:
            raise FileNotFoundError("Windows PowerShell не найден.")
        command = [
            powershell, "-NoLogo", "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-File", str(helper),
            str(staged), str(target), str(int(parent_pid)), expected_version.lstrip("v"),
            str(log), str(receipt),
        ]
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            subprocess.Popen(command, close_fds=True, creationflags=creation_flags)
        except OSError:
            if not creation_flags:
                raise
            subprocess.Popen(command, close_fds=True, creationflags=0)
        with log.open("a", encoding="utf-8") as stream:
            stream.write(
                f"{_dt.datetime.now().astimezone().isoformat()}  "
                f"Запущена безопасная замена всей папки версии {expected_version}.\n"
            )
            stream.write(f"Источник: {staged}\nПапка установки: {target}\n")
        return helper
    except Exception as exc:
        helper.unlink(missing_ok=True)
        try:
            with log.open("a", encoding="utf-8") as stream:
                stream.write(f"{_dt.datetime.now().astimezone().isoformat()}  Ошибка запуска установщика: {exc}\n")
        except OSError:
            pass
        raise
