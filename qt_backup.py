"""Qt scheduling for verified archives and encrypted cloud sync.

The existing archive and cloud workers use their own config snapshots. Database work
uses a private connection. Only GUI callbacks change the settings file.
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from queue import SimpleQueue
from threading import Lock, Thread
from types import SimpleNamespace

from PySide6.QtCore import QObject, QTimer, Qt, Signal
from PySide6.QtWidgets import QDialog, QFileDialog, QInputDialog, QMessageBox, QProgressDialog

from app_configuration import CLOUD_SESSION_PATH, GOOGLE_DRIVE_SESSION_PATH
from backup_interface import BackupInterfaceMixin
from cloud_interface import CloudInterfaceMixin
from cloud_sync import (
    SupabaseCloudClient, decrypt_vault, delete_protected_session, load_protected_session,
    save_protected_session,
)
from conversation_store import Store
from google_drive_sync import GoogleDriveVaultClient


# Local-only choices (network, models, keys and code execution) stay on this device.
CLOUD_PREFERENCES = ("assistant_name", "role", "personality", "style", "instructions", "temperature",
                     "theme", "font_family", "font_size")
PROVIDERS = {"Google Drive": GOOGLE_DRIVE_SESSION_PATH, "Supabase": CLOUD_SESSION_PATH}


def _packages(config):
    if config.get("offline_mode"):
        return None, None
    drive = load_protected_session(GOOGLE_DRIVE_SESSION_PATH)
    secondary = load_protected_session(CLOUD_SESSION_PATH)
    if not CloudInterfaceMixin._is_google_drive_session_ready(drive):
        drive = None
    if not (secondary.get("session", {}).get("access_token") and secondary.get("e2e_passphrase")):
        secondary = None
    return drive, secondary


class _ArchiveJob(BackupInterfaceMixin):
    def __init__(self, config):
        self.config = config
        self.backup_migration_lock = Lock()
        self.migrated = False
        self.events = SimpleQueue()

    def _record_backup_migration(self):
        # The GUI writes the new flag without overwriting concurrent edits.
        self.migrated = True

    def _remember_cloud_package(self, package):
        save_protected_session(CLOUD_SESSION_PATH, package)

    def list_archives(self, provider):
        package = load_protected_session(PROVIDERS[provider])
        if not package:
            raise ValueError(f"Сначала подключи {provider}.")
        if provider == "Google Drive":
            self._list_cloud_backups_worker(package)
        else:
            self._list_supabase_backups_worker(package)
        event, data = self.events.get_nowait()
        if event.endswith("_error"):
            raise ValueError(data)
        return data

    def restore(self, provider, item):
        folder = self._backup_directory()
        retention = self.config["backup_retention_count"]
        if not provider:
            self._restore_backup_worker(item, retention, folder)
        else:
            package = load_protected_session(PROVIDERS[provider])
            if not package:
                raise ValueError(f"Сначала подключи {provider}.")
            if provider == "Google Drive":
                self._restore_cloud_backup_worker(item, package, folder, retention)
            else:
                self._restore_supabase_backup_worker(item, package, folder, retention)
        return self.events.get_nowait()[1]

    def run(self, automatic, retry):
        config = self.config
        drive, secondary = _packages(config)
        folder = self._backup_directory()
        use_drive = config.get("backup_cloud_enabled", True)
        use_secondary = config.get("backup_supabase_enabled", False)
        drive_count = config.get("backup_cloud_retention_count", 7)
        secondary_count = config.get("backup_supabase_retention_count", 7)
        if retry:
            results = []
            if drive and use_drive:
                results.append(self._upload_backup_queue(folder, drive, drive_count))
            if secondary and use_secondary:
                results.append(self._upload_supabase_backup_queue(secondary, secondary_count))
            if not results:
                return "Нет подключённых облачных архивов."
            return " ".join(f"Отправлено · {done}. В очереди · {pending}. {error}" for done, pending, error in results)

        archive, note = self._create_and_queue_backup(
            config.get("backup_retention_count", 7), folder, use_drive, drive,
            drive_count, use_secondary, secondary, secondary_count, automatic=automatic,
        )
        return (f"Копия сохранена в {archive}. " if archive else "Сегодняшняя копия уже есть. ") + note


class _CloudStore(Store):
    """Short-lived worker connection to the already initialized chat database."""
    def __init__(self, path, mode):
        self.db = sqlite3.connect(Path(path).resolve().as_uri() + f"?mode={mode}", uri=True)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self._temporary = None


class _CloudJob(CloudInterfaceMixin):
    """Reuse the vault protocol, conflict detection, quota checks and mirroring."""

    def __init__(self, window):
        self.config = dict(window.config)
        self.path = window.store.path
        self.research_library = SimpleNamespace(items=list(window.research_library.items))
        self.resource_governor = window.resource_governor
        self.events = SimpleQueue()

    @staticmethod
    def _cloud_preference_keys():
        return CLOUD_PREFERENCES

    def run(self, target=None, revision=None):
        drive, backup = _packages(self.config)
        primary = target or drive or backup
        if not primary:
            raise ValueError("Подключи Google Drive или Supabase.")
        with closing(_CloudStore(self.path, "ro")) as self.store:
            snapshot = self._build_cloud_snapshot()
        self.cloud_session = backup or {}
        self.cloud_session_ready = bool(backup)
        if target:
            self._cloud_upload_worker(snapshot, primary, revision)
        else:
            self._cloud_sync_worker(snapshot, primary, backup if drive else None)
        event, payload = self.events.get_nowait()
        if event == "cloud_remote_data":
            with closing(_CloudStore(self.path, "rw")) as self.store:
                self._merge_cloud_conversations(payload[0])
        return event, payload


class _LocalVault(CloudInterfaceMixin):
    """These account-local choices must never be enabled by a remote snapshot."""

    def __init__(self, window):
        self.window = window
        self.store = window.store
        self.research_library = window.research_library
        self.config = dict(window.config)

    @staticmethod
    def _cloud_preference_keys():
        return CLOUD_PREFERENCES

    def _save_merged_config(self):
        changes = {k: v for k, v in self.config.items() if v != self.window.config.get(k)}
        if changes:
            self.window.save_config(changes, remote=True)


def _authorize(provider, data):
    package = dict(data)
    if len(package.get("e2e_passphrase", "")) < 10:
        raise ValueError("Пароль шифрования должен содержать не менее 10 символов.")
    if provider == "Google Drive":
        package["provider"] = "google_drive"
        client_id, secret = package["client_id"], package["client_secret"]
        session = GoogleDriveVaultClient.authorize(client_id, secret)
        client = GoogleDriveVaultClient(client_id, secret, session)
    else:
        client = SupabaseCloudClient(package["project_url"], package["publishable_key"])
        password = package.pop("account_password")
        if package.pop("signup", False):
            result = client.sign_up(package["email"], password)
            if result.get("needs_email_confirmation"):
                return False
        if not client.session.get("access_token"):
            client.sign_in(package["email"], password)
    remote = client.get_vault()
    if remote:
        decrypt_vault(remote, package["e2e_passphrase"])
    package["session"] = client.session
    if not save_protected_session(PROVIDERS[provider], package):
        raise RuntimeError("Защита сессии средствами Windows недоступна.")
    return True


class BackupController(QObject):
    status = Signal(str)
    merged = Signal()

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.busy = False
        self.daily = QTimer(self)
        self.daily.timeout.connect(self._daily)
        self.queue = QTimer(self)
        self.queue.timeout.connect(lambda: self.retry(automatic=True))
        self.periodic = QTimer(self)
        self.periodic.timeout.connect(lambda: self.sync(automatic=True))
        self.dirty = QTimer(self)
        self.dirty.setSingleShot(True)
        self.dirty.timeout.connect(lambda: self.sync(automatic=True))

    def start(self):
        self.daily.start(15_000)
        self.queue.start(30 * 60_000)
        self.mark_dirty()

    def shutdown(self):
        for timer in (self.daily, self.queue, self.periodic, self.dirty):
            timer.stop()

    def mark_dirty(self):
        config = self.window.config
        if config.get("offline_mode") or not config.get("cloud_auto_sync"):
            self.periodic.stop()
            self.dirty.stop()
            return
        interval = int(config.get("cloud_sync_interval_minutes", 5)) * 60_000
        if not self.periodic.isActive() or self.periodic.interval() != interval:
            self.periodic.start(interval)
        if not self.dirty.isActive():
            self.dirty.start(10_000)

    def _daily(self):
        if self.busy:
            self.daily.start(60_000)
            return
        self.daily.start(6 * 60 * 60_000)
        if self.window.config.get("auto_backup_enabled", True):
            self.create(automatic=True)

    def _available(self, automatic, online=False):
        if self.busy:
            if not automatic:
                self.status.emit("Дождись завершения текущей работы с архивом или облаком.")
            return False
        if online and self.window.config.get("offline_mode"):
            if not automatic:
                self.status.emit("Облако недоступно в автономном режиме.")
            return False
        return True

    def _submit(self, label, work, callback):
        self.busy = True
        self.status.emit(label + "…")

        def failure(error):
            self.busy = False
            self.status.emit(f"{label}. {error}")

        def success(result):
            self.busy = False
            try:
                callback(result)
            except Exception as error:
                failure(error)

        self.window.tasks.submit(label, work, success, failure)

    def create(self, automatic=False):
        self._archive(automatic, False)

    def retry(self, automatic=False):
        self._archive(automatic, True)

    def _archive(self, automatic, retry):
        if not self._available(automatic, online=retry):
            return
        job = _ArchiveJob(dict(self.window.config))

        def complete(result):
            if job.migrated:
                self.window.save_config({"backup_legacy_migrated": True})
            self.status.emit(result)

        self._submit("Отправка очереди" if retry else "Резервная копия",
                     lambda: job.run(automatic, retry), complete)

    def authorize(self, provider, data):
        if not self._available(False, online=True):
            return

        def complete(ready):
            if not ready:
                self.status.emit("Подтверди адрес почты и войди снова.")
                return
            self.status.emit(f"{provider} подключён.")
            self.mark_dirty()

        self._submit("Подключение " + provider, lambda: _authorize(provider, data), complete)

    def disconnect(self, provider):
        if self._available(False):
            try:
                delete_protected_session(PROVIDERS[provider])
                self.status.emit(f"{provider} отключён на этом компьютере.")
            except OSError as error:
                self.status.emit(str(error))

    def restore(self, provider=None):
        if not self._available(False, online=bool(provider)):
            return
        job = _ArchiveJob(dict(self.window.config))
        if provider:
            self._submit(f"Архивы {provider}", lambda: job.list_archives(provider),
                         lambda items: self._choose(provider, items))
            return
        path, _ = QFileDialog.getOpenFileName(self.window, "Выбери копию ISH",
                                               str(job._backup_directory()), "Копии ISH (*.zip)")
        if path:
            self._confirm_restore(None, path, Path(path).name)

    def _choose(self, provider, items):
        if not items:
            self.status.emit(f"В {provider} нет доступных копий.")
            return
        names = [f"{i + 1}. {item.get('name', 'Архив')}" for i, item in enumerate(items)]
        name, accepted = QInputDialog.getItem(self.window, provider, "Выбери копию", names, 0, False)
        if accepted:
            self._confirm_restore(provider, items[names.index(name)], name)

    def _confirm_restore(self, provider, item, name):
        window = self.window
        if QMessageBox.question(
            window, "Восстановление данных",
            f"Заменить историю, память, настройки, базу знаний, навыки и плагины из архива «{name}»? "
            "ISH сохранит страховочную копию и перезапустится.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        if self.busy or window.tasks.active:
            self.status.emit("Дождись завершения фоновых задач и повтори восстановление.")
            return
        if not self._available(False, online=bool(provider)) or not window.can_close():
            return
        job = _ArchiveJob(dict(window.config))
        window.restore_job = lambda: job.restore(provider, item)
        window.force_close = True
        window.close()

    def sync(self, automatic=False, target=None, revision=None):
        if not self._available(automatic, online=True):
            return
        window = self.window
        if automatic and (not window.config.get("cloud_auto_sync") or window.resource_governor.last_snapshot.throttled):
            return
        if not target and not any(path.is_file() for path in PROVIDERS.values()):
            if not automatic:
                self.status.emit("Сначала подключи Google Drive или Supabase.")
            return
        job = _CloudJob(window)
        self._submit("Синхронизация", lambda: job.run(target, revision), self._synced)

    def _synced(self, result):
        event, payload = result
        if self.window.config.get("offline_mode"):
            self.status.emit("Синхронизация остановлена. Включён автономный режим.")
            return
        if event == "cloud_sync_error":
            self.status.emit(str(payload))
            return
        if event == "cloud_remote_data":
            remote, revision, package = payload
        else:
            package, message = payload
        path = GOOGLE_DRIVE_SESSION_PATH if package.get("provider") == "google_drive" else CLOUD_SESSION_PATH
        if not save_protected_session(path, package):
            raise OSError("Не удалось защитить сессию средствами Windows.")
        if event == "cloud_remote_data":
            _LocalVault(self.window)._merge_cloud_preferences(remote)
            self.window.chat.refresh()
            self.merged.emit()
            docs = remote.get("research")
            if not isinstance(docs, list) or not docs:
                self.sync(target=package, revision=revision)
                return
            self.busy = True

            def merged(_):
                self.busy = False
                self.sync(target=package, revision=revision)

            def failed(reason):
                self.busy = False
                self.status.emit(reason)

            self.window.research.store_documents(
                [item for item in docs[:1000] if isinstance(item, dict)], completed=merged,
                remote=True, on_error=failed,
            )
        else:
            self.status.emit(message)


def finish_restore(job):
    """Only invoked after the main event loop exits and the live SQLite handle closes."""
    progress = QProgressDialog("Проверяю архив и восстанавливаю данные…", "", 0, 0)
    progress.setWindowTitle("Восстановление ISH")
    progress.setWindowFlag(Qt.WindowCloseButtonHint, False)
    progress.setCancelButton(None)
    progress.setMinimumDuration(0)
    result = SimpleQueue()

    def run():
        try:
            result.put(job())
        except Exception as error:
            result.put((False, str(error)))

    # Do not let closing the dialog interrupt a transaction or start a second instance.
    thread = Thread(target=run, daemon=False)
    timer = QTimer(progress)
    timer.timeout.connect(lambda: progress.done(QDialog.Accepted) if not thread.is_alive() else None)
    thread.start()
    timer.start(100)
    progress.exec()
    timer.stop()
    thread.join()
    ok, detail = result.get_nowait()
    message = QMessageBox()
    message.setWindowTitle("Восстановление ISH")
    message.setTextFormat(Qt.PlainText)
    message.setText("Данные восстановлены." if ok else "Не удалось восстановить данные.")
    message.setDetailedText(str(detail))
    message.exec()
