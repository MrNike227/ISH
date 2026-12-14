"""Model storage tests do not alter the Windows environment or an installed Ollama."""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import ollama_profile
import ollama_storage as storage
from model_settings_interface import ModelSettingsMixin

URL = "http://localhost:11434"


class StorageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.old = self.root / "original"
        self.new = self.root / "Другой диск"
        self.new.mkdir()
        self.stop = threading.Event()
        self.events = []
        self.folder = self.enter_patch("configured_folder", return_value=self.old)
        self.save = self.enter_patch("_save_folder")
        self.enter_patch("WINDOWS", True)

    def enter_patch(self, name, *args, **kwargs):
        p = patch.object(storage, name, *args, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def create_model(self):
        data = b"model weights"
        digest = hashlib.sha256(data).hexdigest()
        self.blob = Path("blobs", "sha256-" + digest)
        self.manifest = Path("manifests", "registry.ollama.ai", "library", "qwen3", "8b")
        (self.old / self.blob.parent).mkdir(parents=True)
        (self.old / self.manifest.parent).mkdir(parents=True)
        (self.old / self.blob).write_bytes(data)
        (self.old / self.manifest).write_text(json.dumps({"layers": [{"digest": "sha256:" + digest}]}))

    def switch(self, copy=True, notify=None):
        storage.switch_folder(self.old, self.new, copy, self.stop, notify or self.events.append)

    def test_select_unpopulated_drive_before_install(self):
        self.switch(False)
        self.save.assert_called_once_with(self.new)
        self.assertFalse(self.old.exists())
        self.assertEqual(list(self.new.iterdir()), [])

    def test_verified_copy_keeps_originals_and_skips_partial_downloads_and_keys(self):
        self.create_model()
        (self.old / "id_ed25519").write_bytes(b"fixture")
        (self.old / "blobs" / "sha256-partial-0").write_bytes(b"partial")
        self.switch()
        self.save.assert_called_once_with(self.new)
        self.assertEqual({p.relative_to(self.new) for p in self.new.rglob("*") if p.is_file()},
                         {self.manifest, self.blob})
        for relative in (self.blob, self.manifest):
            self.assertEqual((self.new / relative).read_bytes(), (self.old / relative).read_bytes())
        self.assertIn("100%", self.events[-1])
        self.folder.return_value = self.new
        storage.switch_folder(self.new, self.old, False, self.stop, self.events.append)
        self.save.assert_called_with(self.old)

    def test_insufficient_space_before_copy(self):
        self.create_model()
        self.enter_patch("_free", return_value=1)
        with self.assertRaisesRegex(ValueError, "свободно"):
            self.switch()
        self.save.assert_not_called()
        self.assertEqual(list(self.new.iterdir()), [])

    def test_corruption_stops_copy(self):
        self.create_model()
        (self.old / self.blob).write_bytes(b"broken")
        with self.assertRaisesRegex(ValueError, "контрольная сумма"):
            self.switch()
        self.save.assert_not_called()
        self.assertEqual(list(self.new.iterdir()), [])
        self.assertTrue((self.old / self.manifest).exists())

    def test_incomplete_model_does_not_replace_active_folder(self):
        self.create_model()
        (self.old / self.manifest).write_text(json.dumps({"layers": [{"digest": "sha256:" + "f" * 64}]}))
        with self.assertRaisesRegex(ValueError, "отсутствуют файлы"):
            self.switch()
        self.save.assert_not_called()
        self.assertEqual(list(self.new.iterdir()), [])

    def test_cancel_during_copy_cleans_only_staging(self):
        self.create_model()
        with self.assertRaises(InterruptedError):
            self.switch(notify=lambda text: self.stop.set())
        self.save.assert_not_called()
        self.assertTrue((self.old / self.blob).exists())
        self.assertEqual(list(self.new.iterdir()), [])

    def test_refuse_nonempty_overlapping_or_changed_storage(self):
        self.create_model()
        self.new = self.old / "nested"
        self.new.mkdir()
        with self.assertRaisesRegex(ValueError, "вне прежнего"):
            self.switch()
        self.new = self.root / "Другой диск"
        file = self.new / "important"
        file.write_text("unchanged")
        for mode in (False, True):
            with self.assertRaises(ValueError):
                self.switch(mode)
        self.assertEqual(file.read_text(), "unchanged")
        self.new = self.root / "empty"
        self.new.mkdir()
        with self.assertRaisesRegex(ValueError, "изменились"):
            self.switch(notify=lambda _: (self.old / self.manifest.parent / "another").write_text("added"))
        self.save.assert_not_called()
        self.assertEqual(list(self.new.iterdir()), [])

    def test_server_mismatch_and_unconfirmed_folder_prevent_pull(self):
        self.folder.return_value = self.new
        actual = self.enter_patch("server_folder", return_value=self.old)
        with patch("ollama_profile.installed", return_value=set()), patch("ollama_profile._pull") as pull, \
                patch("ollama_profile.detect", return_value=(dict(chat="qwen3:8b"), "hardware")), \
                patch("ollama_profile.offline.active", return_value=False):
            for actual.return_value in (self.old, None):
                with self.assertRaisesRegex(RuntimeError, "Полностью закрой"):
                    ollama_profile.prepare(URL, False, False, self.stop.is_set, self.events.append)
            pull.assert_not_called()

    def test_only_missing_models_counted_and_rechecked(self):
        self.folder.return_value = self.new
        actual = self.enter_patch("server_folder", return_value=self.new)
        self.enter_patch("_free", return_value=5_000_000_000)
        with self.assertRaisesRegex(RuntimeError, "Недостаточно места"):
            storage.check_download(URL, ["qwen3:14b", "qwen2.5-coder:7b"], self.events.append)
        storage.check_download(URL, ["qwen2.5-coder:7b"], self.events.append)
        self.assertIn(str(self.new), self.events[-1])
        self.assertIn("4.7", self.events[-1])
        self.assertIn("использует эту папку", storage.inspect_folder(URL))
        actual.return_value = self.old
        self.assertIn(str(self.old), storage.inspect_folder(URL))

    def test_ollama_desktop_existing_location_without_user_variable(self):
        self.folder.return_value = None
        self.enter_patch("server_folder", return_value=self.new)
        self.assertEqual(storage.source_folder(URL), self.new)
        space = self.enter_patch("_free", return_value=20_000_000_000)
        storage.check_download(URL, ["qwen3:8b"], self.events.append)
        space.assert_called_once_with(self.new)

    def test_current_user_listener_and_configured_port_only(self):
        ps = Mock(CONN_LISTEN="LISTEN", Error=RuntimeError)
        ps.net_connections.return_value = [SimpleNamespace(status="LISTEN", pid=42,
            laddr=SimpleNamespace(ip="127.0.0.1", port=11434))]
        ps.Process.return_value.name.return_value = "ollama.exe"
        ps.Process.return_value.environ.return_value = {"OLLAMA_MODELS": str(self.new)}
        self.enter_patch("psutil", ps)
        self.assertIsNone(storage.server_folder("http://example.org"))
        self.assertIsNone(storage.server_folder("http://localhost:5678"))
        self.assertEqual(storage.server_folder(URL), self.new)
        ps.Process.return_value.name.return_value = "other.exe"
        self.assertIsNone(storage.server_folder(URL))
        ps.Process.return_value.environ.assert_called_once()


class WindowsSettingsTests(unittest.TestCase):
    def test_persistent_setting_is_user_scoped_and_explorer_is_notified(self):
        path = Path.home() / "Мои модели"
        reg = MagicMock()
        reg.QueryValueEx.return_value = (str(path), reg.REG_SZ)
        with patch.dict(sys.modules, winreg=reg), patch.object(storage, "WINDOWS", True), \
                patch.object(storage.ctypes, "windll", create=True) as dlls:
            storage._save_folder(path)
            reg.CreateKeyEx.assert_called_once_with(reg.HKEY_CURRENT_USER, "Environment", 0, reg.KEY_SET_VALUE)
            reg.SetValueEx.assert_called_once_with(reg.CreateKeyEx.return_value.__enter__.return_value,
                                                   "OLLAMA_MODELS", 0, reg.REG_SZ, str(path))
            dlls.user32.SendMessageTimeoutW.assert_called_once()
            self.assertEqual(storage.configured_folder(), path)

    def test_cancel_folder_picker_has_no_effect(self):
        ui = ModelSettingsMixin()
        ui.root = Mock()
        ui.ollama_url_var = Mock()
        ui.ollama_url_var.get.return_value = URL
        with patch("model_settings_interface.source_folder", return_value=Path.home()), \
                patch("model_settings_interface.filedialog.askdirectory", return_value="") as choose, \
                patch("model_settings_interface.messagebox.askokcancel") as confirm, \
                patch("model_settings_interface.switch_folder") as switch:
            ui.storage_action(False)
            choose.assert_called_once()
            confirm.assert_not_called()
            switch.assert_not_called()
        self.assertIsNone(getattr(ui, "_storage_cancel", None))

    def test_declined_change_and_busy_download(self):
        ui = ModelSettingsMixin()
        ui.root = Mock()
        ui.ollama_url_var = Mock()
        ui.ollama_url_var.get.return_value = URL
        ui.storage_status_var = Mock()
        with patch("model_settings_interface.filedialog.askdirectory", return_value=str(Path.home())) as choose, \
                patch("model_settings_interface.source_folder", return_value=Path.home() / ".ollama" / "models"), \
                patch("model_settings_interface.messagebox.askokcancel", return_value=False), \
                patch("model_settings_interface.switch_folder") as switch:
            ui._profile_cancel = threading.Event()
            ui.storage_action(False)
            choose.assert_not_called()
            ui._profile_cancel = None
            ui.storage_action(True)
            choose.assert_called_once()
            switch.assert_not_called()
