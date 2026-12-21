"""Qt configuration, cloud/backup jobs and verified update handoff."""
from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMessageBox, QWidget

from app_configuration import DEFAULT_CONFIG
from conversation_store import Store
from qt_backup import BackupController, _ArchiveJob, _CloudJob, _authorize
from qt_settings import SettingsPage
from qt_tasks import TaskService
from qt_updates import UpdateController
from resource_governor import ResourceGovernor


class QtSettingsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["ish-settings-tests"])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        window = self.window = QWidget()
        self.addCleanup(window.deleteLater)
        window.config = dict(DEFAULT_CONFIG, install_root_dir=str(self.root))
        window.resource_governor = ResourceGovernor()
        window.save_config = Mock(side_effect=lambda changes, **kwargs: window.config.update(changes))
        window.notify = Mock()
        window.tasks = TaskService(threads=1)
        self.addCleanup(window.tasks.shutdown)
        window.updates = UpdateController(window)
        window.backups = BackupController(window)
        window.can_close = Mock(return_value=True)
        window.close = Mock()
        window.force_close = False
        window.restore_job = None
        self.errors = []
        window.tasks.error.connect(self.errors.append)
        self.page = SettingsPage(window)

    def wait_idle(self):
        until = time.monotonic() + 8
        while self.window.tasks.active and time.monotonic() < until:
            self.app.processEvents()
            time.sleep(.005)
        self.assertEqual(self.window.tasks.active, 0)
        self.assertEqual(self.errors, [])

    def test_tab_changes_preserve_drafts_and_outside_edits(self):
        p = self.page
        self.assertEqual(set(p.pages), {"general", "ollama", "online", "resources", "cloud", "updates"})
        p.fields["assistant_name"].setText("Иш")
        self.window.config.update(theme="Светлая", assistant_name="Другое имя", mode="Только локально")
        self.window.backups.merged.emit()
        for key in p.pages:
            p.open_tab(key)
            self.assertIs(p.tabs.currentWidget(), p.pages[key])
        self.assertEqual(p.readers["assistant_name"](), "Иш")
        self.assertEqual(p.readers["theme"](), "Светлая")
        self.assertEqual(p.readers["mode"](), "Только локально")
        self.window.save_config.assert_not_called()
        self.assertTrue(p.save())
        self.window.save_config.assert_called_once_with({"assistant_name": "Иш"})

    def test_existing_api_key_cannot_follow_changed_url_or_be_written_in_plaintext(self):
        p = self.page
        self.window.config["online_api_key_protected"] = "previous"
        p._key_hint()
        p.fields["online_url"].setText("https://new.invalid")
        self.assertFalse(p.save())
        p.secret.setText("test-secret")
        with patch("qt_settings.protect_api_key", return_value=("", "test-secret")):
            self.assertFalse(p.save())
        self.window.save_config.assert_not_called()
        with patch("qt_settings.protect_api_key", return_value=("protected", "")):
            self.assertTrue(p.save())
        self.assertNotIn("test-secret", str(self.window.save_config.call_args))
        self.assertEqual(p.secret.text(), "")
        self.assertEqual(self.window.api_key, "test-secret")

    def test_ollama_external_storage_blocked_and_copy_requires_confirmation(self):
        p = self.page
        p.fields["ollama_url"].setText("https://external.invalid")
        p._storage(True)
        self.assertEqual(self.window.tasks.active, 0)
        self.assertIn("локальной", p.job_status.text())
        p.fields["ollama_url"].setText("http://localhost:11434")
        with (patch("qt_settings.ollama_storage.source_folder", return_value=self.root),
              patch("qt_settings.QFileDialog.getExistingDirectory", return_value=str(self.root / "новая")),
              patch("qt_settings.QMessageBox.question", return_value=QMessageBox.No),
              patch("qt_settings.ollama_storage.switch_folder") as switch):
            p._storage(True)
            self.wait_idle()
            switch.assert_not_called()
        self.assertIsNone(p.stop)

    def test_resources_manual_limits_and_automatic_cancel(self):
        p = self.page
        profile = p.fields["resource_profile"]
        profile.setCurrentIndex(profile.findData("eco"))
        self.assertEqual(p.fields["background_cpu_limit_percent"].value(), 65)
        self.assertTrue(p.save())
        self.assertEqual(self.window.resource_governor.cpu_pause_percent, 65)
        p.fields["background_cpu_limit_percent"].setValue(70)
        self.assertEqual(profile.currentData(), "custom")
        saved = Mock()
        p._job("Тест отмены", lambda stop: stop.wait(2), saved)
        p.cancel_pending()
        self.wait_idle()
        saved.assert_not_called()
        self.assertIsNone(p.stop)

    def test_backup_migration_never_overwrites_live_config(self):
        job = _ArchiveJob(dict(DEFAULT_CONFIG))
        with (patch("backup_interface.atomic_json_save") as save,
              patch("backup_interface.copy_verified_backups", return_value=(0, 0))):
            self.assertEqual(job._migrate_legacy_backups_once(self.root), (0, 0))
            save.assert_not_called()
        self.assertTrue(job.migrated)

    def test_supabase_auth_persists_only_protected_session_after_decryption(self):
        data = dict(project_url="https://project.invalid", publishable_key="public", email="test",
                    account_password="account", e2e_passphrase="long-enough")
        client = Mock(session={"access_token": "credential"})
        with (patch("qt_backup.SupabaseCloudClient", return_value=client),
              patch("qt_backup.decrypt_vault", side_effect=ValueError("Invalid passphrase")) as decrypt,
              patch("qt_backup.save_protected_session", return_value=True) as persist):
            with self.assertRaises(ValueError):
                _authorize("Supabase", data)
            persist.assert_not_called()
            decrypt.side_effect = None
            self.assertTrue(_authorize("Supabase", data))
            package = persist.call_args.args[1]
            self.assertNotIn("account_password", package)
            self.assertEqual(package["session"], client.session)

    def test_cloud_sync_uses_worker_store_and_restricts_shared_settings(self):
        w = self.window
        w.store = Store(self.root / "база #1.db")
        self.addCleanup(w.store.close)
        visible = w.store.create_conversation("Сохранить")
        w.store.create_temporary()
        private = w.store.create_conversation("Не отправлять")
        w.store.set_options(private, excluded=True)
        w.config.update(online_api_key_protected="secret", online_url="https://mine.invalid")
        w.research_library = SimpleNamespace(items=[])
        w.chat = Mock()
        captures = []
        package = {"session": {"access_token": "test"}}
        remote = dict(schema_version=1, config_modified_at="2030", preferences={
            "theme": "Светлая", "online_url": "https://other.invalid", "plugins_enabled": True,
        }, conversations=[
            dict(id="remote", messages=[dict(sync_id="m", role="user", content="Тест")]),
            dict(id=private, messages=[dict(sync_id="p", role="user", content="Скрыто")]),
        ])

        def receive(job, snapshot, *_):
            captures.append((threading.get_ident(), snapshot))
            job.events.put(("cloud_remote_data", (remote, "revision", package)))

        def upload(job, snapshot, _, revision):
            captures.append((revision, snapshot))
            job.events.put(("cloud_sync_done", (package, "Готово")))

        session = self.root / "fake.dat"
        session.touch()
        with (patch("qt_backup.PROVIDERS", {"Supabase": session}),
              patch("qt_backup._packages", return_value=(None, package)),
              patch("qt_backup.save_protected_session", return_value=True),
              patch.object(_CloudJob, "_cloud_sync_worker", receive),
              patch.object(_CloudJob, "_cloud_upload_worker", upload)):
            w.backups.sync()
            self.wait_idle()
        self.assertEqual(len(captures), 2)
        self.assertNotEqual(captures[0][0], threading.get_ident())
        self.assertNotIn("secret", str(captures))
        self.assertEqual([x["id"] for x in captures[0][1]["conversations"]], [visible])
        self.assertEqual(captures[1][0], "revision")
        self.assertEqual(w.store.get_messages(private), [])
        self.assertEqual(w.store.get_messages("remote")[0]["content"], "Тест")
        self.assertEqual(w.config["theme"], "Светлая")
        self.assertEqual(w.config["online_url"], "https://mine.invalid")
        self.assertFalse(w.config["plugins_enabled"])
        self.assertTrue(w.save_config.call_args.kwargs["remote"])
        w.chat.refresh.assert_called_once()

    def test_restore_runs_only_after_close_and_explicit_confirmation(self):
        w = self.window
        path = str(self.root / "test.zip")
        with (patch("qt_backup.QFileDialog.getOpenFileName", return_value=(path, "")),
              patch("qt_backup.QMessageBox.question", side_effect=[QMessageBox.No, QMessageBox.Yes]),
              patch.object(_ArchiveJob, "restore") as restore):
            w.backups.restore()
            self.assertIsNone(w.restore_job)
            w.close.assert_not_called()
            w.backups.restore()
            w.close.assert_called_once()
            restore.assert_not_called()
            w.restore_job()
            restore.assert_called_once_with(None, path)

    def test_offline_blocks_sync_updates_and_cloud_auth(self):
        w = self.window
        w.config["offline_mode"] = True
        w.updates.check()
        w.backups.mark_dirty()
        w.backups.authorize("Supabase", {})
        w.backups.sync()
        self.assertFalse(w.backups.periodic.isActive())
        self.assertEqual(w.tasks.active, 0)

    def test_unverified_update_and_repo_change_never_trigger_install(self):
        w = self.window
        available = dict(available=True, version="9.0.0", package_url="zip", checksum_url="hash")
        with (patch("qt_updates.check_latest_release", return_value=available),
              patch("qt_updates.get_temp_directory", return_value=self.root),
              patch("qt_updates.download_verified_update", side_effect=ValueError("SHA-256")) as download,
              patch("qt_updates.QMessageBox.question", return_value=QMessageBox.Yes),
              patch("qt_updates.launch_windows_directory_replacement") as install):
            w.updates.check()
            w.config["update_repo"] = "other/repo"
            self.wait_idle()
            download.assert_not_called()
            w.updates.check()
            self.wait_idle()
            download.assert_called_once()
            self.assertIn("SHA-256", w.updates.message)
            install.assert_not_called()
            w.close.assert_not_called()
