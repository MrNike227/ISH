import hashlib
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path

from package_onedir import build_package, SHA256_CHUNK_BYTES
from updater import _extract_package, _safe_member_path, validate_app_folder
from updater_helper import (
    delete_application_copy,
    scan_application_copies,
    validate_app_directory,
    _directory_updater_script,
)


def write_fake_app(root: Path, version: str = "4.3.4") -> Path:
    app = root / "ISH"
    internal = app / "_internal"
    internal.mkdir(parents=True)
    content = {
        "ISH.exe": b"fake exe",
        "_internal/python311.dll": b"python dll",
        "_internal/vcruntime140.dll": b"runtime 1",
        "_internal/vcruntime140_1.dll": b"runtime 2",
        "_internal/msvcp140.dll": b"runtime 3",
    }
    entries = []
    for relative, data in content.items():
        path = app / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        entries.append({
            "path": relative, "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        })
    exe_hash = next(item["sha256"] for item in entries if item["path"] == "ISH.exe")
    manifest = {
        "schema": 1, "version": version, "entrypoint": "ISH.exe",
        "exe_sha256": exe_hash, "files": entries,
    }
    (app / "build_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return app


class OnedirUpdateTests(unittest.TestCase):
    def test_release_progress_validation_and_startup_receipt(self):
        import sys
        from unittest.mock import patch
        from app_configuration import APP_VERSION
        from app_startup import confirm_update_startup
        from updater import check_latest_release, download_verified_update

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            package = build_package(write_fake_app(root), root / "ISH.zip", APP_VERSION)
            checksum = root / "ISH.zip.sha256"
            release = {
                "tag_name": "v" + APP_VERSION,
                "assets": [{"name": p.name, "browser_download_url": p.as_uri()} for p in (package, checksum)],
            }
            with patch("updater._get", return_value=json.dumps(release).encode()):
                info = check_latest_release("MrNike227/ISH", "4.3.6")
                self.assertTrue(info["available"])
                self.assertFalse(check_latest_release("MrNike227/ISH", APP_VERSION)["available"])
                self.assertFalse(check_latest_release("MrNike227/ISH", "99.0.0")["available"])

            events = []
            stage = root / "staging"
            exe = download_verified_update(info, stage, progress=lambda *args: events.append(args))
            self.assertEqual(list(dict.fromkeys(e[0] for e in events)),
                             ["checksum", "download", "verify", "extract", "manifest"])
            size = package.stat().st_size
            self.assertIn(("download", size, size), events)
            self.assertTrue(any(phase == "extract" and done == total > 0 for phase, done, total in events))
            manifest = validate_app_directory(exe.parent, APP_VERSION)
            receipt = root / "receipt.json"
            with patch.object(sys, "frozen", True, create=True), patch.object(sys, "executable", str(exe)):
                for expected, digest, valid in (
                    (APP_VERSION, manifest["exe_sha256"], True),
                    ("0.0.0", manifest["exe_sha256"], False),
                    (APP_VERSION, "0" * 64, False),
                ):
                    ok, _ = confirm_update_startup(str(receipt), expected, digest, str(exe))
                    self.assertEqual(ok, valid)
                    self.assertEqual(json.loads(receipt.read_text(encoding="utf-8"))["confirmed"], valid)

            checksum.write_text("0" * 64, encoding="ascii")
            with self.assertRaisesRegex(RuntimeError, "Контрольная сумма"):
                download_verified_update(info, stage)
            self.assertEqual(list(stage.iterdir()), [exe.parent.parent])
            self.assertTrue(exe.exists())

    def test_short_download_is_removed_even_with_progress_enabled(self):
        from io import BytesIO
        from unittest.mock import Mock, patch
        from updater import _download_to

        response = BytesIO(b"partial")
        response.headers = {"Content-Length": "40"}
        with tempfile.TemporaryDirectory() as temp, patch("updater.urllib.request.urlopen", return_value=response):
            path = Path(temp) / "download.part"
            with self.assertRaises(RuntimeError):
                _download_to("https://example.test/ISH.zip", path, progress=Mock())
            self.assertFalse(path.exists())

    def test_background_update_check_respects_settings_and_recovers_from_failure(self):
        import queue
        from unittest.mock import Mock, patch
        from update_interface import UpdateInterfaceMixin

        app = UpdateInterfaceMixin()
        app._update_window = None
        app._update_check_pending = False
        app.update_status_var = Mock()
        app.events = queue.Queue()
        app.config = {"update_repo": "MrNike227/ISH", "auto_update_check": False}
        with patch("update_interface.threading.Thread") as thread, patch(
            "update_interface.check_latest_release", side_effect=OSError("сеть недоступна")
        ) as check:
            app._maybe_check_updates()
            app.config.update(auto_update_check=True, offline_mode=True)
            app._maybe_check_updates()
            thread.assert_not_called()
            app.config["offline_mode"] = False
            app._maybe_check_updates()
            app._maybe_check_updates()
            thread.assert_called_once()
            thread.call_args.kwargs["target"]()
            check.assert_called_once()
            event, payload = app.events.get_nowait()
            self.assertEqual(event, "update_error")
            app._on_update_error(payload)
            self.assertIn("сеть недоступна", app.update_status_var.set.call_args.args[0])
            self.assertFalse(app._update_check_pending)
            self.assertIsNone(app._update_window)
            app._maybe_check_updates()
            self.assertEqual(thread.call_count, 2)

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell and robocopy required")
    def test_windows_installer_confirms_or_restores_previous_copy(self):
        """Exercise the actual detached installer with disposable app folders."""
        import shutil
        import subprocess
        from app_configuration import APP_VERSION

        # A tiny stand-in for ISH.exe either confirms its own launch or exits early.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            (root / "Stub.cs").write_text(r'''
using System;
using System.IO;
using System.Web.Script.Serialization;
class Stub {
    public static void Main() {
        string receipt = Environment.GetEnvironmentVariable("MOYA_UPDATE_RECEIPT");
        if (String.IsNullOrEmpty(receipt)) return;
        if (Environment.GetEnvironmentVariable("PYINSTALLER_RESET_ENVIRONMENT") != "1") {
            Environment.Exit(7);
        }
        if (!File.Exists("confirm.txt")) Environment.Exit(-1073741819);
        var result = new {
            confirmed = true,
            version = Environment.GetEnvironmentVariable("MOYA_UPDATE_VERSION"),
            target = Environment.GetEnvironmentVariable("MOYA_UPDATE_TARGET"),
            sha256 = Environment.GetEnvironmentVariable("MOYA_UPDATE_SHA256")
        };
        System.Threading.Thread.Sleep(900);
        File.WriteAllText(receipt, new JavaScriptSerializer().Serialize(result));
        System.Threading.Thread.Sleep(500);
    }
}''', encoding="ascii")
            powershell = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass"]
            subprocess.run(powershell + [
                "-Command", "Add-Type -Path ./Stub.cs -ReferencedAssemblies System.Web.Extensions "
                            "-OutputType WindowsApplication -OutputAssembly ./Stub.exe -ErrorAction Stop",
            ], cwd=root, check=True, timeout=60)
            for confirm in (True, False):
                with self.subTest(confirm=confirm):
                    attempt = root / str(confirm)
                    staged = write_fake_app(attempt / "ISH_update_test")
                    target = attempt / "App"
                    target.mkdir()
                    for folder in (target, staged):
                        shutil.copyfile(root / "Stub.exe", folder / "ISH.exe")
                    (target / "previous.txt").write_text("old", encoding="ascii")
                    if confirm:
                        (staged / "confirm.txt").write_text("ok", encoding="ascii")
                    build_package(staged, attempt / "ISH.zip", APP_VERSION)
                    log = attempt / "update.log"
                    receipt = attempt / "receipt.json"
                    script = attempt / "Install.ps1"
                    script.write_text(_directory_updater_script(), encoding="utf-8-sig")
                    completed = subprocess.run(powershell + [
                        "-File", str(script), str(staged), str(target), "2147483647",
                        APP_VERSION, str(log), str(receipt),
                    ], cwd=attempt, timeout=90)
                    messages = log.read_text(encoding="utf-8-sig") if log.exists() else ""
                    self.assertEqual(completed.returncode, 0 if confirm else 1, messages)
                    self.assertIn("Окно установки отображено.", messages)
                    self.assertNotIn("Ошибка окна установки", messages)
                    self.assertNotIn("Не удалось показать окно установки", messages)
                    if confirm:
                        validate_app_directory(target, APP_VERSION)
                        self.assertFalse(staged.exists())
                        self.assertFalse(list(attempt.glob("App.previous.*")))
                        self.assertFalse(receipt.exists())
                    else:
                        self.assertIn("Предыдущая версия восстановлена и запущена", messages)
                        failure = json.loads(receipt.read_text(encoding="utf-8"))
                        self.assertFalse(failure["confirmed"])
                        self.assertIn("-1073741819 (0xC0000005)", failure["message"])
                        self.assertIn("-1073741819 (0xC0000005)", messages)
                        self.assertEqual((target / "previous.txt").read_text(), "old")
                        self.assertFalse((target / "build_manifest.json").exists())

    def test_large_package_download_streams_to_disk_and_checks_size(self):
        from unittest.mock import patch
        from io import BytesIO
        from updater import _download_to, DOWNLOAD_CHUNK_BYTES

        class FakeResponse:
            headers = {"Content-Length": "6"}
            def __init__(self):
                self.stream = BytesIO(b"abcdef")
                self.read_sizes = []
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return False
            def read(self, size=-1):
                self.read_sizes.append(size)
                return self.stream.read(size)

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "download.zip"
            response = FakeResponse()
            with patch("updater.urllib.request.urlopen", return_value=response):
                digest, size = _download_to("https://example.test/file", path, 10)
            self.assertEqual(response.read_sizes, [DOWNLOAD_CHUNK_BYTES, DOWNLOAD_CHUNK_BYTES])
            self.assertEqual(size, 6)
            self.assertEqual(path.read_bytes(), b"abcdef")
            self.assertEqual(digest, hashlib.sha256(b"abcdef").hexdigest())

    def test_stream_download_rejects_announced_oversized_content(self):
        from unittest.mock import patch
        from io import BytesIO
        from updater import _download_to

        class FakeResponse:
            headers = {"Content-Length": "100"}
            def __init__(self):
                self.stream = BytesIO(b"small")
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return False
            def read(self, size=-1):
                return self.stream.read(size)

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "download.zip"
            with patch("updater.urllib.request.urlopen", return_value=FakeResponse()):
                with self.assertRaisesRegex(RuntimeError, "лимит"):
                    _download_to("https://example.test/file", path, 10)
            self.assertFalse(path.exists())

    def test_update_downloads_use_unique_staging_paths(self):
        import hashlib
        from unittest.mock import patch
        from updater import download_verified_update

        payload = b"unique update package"
        digest = hashlib.sha256(payload).hexdigest()
        package_paths = []

        def fake_download(_url, destination, _limit, *, progress=None):
            package_paths.append(destination)
            destination.write_bytes(payload)
            return digest, len(payload)

        def fake_extract(archive, destination, version, *, progress=None):
            self.assertEqual(archive.read_bytes(), payload)
            self.assertEqual(version, "4.3.4")
            app = destination / "ISH"
            app.mkdir()
            exe = app / "ISH.exe"
            exe.write_bytes(b"staged")
            return exe

        info = {
            "package_url": "https://example.test/ISH.zip",
            "checksum_url": "https://example.test/ISH.zip.sha256",
            "version": "4.3.4",
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "update_staging"
            with patch("updater._get", return_value=digest.encode("ascii")):
                with patch("updater._download_to", side_effect=fake_download):
                    with patch("updater._extract_package", side_effect=fake_extract):
                        first = download_verified_update(info, root)
                        second = download_verified_update(info, root)

            self.assertNotEqual(first.parent, second.parent)
            self.assertNotEqual(package_paths[0], package_paths[1])
            self.assertTrue(first.is_file())
            self.assertTrue(second.is_file())
            self.assertFalse(package_paths[0].exists())
            self.assertFalse(package_paths[1].exists())

    def test_update_replace_retries_transient_windows_file_lock(self):
        import os
        from unittest.mock import patch
        from updater import _replace_with_retry

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "update.part"
            destination = root / "update.zip"
            source.write_bytes(b"verified")
            real_replace = os.replace
            calls = []

            def flaky_replace(src, dst):
                calls.append((src, dst))
                if len(calls) < 3:
                    error = OSError("sharing violation")
                    error.winerror = 32
                    raise error
                return real_replace(src, dst)

            with patch("updater.os.replace", side_effect=flaky_replace):
                with patch("updater.time.sleep"):
                    _replace_with_retry(source, destination, attempts=4)

            self.assertEqual(len(calls), 3)
            self.assertEqual(destination.read_bytes(), b"verified")
            self.assertFalse(source.exists())

    def test_directory_updater_installs_directly_without_full_intermediate_copy(self):
        script = _directory_updater_script()
        self.assertIn("$stagedHash = VerifyFolder $StagedDir", script)
        self.assertIn("CopyDirectoryContents $TargetDir $BackupDir", script)
        self.assertIn("VerifyBackupCopy $TargetDir $BackupDir", script)
        self.assertIn("ClearDirectoryContents $TargetDir", script)
        self.assertIn("CopyDirectoryContents $StagedDir $TargetDir", script)
        self.assertIn("$ExeHash = VerifyFolder $TargetDir", script)
        self.assertIn("if ($ExeHash -ne $stagedHash)", script)
        self.assertNotIn("$TempDir", script)
        self.assertNotIn("$copiedHash", script)
        self.assertNotIn("Move-Item -LiteralPath $TargetDir -Destination $BackupDir", script)
        self.assertIn('$threads = [Math]::Max(8, [Math]::Min(32, [Environment]::ProcessorCount))', script)
        self.assertIn('("/MT:{0}" -f $threads)', script)
        self.assertNotIn("/MT:16", script)

    def test_successful_onedir_update_cleans_backup_and_staging_after_receipt(self):
        script = _directory_updater_script()
        receipt_check = script.index("if (-not $confirmed) {")
        self.assertIn("за 180 секунд", script[receipt_check:])
        backup_cleanup = script.index('Log "Резервная папка старой версии удалена: $BackupDir"')
        staging_cleanup = script.index("Remove-Item -LiteralPath $StagedDir -Recurse -Force")
        self.assertGreater(backup_cleanup, receipt_check)
        self.assertGreater(staging_cleanup, receipt_check)
        self.assertIn("Remove-Item -LiteralPath $BackupDir -Recurse -Force -ErrorAction Stop", script)
        self.assertIn("ISH_update_*", script)
        self.assertIn("ПРЕДУПРЕЖДЕНИЕ: не удалось удалить резервную папку", script)


    def test_onedir_confirmation_wait_logs_startup_diagnostics_and_has_bounded_timeout(self):
        script = _directory_updater_script()
        self.assertIn("$limit = (Get-Date).AddSeconds(180)", script)
        self.assertIn("$nextStartupDiagnostic = (Get-Date).AddSeconds(10)", script)
        self.assertIn("startup_crash.log", script)
        self.assertIn("Ожидание подтверждения: PID", script)
        self.assertIn("процесс остался запущен", script)
        self.assertIn("Новая версия не подтвердила запуск за 180 секунд", script)
        self.assertIn("if (-not $confirmed)", script)

    def test_ish_named_copy_is_found_in_ish_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            home, local, roaming = root / "home", root / "local", root / "roaming"
            home.mkdir(); local.mkdir(); roaming.mkdir()
            app = local / "ISH"
            internal = app / "_internal"
            internal.mkdir(parents=True)
            executable = app / "ISH.exe"
            executable.write_bytes(b"ISH")
            (internal / "python311.dll").write_bytes(b"runtime")
            results = scan_application_copies(
                current_exe=home / "active" / "ISH.exe",
                local_app_data=local, roaming_app_data=roaming, user_home=home,
            )
            self.assertIn(executable.resolve(), {Path(item["path"]) for item in results})

    def test_delete_ish_onedir_copy_removes_its_program_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app = root / "ISH"
            internal = app / "_internal"
            internal.mkdir(parents=True)
            executable = app / "ISH.exe"
            executable.write_bytes(b"ISH")
            (internal / "python311.dll").write_bytes(b"runtime")
            delete_application_copy(executable, current_exe=root / "current" / "ISH.exe")
            self.assertFalse(app.exists())

    def test_delete_ish_exe_preserves_unrelated_folder_files(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / "ISH"
            folder.mkdir()
            executable = folder / "ISH.exe"
            executable.write_bytes(b"ISH")
            notes = folder / "notes.txt"
            notes.write_text("user file", encoding="utf-8")
            delete_application_copy(executable)
            self.assertFalse(executable.exists())
            self.assertTrue(notes.is_file())
            self.assertTrue(folder.is_dir())

    def test_legacy_moyaishka_executable_is_not_recognized(self):
        from updater_helper import _looks_like_ish_executable
        for name in ("MoyaIshka.exe", "MoyaIshka_update.exe", "Моя ИИшка.exe"):
            with self.subTest(name=name):
                self.assertFalse(_looks_like_ish_executable(name))

    def test_deleting_copy_in_active_onedir_folder_never_removes_active_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            app = Path(temp) / "ISH"
            internal = app / "_internal"
            internal.mkdir(parents=True)
            active = app / "ISH.exe"
            active.write_bytes(b"active")
            duplicate = app / "ISH_update.exe"
            duplicate.write_bytes(b"duplicate")
            (app / "build_manifest.json").write_text(
                json.dumps({"entrypoint": "ISH.exe", "files": []}), encoding="utf-8"
            )
            delete_application_copy(duplicate, current_exe=active)
            self.assertTrue(active.is_file())
            self.assertTrue(app.is_dir())
            self.assertFalse(duplicate.exists())

    def test_download_extract_and_hash_buffers_are_bounded_for_fast_io(self):
        from updater import (
            DOWNLOAD_CHUNK_BYTES, FILE_HASH_CHUNK_BYTES,
            EXTRACT_CHUNK_BYTES, MAX_PACKAGE_BYTES,
        )
        from updater_helper import FILE_HASH_CHUNK_BYTES as INSTALL_HASH_CHUNK_BYTES

        self.assertEqual(MAX_PACKAGE_BYTES, 2 * 1024 * 1024 * 1024)
        self.assertEqual(DOWNLOAD_CHUNK_BYTES, 8 * 1024 * 1024)
        self.assertEqual(FILE_HASH_CHUNK_BYTES, 8 * 1024 * 1024)
        self.assertEqual(EXTRACT_CHUNK_BYTES, 4 * 1024 * 1024)
        self.assertEqual(INSTALL_HASH_CHUNK_BYTES, 8 * 1024 * 1024)
        self.assertEqual(SHA256_CHUNK_BYTES, 8 * 1024 * 1024)

    def test_archive_path_traversal_is_rejected(self):
        for path in ("../evil.txt", "ISH/../../evil.txt", "/ISH/file", "C:/evil.txt"):
            with self.subTest(path=path), self.assertRaises(RuntimeError):
                _safe_member_path(path)

    def test_archive_root_must_be_ish(self):
        for path in ("OtherApp/ISH.exe", "MoyaIshka/MoyaIshka.exe"):
            with self.subTest(path=path), self.assertRaisesRegex(RuntimeError, "корневую папку"):
                _safe_member_path(path)

    def test_folder_manifest_is_checked_file_by_file(self):
        with tempfile.TemporaryDirectory() as temp:
            app = write_fake_app(Path(temp))
            self.assertEqual(validate_app_folder(app, "4.3.4")["version"], "4.3.4")
            self.assertEqual(validate_app_directory(app, "4.3.4")["version"], "4.3.4")

    def test_unmanifested_runtime_dll_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            app = write_fake_app(Path(temp))
            (app / "_internal" / "unexpected.dll").write_bytes(b"unexpected")
            with self.assertRaisesRegex(RuntimeError, "лишние"):
                validate_app_folder(app, "4.3.4")
            with self.assertRaisesRegex(RuntimeError, "лишние"):
                validate_app_directory(app, "4.3.4")

    def test_tampered_file_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            app = write_fake_app(Path(temp))
            # Keep the byte count unchanged so this specifically exercises SHA-256.
            (app / "_internal/python311.dll").write_bytes(b"tamper dll")
            with self.assertRaisesRegex(RuntimeError, "Контрольная сумма"):
                validate_app_folder(app, "4.3.4")

    def test_extraction_validation_skips_redundant_payload_hash_pass(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as temp:
            app = write_fake_app(Path(temp))
            with patch("updater._sha256_file", side_effect=AssertionError("unexpected full hash pass")):
                manifest = validate_app_folder(app, "4.3.4", verify_hashes=False)
            self.assertEqual(manifest["version"], "4.3.4")

    def test_wrong_version_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            app = write_fake_app(Path(temp), "4.3.3")
            with self.assertRaisesRegex(RuntimeError, "Версия"):
                validate_app_folder(app, "4.3.4")

    def test_built_zip_extracts_to_staging_folder_and_validates(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = write_fake_app(root)
            output = root / "ISH.zip"
            build_package(source, output, "4.3.4")
            staged = _extract_package(output, root / "update_staging", "4.3.4")
            self.assertTrue(staged.is_file())
            self.assertTrue((staged.parent / "_internal/python311.dll").is_file())
            self.assertEqual(validate_app_folder(staged.parent, "4.3.4")["version"], "4.3.4")

    def test_duplicate_archive_entries_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = root / "bad.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("ISH/file.txt", "one")
                bundle.writestr("ISH/file.txt", "two")
            with self.assertRaisesRegex(RuntimeError, "повторяется путь"):
                _extract_package(archive, root / "stage", "4.3.4")


if __name__ == "__main__":
    unittest.main()
