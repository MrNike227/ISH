# -*- coding: utf-8 -*-
"""Application startup, updater handshakes and packaged runtime smoke tests."""
from __future__ import annotations

import ctypes
import os
import sys
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM as _CryptoAESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt as _CryptoScrypt

from app_configuration import APP_VERSION, CONFIG_PATH, DATA_DIR, DEFAULT_CONFIG
from app_helpers import atomic_json_save, prepare_source_workspace
from conversation_store import load_json
from improvement_delivery import default_install_root
from temporary_storage import configure_temporary_storage, get_temp_directory
from ui_dialogs import messagebox
from updater_helper import cleanup_old_application_copies, sha256_file


# Supplied by the entry point after the application class is constructed.
ISHApp: type | None = None
_NATIVE_CRASH_LOG_HANDLE = None


def confirm_update_startup(receipt_path: str, expected_version: str, expected_sha256: str, expected_target: str) -> tuple[bool, str]:
    """Confirm an updater launch only when version, executable path and hash match."""
    receipt = Path(receipt_path).expanduser().resolve()
    target = Path(expected_target).expanduser().resolve()
    try:
        actual_exe = Path(sys.executable).resolve()
        if not getattr(sys, "frozen", False):
            raise RuntimeError("Запустилась не автономная EXE-сборка.")
        if APP_VERSION != expected_version:
            raise RuntimeError(f"Запущена версия {APP_VERSION}, ожидалась {expected_version}.")
        if actual_exe != target:
            raise RuntimeError(f"Приложение запущено из {actual_exe}, ожидался путь {target}.")
        actual_hash = sha256_file(actual_exe)
        if actual_hash.lower() != expected_sha256.lower():
            raise RuntimeError("SHA-256 запущенного EXE не совпадает с загруженным файлом.")
        result = {
            "confirmed": True,
            "version": APP_VERSION,
            "target": str(actual_exe),
            "sha256": actual_hash.lower(),
            "message": "Новая версия успешно запущена и проверена.",
            "timestamp": datetime.now().astimezone().isoformat(),
        }
        atomic_json_save(receipt, result)
        return True, str(actual_exe)
    except Exception as exc:
        try:
            atomic_json_save(receipt, {
                "confirmed": False,
                "version": APP_VERSION,
                "target": str(Path(sys.executable).resolve()),
                "sha256": "",
                "message": str(exc),
                "timestamp": datetime.now().astimezone().isoformat(),
            })
        except Exception:
            pass
        return False, str(exc)


def _handle_update_confirmation_args(root, *, dialogs=None, schedule=None) -> None:
    """Process the private command line handshake passed by the Windows updater."""
    dialogs = dialogs or messagebox
    schedule = schedule or root.after
    confirmation = None
    _write_startup_checkpoint("checking update confirmation arguments and environment")
    if len(sys.argv) >= 6 and sys.argv[1] == "--confirm-update":
        confirmation = tuple(sys.argv[2:6])
        _write_startup_checkpoint("update confirmation command-line arguments received")
    elif all(os.environ.get(key) for key in (
        "MOYA_UPDATE_RECEIPT", "MOYA_UPDATE_VERSION",
        "MOYA_UPDATE_SHA256", "MOYA_UPDATE_TARGET",
    )):
        confirmation = (
            os.environ["MOYA_UPDATE_RECEIPT"],
            os.environ["MOYA_UPDATE_VERSION"],
            os.environ["MOYA_UPDATE_SHA256"],
            os.environ["MOYA_UPDATE_TARGET"],
        )
        _write_startup_checkpoint("update confirmation environment received")
    else:
        _write_startup_checkpoint("update confirmation environment is missing")
    if confirmation:
        receipt, version, expected_hash, target = confirmation

        def confirm() -> None:
            ok, detail = confirm_update_startup(receipt, version, expected_hash, target)
            if ok:
                dialogs.showinfo(
                    "Обновление подтверждено",
                    f"ISH версии {version} успешно установлена и запущена.\n\nФактический путь:\n{detail}",
                    parent=root,
                )

                # Search for legacy copies only after the updater has received a
                # valid startup receipt. A short delay lets its final backup cleanup
                # finish before this process inspects neighboring install folders.
                def start_old_version_cleanup() -> None:
                    def worker() -> None:
                        settings = load_json(CONFIG_PATH, DEFAULT_CONFIG)
                        if not isinstance(settings, dict) or not bool(
                            settings.get("auto_cleanup_old_versions", True)
                        ):
                            return
                        try:
                            result = cleanup_old_application_copies(
                                configured_install_dir=settings.get("install_dir") or Path(sys.executable).resolve().parent,
                                current_exe=Path(sys.executable).resolve(),
                                data_dir=DATA_DIR,
                            )
                            with (DATA_DIR / "update.log").open("a", encoding="utf-8") as log:
                                log.write(
                                    f"{datetime.now().astimezone().isoformat()}  "
                                    f"Автоочистка старых копий: найдено {result['found']}, "
                                    f"удалено {result['deleted']}, ошибок {len(result['errors'])}.\n"
                                )
                                for error in result["errors"][:10]:
                                    log.write(f"  {error}\n")
                        except Exception as exc:
                            try:
                                with (DATA_DIR / "update.log").open("a", encoding="utf-8") as log:
                                    log.write(f"{datetime.now().astimezone().isoformat()}  Ошибка автоочистки: {exc}\n")
                            except OSError:
                                pass

                    threading.Thread(target=worker, daemon=True).start()

                schedule(5000, start_old_version_cleanup)
            else:
                dialogs.showerror(
                    "Проверка обновления не пройдена",
                    f"Новая версия не прошла проверку. Установщик восстановит предыдущую версию.\n\nПричина: {detail}",
                    parent=root,
                )

        schedule(1200, confirm)
        return

    # If the helper rolled back, it leaves a failed receipt for the restored app.
    failure_receipt = get_temp_directory("updates") / "update_confirmation.json"
    previous = load_json(failure_receipt, {})
    if isinstance(previous, dict) and previous.get("confirmed") is False:
        try:
            failure_receipt.unlink(missing_ok=True)
        except OSError:
            pass
        reason = str(previous.get("message", "Неизвестная причина"))
        log_path = DATA_DIR / "update.log"

        def show_failure() -> None:
            details = (
                f"Предыдущая версия восстановлена.\n\n{reason}\n\n"
                f"Журнал установки\n{log_path}"
            )
            crash_log = DATA_DIR / "startup_crash.log"
            if crash_log.is_file():
                details += f"\n\nЖурнал запуска\n{crash_log}"
            dialogs.showwarning("Обновление отменено", details, parent=root)
        schedule(1200, show_failure)


def _packaged_import_self_test() -> int:
    """Fast, no-GUI smoke test for bundled native runtime and crypto imports."""
    try:
        # Do not let the CI runner's installed VC++ runtime mask missing files
        # in the one-file archive: verify the app-local runtime was extracted.
        if getattr(sys, "frozen", False):
            runtime_root = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent / "_internal"))
            required_runtime = ("vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll")
            missing_runtime = [name for name in required_runtime if not (runtime_root / name).is_file()]
            if missing_runtime:
                return 73

        # Force PyInstaller to include CFFI's native backend. Some runtime
        # dependencies load it dynamically, so static analysis can miss it.
        import cffi as _cffi  # noqa: F401
        import _cffi_backend  # noqa: F401

        salt = b"ISH-test-salt"
        key = _CryptoScrypt(salt=salt, length=32, n=2**14, r=8, p=1).derive(b"packaging-smoke-test")
        cipher = _CryptoAESGCM(key)
        nonce = b"\x01" * 12
        smoke_aad = f"{APP_VERSION}-smoke".encode("ascii")
        ciphertext = cipher.encrypt(nonce, b"ISH cryptography bundle OK", smoke_aad)
        plaintext = cipher.decrypt(nonce, ciphertext, smoke_aad)
        if plaintext != b"ISH cryptography bundle OK":
            return 71
        return 0
    except Exception:
        return 72


def _write_startup_checkpoint(stage: str) -> None:
    """Persist the last startup stage for diagnosing crashes in a frozen EXE."""
    handle = _NATIVE_CRASH_LOG_HANDLE
    if handle is None:
        return
    try:
        handle.write(
            f"{datetime.now().astimezone().isoformat()}  STARTUP: {stage}\n"
        )
        handle.flush()
    except Exception:
        pass


def main() -> None:
    _write_startup_checkpoint("app_startup.main entered")
    try:
        startup_config = load_json(CONFIG_PATH, {})
        if not isinstance(startup_config, dict):
            startup_config = {}
        _write_startup_checkpoint("configuration loaded")
        running_exe = Path(sys.executable).resolve() if getattr(sys, "frozen", False) else None
        if not str(startup_config.get("install_root_dir", "")).strip():
            startup_config["install_root_dir"] = str(
                default_install_root(
                    legacy_install_dir=startup_config.get("install_dir"),
                    running_exe=running_exe,
                )
            )
        configure_temporary_storage(
            config=startup_config,
            config_path=CONFIG_PATH,
            running_path=running_exe,
            source_root=Path(__file__).resolve().parent,
        )
        _write_startup_checkpoint("temporary storage configured")
    except Exception as exc:
        try:
            messagebox.showerror(
                "Временная папка контейнера",
                f"Не удалось подготовить временную папку на выбранном диске. "
                f"Системная папка TEMP не будет использоваться.\\n\\n{exc}",
            )
        except Exception:
            pass
        return
    if os.name == "nt":
        try:
            # A stable AppUserModelID helps Windows associate the high-resolution
            # executable/window icon with the same taskbar application across updates.
            shell32 = ctypes.windll.shell32
            shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [ctypes.c_wchar_p]
            shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
            shell32.SetCurrentProcessExplicitAppUserModelID("MrNike227.ISH.Desktop")
        except Exception:
            pass
    _write_startup_checkpoint("temporary storage ready; preparing source workspace")
    _write_startup_checkpoint("preparing source workspace")
    prepare_source_workspace()
    _write_startup_checkpoint("creating Tk root window")
    root = tk.Tk()
    _write_startup_checkpoint("constructing ISHApp interface")
    if ISHApp is None:
        raise RuntimeError("Для запуска приложения используйте main.py")
    app = ISHApp(root)
    if len(sys.argv) > 2 and sys.argv[1] == "--legacy-tk":
        page = sys.argv[2]
        app.show_page(page)
        if len(sys.argv) > 3 and page == "settings":
            app._jump_settings_to(sys.argv[3])
        elif len(sys.argv) > 3 and page == "workshop" and sys.argv[3] in app.workshop_tabs:
            app._show_workshop_tab(sys.argv[3])
    _write_startup_checkpoint("ISHApp interface constructed")
    _handle_update_confirmation_args(root)
    _write_startup_checkpoint("entering Tk main loop")
    root.mainloop()
    _write_startup_checkpoint("Tk main loop exited")
