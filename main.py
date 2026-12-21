#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ISH — настраиваемый настольный ИИ-помощник для Windows 10/11.

Основное окно использует PySide6. Классический режим доступен через --legacy-tk.
Для чтения PDF и DOCX поддерживаются необязательные пакеты pypdf и python-docx.
"""
from __future__ import annotations

# Standard library
import atexit
import ctypes
import faulthandler
import json
import multiprocessing

# PyInstaller dispatches pool workers here, before any UI or startup handlers run.
if __name__ == "__main__":
    multiprocessing.freeze_support()

import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import traceback
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, ttk
from ui_dialogs import messagebox, simpledialog
from typing import Any

# Keep a native-crash stack trace even when a frozen Windows process terminates
# with an access violation before Python can show a normal exception dialog.
_NATIVE_CRASH_LOG_HANDLE = None
_NATIVE_CRASH_LOG_ENABLED = False


def _close_native_crash_log() -> None:
    """Disable the owned faulthandler target and close its file at process exit."""
    global _NATIVE_CRASH_LOG_HANDLE, _NATIVE_CRASH_LOG_ENABLED
    handle = _NATIVE_CRASH_LOG_HANDLE
    if handle is None:
        return
    if _NATIVE_CRASH_LOG_ENABLED:
        try:
            if faulthandler.is_enabled():
                faulthandler.disable()
        except Exception:
            pass
    _NATIVE_CRASH_LOG_ENABLED = False
    try:
        handle.flush()
    except Exception:
        pass
    try:
        handle.close()
    except Exception:
        pass
    _NATIVE_CRASH_LOG_HANDLE = None


try:
    _crash_log_root = Path(os.environ.get("APPDATA") or Path.home()) / "ISH"
    _crash_log_root.mkdir(parents=True, exist_ok=True)
    _crash_log_path = _crash_log_root / "startup_crash.log"
    if _crash_log_path.exists() and _crash_log_path.stat().st_size > 1_000_000:
        _crash_log_path.replace(_crash_log_path.with_suffix(".previous.log"))
    _NATIVE_CRASH_LOG_HANDLE = _crash_log_path.open("a", encoding="utf-8")
    _NATIVE_CRASH_LOG_HANDLE.write(
        f"\n--- ISH startup {datetime.now().astimezone().isoformat()} ---\n"
    )
    _NATIVE_CRASH_LOG_HANDLE.flush()
    faulthandler.enable(file=_NATIVE_CRASH_LOG_HANDLE, all_threads=True)
    _NATIVE_CRASH_LOG_ENABLED = True
    atexit.register(_close_native_crash_log)
except Exception:
    _close_native_crash_log()

# Lightweight test entry point: avoid importing the desktop application in Sandbox mode.
if __name__ == "__main__" and len(sys.argv) >= 4 and sys.argv[1] == "--run-proposal-tests":
    from improvement_testing import run_proposal_tests_cli
    raise SystemExit(run_proposal_tests_cli(sys.argv[2], sys.argv[3]))

# Required encryption dependency; keep imports explicit for PyInstaller analysis.
from cryptography import __version__ as CRYPTOGRAPHY_VERSION
from cryptography.exceptions import InvalidTag as _CryptoInvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM as _CryptoAESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt as _CryptoScrypt

# Core desktop interface, memory and plugin services.
from avatar_widget import AvatarWindow
from auto_memory import extract_memory_candidate
from context_engine import trim_conversation_context
from conversation_store import Store, load_json, now_iso, pretty_time
from intelligent_memory import (
    MEMORY_CONTEXT_END,
    MEMORY_CONTEXT_START,
    add_or_update_memory,
    edit_memory_entry as edit_memory_record,
    merge_memory_data,
    normalize_memory_metadata,
    select_memory_records,
)
from plugin_manager import PluginManager
from resource_governor import ResourceGovernor
from secure_storage import DATA_BLOB, dpapi_transform, protect_api_key, unprotect_api_key, unprotect_github_pr_token

# Backup and cloud storage integrations.
from backup_cloud import (
    BackupEncryptionError,
    decrypt_backup_file,
    encrypt_backup_file,
    sha256_file as backup_sha256_file,
)
from backup_manager import (
    copy_verified_backups,
    create_backup,
    inspect_backup,
    maybe_create_daily_backup,
    restore_backup,
)
from cloud_sync import (
    CloudSyncError,
    SupabaseCloudClient,
    decrypt_vault,
    delete_protected_session,
    encrypt_vault,
    load_protected_session,
    save_protected_session,
    snapshot_digest,
)
from google_drive_sync import (
    GoogleDriveError,
    GoogleDriveVaultClient,
    backup_file_md5,
)
from supabase_backup import (
    MAX_SUPABASE_FILE_BYTES,
    SupabaseBackupClient,
    SupabaseBackupError,
)

# Self-development, dependency analysis and safe proposal delivery.
from background_developer import run_background_development
from github_pr import (
    GitHubProposalError,
    create_draft_pull_request,
    create_draft_pull_request_from_bundle,
    find_matching_tested_proposal_bundle,
)
from improvement_delivery import (
    build_improvement_chat_context,
    default_install_root,
    ensure_install_layout,
    load_chat_improvement_ideas,
    resolve_install_layout,
    resolve_updates_directory,
    save_change_bundle,
    save_chat_improvement_idea,
    save_improvement_suggestions,
    save_multi_change_bundle,
)
from improvement_testing import test_change_bundle
from module_dependency_analyzer import (
    analyze_module_dependencies,
    build_architecture_intelligence_context,
    build_dependency_context,
    build_project_architecture_index,
    format_dependency_report,
    format_project_architecture_index,
)
from architecture_knowledge import (
    format_recent_architecture_lessons,
    refresh_architecture_knowledge,
)
from self_improvement import (
    MAX_SELF_IMPROVEMENT_CONTEXT_CHARS,
    apply_multi_file_unified_diff,
    apply_patch_with_backup,
    apply_unified_diff,
    build_model_source_context,
    build_multi_file_repair_context,
    editable_project_files,
    editable_test_files,
    extract_unified_diff,
    generate_validated_multi_file_unified_diff,
    generate_validated_unified_diff,
    parse_improvement_suggestions,
    project_dir,
    related_test_path,
    split_multi_file_unified_diff,
)

# Updates, voice input/output, desktop control and online research.
from temporary_storage import configure_temporary_storage, get_temp_directory, resolve_container_root
from updater import check_latest_release, download_verified_update
from updater_helper import (
    cleanup_old_application_copies,
    delete_application_copy,
    ensure_install_dir_writable,
    install_from_source,
    launch_windows_directory_replacement,
    resolve_install_dir,
    scan_application_copies,
    sha256_file,
    user_install_dir,
    validate_app_directory,
)
from voice_assistant import listen_once, speak_text, unload_piper_voice
from voice_manager import (
    VOICE_CATALOG,
    delete_voice,
    download_voice,
    installed_voice_ids,
    is_voice_installed,
    voice_label,
    voice_paths,
)
from web_research import (
    ResearchError,
    ResearchLibrary,
    format_research_digest,
    search_and_fetch,
)
from windows_control import handle_voice_command, launch_app, open_known_folder
from windows_sandbox import (
    get_windows_sandbox_status,
    record_windows_sandbox_install,
    request_windows_sandbox_install,
    wait_for_install_result,
)

# ISHApp feature modules — extracted methods keep their API through mixins.
import app_configuration as _app_configuration
import app_helpers as _app_helpers
import app_initialization_interface as _app_initialization_interface
import app_lifecycle_interface as _app_lifecycle_interface
import app_runtime as _app_runtime
import app_startup as _app_startup
import backup_interface as _backup_interface
import chat_interface as _chat_interface
import cloud_interface as _cloud_interface
import memory_interface as _memory_interface
import model_settings_interface as _model_settings_interface
import plugin_interface as _plugin_interface
import research_interface as _research_interface
import self_improvement_interface as _self_improvement_interface
import settings_interface as _settings_interface
import ui_components as _ui_components
import ui_pages_interface as _ui_pages_interface
import ui_theme_interface as _ui_theme_interface
import update_interface as _update_interface
import voice_interface as _voice_interface

APP_NAME = _app_configuration.APP_NAME
APP_VERSION = _app_configuration.APP_VERSION
MAX_CONTEXT_MESSAGES = _app_configuration.MAX_CONTEXT_MESSAGES
MAX_ATTACHMENT_CHARS = _app_configuration.MAX_ATTACHMENT_CHARS
LEGACY_UPDATE_REPOSITORIES = _app_configuration.LEGACY_UPDATE_REPOSITORIES
migrate_update_repository = _app_configuration.migrate_update_repository
migrate_assistant_name = _app_configuration.migrate_assistant_name
user_data_dir = _app_configuration.user_data_dir
default_backup_directory = _app_configuration.default_backup_directory
DATA_DIR = _app_configuration.DATA_DIR
CONFIG_PATH = _app_configuration.CONFIG_PATH
DB_PATH = _app_configuration.DB_PATH
CLOUD_SESSION_PATH = _app_configuration.CLOUD_SESSION_PATH
GOOGLE_DRIVE_SESSION_PATH = _app_configuration.GOOGLE_DRIVE_SESSION_PATH
BACKUP_UPLOAD_QUEUE_PATH = _app_configuration.BACKUP_UPLOAD_QUEUE_PATH
BACKUP_SUPABASE_UPLOAD_QUEUE_PATH = _app_configuration.BACKUP_SUPABASE_UPLOAD_QUEUE_PATH
LEGACY_DATA_DIR = _app_configuration.LEGACY_DATA_DIR
DEFAULT_CONFIG = _app_configuration.DEFAULT_CONFIG

resource_path = _app_helpers.resource_path
prepare_source_workspace = _app_helpers.prepare_source_workspace
atomic_json_save = _app_helpers.atomic_json_save
normalize_url = _app_helpers.normalize_url
post_json = _app_helpers.post_json
extract_openai_content = _app_helpers.extract_openai_content
read_attachment = _app_helpers.read_attachment

confirm_update_startup = _app_startup.confirm_update_startup
_handle_update_confirmation_args = _app_startup._handle_update_confirmation_args
_packaged_import_self_test = _app_startup._packaged_import_self_test
main = _app_startup.main
PurpleCheckbox = _ui_components.PurpleCheckbox
class ISHApp(
    _app_initialization_interface.ApplicationInitializationMixin,
    _ui_theme_interface.UIThemeMixin,
    _ui_pages_interface.UIPageMixin,
    _chat_interface.ChatInterfaceMixin,
    _research_interface.ResearchInterfaceMixin,
    _cloud_interface.CloudInterfaceMixin,
    _settings_interface.SettingsInterfaceMixin,
    _backup_interface.BackupInterfaceMixin,
    _voice_interface.VoiceInterfaceMixin,
    _memory_interface.MemoryInterfaceMixin,
    _plugin_interface.PluginInterfaceMixin,
    _self_improvement_interface.SelfImprovementInterfaceMixin,
    _update_interface.UpdateInterfaceMixin,
    _model_settings_interface.ModelSettingsMixin,
    _app_lifecycle_interface.AppLifecycleMixin,
):
    """Backward-compatible public application class; implementations live in feature mixins."""


# Only startup needs names owned by the entry point itself. CI also checks
# the bytecode of every feature module for undeclared dependencies.
_FEATURE_MODULE_BINDING_REPORT = _app_runtime.bind_main_globals(
    globals(),
    _app_configuration, _app_helpers, _app_initialization_interface,
    _app_lifecycle_interface, _app_startup, _backup_interface, _chat_interface,
    _cloud_interface, _memory_interface, _model_settings_interface,
    _plugin_interface, _research_interface, _self_improvement_interface,
    _settings_interface, _ui_pages_interface, _ui_theme_interface,
    _update_interface, _voice_interface,
    declared={_app_startup: ("ISHApp", "_NATIVE_CRASH_LOG_HANDLE")},
)

def _packaged_ui_smoke_test() -> int:
    """Exercise real Tk widgets and both supported section content layouts."""
    root = None
    try:
        root = tk.Tk()
        root.withdraw()
        palette = {
            "bg": "#090E1B", "panel": "#151F34",
            "border": "#293650", "accent": "#A78BFA",
            "text": "#F1F2FF",
        }

        grid_parent = tk.Frame(root)
        grid_parent.pack(fill="both", expand=True)
        grid_section = _ui_components.ModernSection(
            grid_parent, text="ISH grid layout", palette=palette,
        )
        grid_section.grid(row=0, column=0, sticky="nsew")
        tk.Label(grid_section, text="Grid content").grid(
            row=0, column=0, sticky="w",
        )
        grid_parent.grid_columnconfigure(0, weight=1)

        pack_parent = tk.Frame(root)
        pack_parent.pack(fill="both", expand=True)
        pack_section = _ui_components.ModernSection(
            pack_parent, text="ISH pack layout", palette=palette,
        )
        pack_section.pack(fill="both", expand=True)
        tk.Label(pack_section, text="Pack content").pack(anchor="w")

        root.update_idletasks()
        grid_section.set_palette({
            **palette, "panel": "#1B2942", "accent": "#B69CFF",
        })
        root.update_idletasks()
        return 0
    except Exception:
        traceback.print_exc()
        return 74
    finally:
        if root is not None:
            try:
                root.destroy()
            except tk.TclError:
                pass


def _packaged_startup_smoke_test() -> int:
    """Run the real packaged application initialization in an isolated profile."""
    root = None
    app = None
    try:
        container_value = os.environ.get("ISH_SMOKE_TEST_CONTAINER", "").strip()
        if not container_value:
            raise RuntimeError("ISH_SMOKE_TEST_CONTAINER was not provided by the test runner.")
        container_root = Path(container_value).expanduser().resolve()
        smoke_config = dict(DEFAULT_CONFIG)
        smoke_config.update({
            "install_root_dir": str(container_root),
            "install_dir": str(container_root / "App"),
            "updates_dir": str(container_root / "Updates"),
            "install_dir_user_selected": True,
            "research_auto_user_configured": True,
            "research_auto_enabled": False,
            "research_limits_user_configured": True,
            "cloud_auto_sync_user_configured": True,
            "cloud_auto_sync": False,
            "auto_backup_enabled": False,
            "auto_update_check": False,
            "self_improve_auto_enabled": False,
            "plugins_enabled": False,
        })
        atomic_json_save(CONFIG_PATH, smoke_config)
        configure_temporary_storage(
            config=smoke_config,
            config_path=CONFIG_PATH,
            running_path=Path(sys.executable).resolve(),
            source_root=Path(__file__).resolve().parent,
        )
        if os.name == "nt":
            try:
                shell32 = ctypes.windll.shell32
                shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [ctypes.c_wchar_p]
                shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
                shell32.SetCurrentProcessExplicitAppUserModelID(
                    "MrNike227.ISH.StartupSmokeTest"
                )
            except Exception:
                pass
        workspace = prepare_source_workspace()
        for module in ("main.py", "qt_app.py", "qt_tasks.py", "qt_workshop.py", "qt_chat.py", "ai_router.py", "architecture_knowledge.py", "workspace_store.py", "chat_tools.py",
                       "autonomous_skills.py", "autonomous_build.py", "autonomous_development.py", "autonomy_interface.py",
                       "development_roles.py", "evolution_memory.py", "ollama_profile.py", "ollama_storage.py",
                       "improvement_target.py", "update_window.py", "code_edits.py",
                       "discord_link.py", "discord_project.py", "discord_runtime.py", "discord_studio.py"):
            if not (workspace / module).is_file():
                raise RuntimeError(f"Missing packaged source file: {module}")

        root = tk.Tk()
        root.geometry("1000x700+0+0")
        app = ISHApp(root)
        # BUILD_EXE ships the win-x64 Tk extension for classic mode.
        if sys.platform == "win32" and getattr(sys, "frozen", False):
            root.tk.call("package", "present", "tkdnd")
        _handle_update_confirmation_args(root)
        root.update_idletasks()
        if sys.platform == "win32":
            # Check the button in the running Windows build, including the settings shortcut.
            app.show_page("settings")
            root.update()
            app.settings_nav_buttons["cloud"].invoke()
            app.cloud_tabs.select(2)
            root.update()
            if not app.settings_canvases["backups"].winfo_viewable():
                raise RuntimeError("Backup settings are not visible in the cloud tab.")
            app.settings_nav_buttons["ollama"].invoke()
            root.update()
            button = app.storage_choose
            canvas = app.settings_canvases["ollama"]
            x = button.winfo_rootx() - canvas.winfo_rootx()
            y = button.winfo_rooty() - canvas.winfo_rooty()
            if (button.cget("text") != "Папка моделей Ollama" or not button.winfo_ismapped()
                    or not button.instate(["!disabled"]) or not button.cget("command")
                    or not 0 <= x <= canvas.winfo_width() - button.winfo_width()
                    or not 0 <= y <= canvas.winfo_height() - button.winfo_height()):
                raise RuntimeError("Ollama model folder button is missing or inaccessible in Settings.")
            app.show_page("workspace")
            studio = app.workspace.discord
            app.workspace.tabs.select(studio.host)
            root.update()
            visible = studio.tabs if studio.project else studio.intro
            if not visible.winfo_ismapped() or studio.runner is not None:
                raise RuntimeError("Discord studio did not open in its initial state.")
            app.workspace.tabs.select(0)
            app.show_page("chat")
        # Exercise the normal Tk event queue, map/configure handlers and delayed
        # title-bar/icon initialization before exiting the test process.
        root.after(1200, root.quit)
        root.mainloop()
        return 0
    except Exception:
        # PyInstaller --windowed has no stderr. The release job reads this file.
        if _NATIVE_CRASH_LOG_HANDLE is not None:
            traceback.print_exc(file=_NATIVE_CRASH_LOG_HANDLE)
            _NATIVE_CRASH_LOG_HANDLE.flush()
        if sys.stderr is not None:
            traceback.print_exc()
        return 75
    finally:
        if app is not None:
            try:
                app.on_close()
            except Exception:
                try:
                    app.resource_governor.stop()
                except Exception:
                    pass
                try:
                    app.store.close()
                except Exception:
                    pass
        elif root is not None:
            try:
                root.destroy()
            except tk.TclError:
                pass



def _run_desktop_application() -> None:
    """Persist ordinary Python startup exceptions in windowed EXE builds."""
    try:
        if "--legacy-tk" in sys.argv:
            main()
        else:
            from qt_app import run_qt
            run_qt()
    except BaseException:
        if _NATIVE_CRASH_LOG_HANDLE is not None:
            try:
                _NATIVE_CRASH_LOG_HANDLE.write(
                    f"\n{datetime.now().astimezone().isoformat()}  "
                    "UNHANDLED PYTHON STARTUP EXCEPTION\n"
                )
                traceback.print_exc(file=_NATIVE_CRASH_LOG_HANDLE)
                _NATIVE_CRASH_LOG_HANDLE.flush()
            except Exception:
                pass
        raise


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--self-test-startup":
        status = _packaged_startup_smoke_test()
        if not status:
            try:
                from qt_app import run_qt
                run_qt(smoke=True)
            except Exception:
                if _NATIVE_CRASH_LOG_HANDLE is not None:
                    traceback.print_exc(file=_NATIVE_CRASH_LOG_HANDLE)
                    _NATIVE_CRASH_LOG_HANDLE.flush()
                if sys.stderr is not None:
                    traceback.print_exc()
                status = 76
        raise SystemExit(status)
    if len(sys.argv) >= 2 and sys.argv[1] == "--self-test-ui":
        raise SystemExit(_packaged_ui_smoke_test())
    if len(sys.argv) >= 2 and sys.argv[1] == "--self-test-imports":
        raise SystemExit(_packaged_import_self_test())
    _run_desktop_application()