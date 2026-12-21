"""GitHub Releases checks and confirmed installation for the Qt shell."""
from __future__ import annotations

import os
import shutil
import sys
import uuid
from pathlib import Path

from PySide6.QtCore import QObject, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QHBoxLayout, QListWidget, QMessageBox, QPushButton, QVBoxLayout,
)

from app_configuration import APP_VERSION, CONFIG_PATH, DATA_DIR
from improvement_delivery import default_install_root, ensure_install_layout, resolve_install_layout
from temporary_storage import configure_temporary_storage, get_temp_directory
from updater import check_latest_release, download_verified_update
from updater_helper import (
    delete_application_copy, ensure_install_dir_writable, launch_windows_directory_replacement,
    scan_application_copies, validate_app_directory,
)


def install_root(config):
    return default_install_root(
        configured_root=config.get("install_root_dir"),
        legacy_install_dir=config.get("install_dir"),
        running_exe=sys.executable if getattr(sys, "frozen", False) else None,
    )


def _running_exe():
    return Path(sys.executable).resolve() if getattr(sys, "frozen", False) else None


def container_layout(root):
    layout = resolve_install_layout(root)
    current = _running_exe()
    if current and layout["root"].is_relative_to(current.parent):
        raise ValueError("Выбери папку контейнера вне текущей установки.")
    if any(layout[key].parent != layout["root"] for key in ("app", "updates")):
        raise ValueError("Папки App и Updates должны находиться внутри выбранного контейнера.")
    return layout


def _stage_copy(source, config):
    validate_app_directory(source, APP_VERSION)
    folder = get_temp_directory("update_staging", config=config, config_path=CONFIG_PATH)
    if folder.resolve().is_relative_to(source):
        raise ValueError("Папка временных файлов находится внутри текущей установки.")
    stage = folder / f"ISH_install_{uuid.uuid4().hex}"
    try:
        shutil.copytree(source, stage)
        validate_app_directory(stage, APP_VERSION)
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    return stage / "ISH.exe"


class UpdateController(QObject):
    status = Signal(str)

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.busy = self.silent = False
        self.message = f"Установлена ISH {APP_VERSION}."

    def _finish(self, message):
        self.busy = False
        self.message = message
        self.status.emit(message)

    def _error(self, error):
        self._finish(f"Ошибка обновления. {error}")
        if not self.silent:
            self.window.notify(self.message)

    def check(self, silent=False):
        config = self.window.config
        if self.busy or (silent and not config.get("auto_update_check", True)):
            return
        if config.get("offline_mode"):
            if not silent:
                self._finish("Проверка обновлений недоступна в автономном режиме.")
            return
        self.repo = config.get("update_repo", "").strip()
        self.silent = silent
        self.busy = True
        self.status.emit("Проверяю GitHub Releases…")
        self.window.tasks.submit(
            "Проверка обновлений", lambda: check_latest_release(self.repo, APP_VERSION),
            self._checked, self._error,
        )

    def _still_valid(self):
        config = self.window.config
        if config.get("offline_mode") or self.repo != config.get("update_repo", "").strip():
            self._finish("Настройки изменились. Проверь обновления ещё раз.")
            return False
        return True

    def _checked(self, info):
        if not self._still_valid():
            return
        if not info.get("available"):
            self._finish(f"Установлена актуальная версия {APP_VERSION}.")
            return
        version = str(info.get("version") or "").lstrip("v")
        if not version or not info.get("package_url") or not info.get("checksum_url"):
            self._finish("В релизе отсутствует версия, ISH.zip или ISH.zip.sha256.")
            return
        if QMessageBox.question(
            self.window, "Обновление ISH", f"Скачать и проверить ISH {version} из {self.repo}?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            self._finish(f"Доступна ISH {version}. Загрузка отложена.")
            return
        if not self._still_valid():
            return
        self.silent = False
        config = dict(self.window.config)
        self.status.emit(f"Загружаю и проверяю ISH {version}…")

        def download():
            folder = get_temp_directory("update_staging", config=config, config_path=CONFIG_PATH)
            return download_verified_update(info, folder, progress=self._progress)

        self.window.tasks.submit(
            "Загрузка обновления", download, lambda path: self._install(path, version), self._error,
        )

    def _progress(self, phase, done, total):
        if total:
            self.status.emit(f"Загрузка обновления · {100 * done // total} %")

    def _install(self, path: Path, version: str):
        window = self.window
        if not self._still_valid():
            return
        try:
            root = container_layout(install_root(window.config))["root"]
            if QMessageBox.question(
                window, "Обновление проверено",
                f"Установить ISH {version} в {root / 'App'} и перезапустить программу?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            ) != QMessageBox.Yes or not window.can_close():
                self._finish("Установка отложена.")
                return
            if self._still_valid():
                self._handoff(path, root, version)
        except Exception as error:
            self._error(error)

    def move(self):
        if self.busy:
            return
        current = _running_exe()
        if not current:
            self._finish("Программа запущена из исходников. Перенос доступен в сборке ISH.exe.")
            return
        self.silent = False
        config = dict(self.window.config)
        try:
            layout = container_layout(install_root(config))
        except (OSError, ValueError) as error:
            self._error(error)
            return
        if current.parent == layout["app"]:
            self._finish("Программа уже установлена в выбранной папке App.")
            return
        if QMessageBox.question(
            self.window, "Перенос программы",
            f"Проверить и скопировать всю сборку ISH в {layout['app']}, затем перезапустить программу? "
            "Папка Updates останется отдельно.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            return

        def ready(path):
            if layout["root"] != install_root(self.window.config) or not self.window.can_close():
                self._finish("Перенос отложен.")
                return
            try:
                self._handoff(path, layout["root"], APP_VERSION)
            except Exception as error:
                self._error(error)

        self.busy = True
        self.status.emit("Проверяю манифест и копирую программу…")
        self.window.tasks.submit("Перенос программы", lambda: _stage_copy(current.parent, config),
                                 ready, self._error)

    def _handoff(self, path, root, version):
        window = self.window
        if not path.is_file():
            raise FileNotFoundError("Не найден проверенный файл ISH. Повтори загрузку.")
        layout = ensure_install_layout(container_layout(root)["root"])
        destination = ensure_install_dir_writable(layout["app"])
        ensure_install_dir_writable(layout["updates"])
        changes = {
            "install_root_dir": str(layout["root"]), "install_dir": str(destination),
            "updates_dir": str(layout["updates"]), "install_dir_user_selected": True,
        }
        previous = {key: window.config[key] for key in changes}
        window.save_config(changes)
        try:
            configure_temporary_storage(config=window.config, config_path=CONFIG_PATH)
            launch_windows_directory_replacement(
                staged_app_dir=path.parent, target_dir=destination, parent_pid=os.getpid(),
                log_path=DATA_DIR / "update.log", expected_version=version,
                receipt_path=get_temp_directory("updates") / "update_confirmation.json",
                staged_verified=True,
            )
        except Exception:
            window.save_config(previous)
            raise
        window.force_close = True
        window.close()

    def open_path(self, log=False):
        try:
            if log:
                path = DATA_DIR / "update.log"
                if not path.is_file():
                    self.window.notify("Журнал появится после первого обновления.")
                    return
            else:
                path = container_layout(install_root(self.window.config))["updates"]
                path.mkdir(parents=True, exist_ok=True)
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
                self.window.notify(f"Не удалось открыть {path}")
        except (OSError, ValueError) as error:
            self.window.notify(str(error))

    def search_old(self):
        if self.busy:
            return
        self.busy = True
        self.silent = False
        self.status.emit("Ищу предыдущие установки…")
        folder, running = self.window.config.get("install_dir"), _running_exe()
        self.window.tasks.submit(
            "Поиск предыдущих установок", lambda: scan_application_copies(folder, running, DATA_DIR),
            self._old_versions, self._error,
        )

    def _old_versions(self, rows):
        if not rows:
            self._finish("Других установок ISH не найдено.")
            return
        dialog = QDialog(self.window)
        dialog.setWindowTitle("Предыдущие установки")
        dialog.resize(720, 340)
        layout = QVBoxLayout(dialog)
        copies = QListWidget()
        copies.setSelectionMode(QAbstractItemView.ExtendedSelection)
        for row in rows:
            copies.addItem(f"{row['modified']}  ·  {row['version']}  ·  {row['path']}")
            copies.item(copies.count()-1).setToolTip(str(row["path"]))
        layout.addWidget(copies)
        buttons = QHBoxLayout()
        show = QPushButton("Открыть папку")
        remove = QPushButton("Удалить выбранные")
        close = QPushButton("Закрыть")
        buttons.addWidget(show)
        buttons.addWidget(remove)
        buttons.addStretch()
        buttons.addWidget(close)
        close.setDefault(True)
        layout.addLayout(buttons)
        close.clicked.connect(dialog.reject)
        remove.clicked.connect(dialog.accept)
        show.clicked.connect(lambda: copies.currentRow() >= 0 and QDesktopServices.openUrl(
            QUrl.fromLocalFile(str(Path(rows[copies.currentRow()]["path"]).parent))))
        selected = []
        if dialog.exec() == QDialog.Accepted:
            selected = [str(rows[index.row()]["path"]) for index in copies.selectedIndexes()]
        dialog.deleteLater()
        if not selected or QMessageBox.question(
            self.window, "Удаление предыдущих версий",
            "Удалить выбранные установки вместе с файлами программы?\n\n" + "\n".join(selected),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            self._finish(f"Других установок · {len(rows)}.")
            return

        def delete():
            for path in selected:
                delete_application_copy(path, current_exe=_running_exe())
            return len(selected)

        self.window.tasks.submit("Удаление предыдущих установок", delete,
                                 lambda n: self._finish(f"Удалено установок · {n}."), self._error)
