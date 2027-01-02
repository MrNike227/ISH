# -*- coding: utf-8 -*-
"""Shared application helpers for source workspace, HTTP and attachments."""
from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from app_configuration import APP_VERSION, CONFIG_PATH, DATA_DIR, MAX_ATTACHMENT_CHARS
from conversation_store import load_json
from ocr_support import (
    ensure_ocr_model,
    is_valid_ocr_detector_model,
    is_valid_ocr_model,
    OCR_DET_MODEL_FILENAME,
    OCR_MODEL_FILENAME,
    recognize_text,
)
from temporary_storage import resolve_container_root


MAX_PNG_IMAGE_BYTES = 25 * 1024 * 1024
MAX_PNG_IMAGE_PIXELS = 25_000_000


def resource_path(name: str) -> Path:
    """Locate a bundled asset both in source and PyInstaller builds."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / name


def prepare_source_workspace() -> Path:
    """Expose editable project sources in a persistent folder for packaged builds."""
    if not getattr(sys, "frozen", False):
        source_root = Path(__file__).resolve().parent
        os.environ["ISH_PROJECT_DIR"] = str(source_root)
        os.environ["MOYA_PROJECT_DIR"] = str(source_root)  # legacy plugin compatibility
        return source_root
    container_root = resolve_container_root(
        config=load_json(CONFIG_PATH, {}),
        config_path=CONFIG_PATH,
        running_path=Path(sys.executable).resolve() if getattr(sys, "frozen", False) else None,
        source_root=Path(__file__).resolve().parent,
    )
    source_root = container_root / "Workspaces" / f"source_project_{APP_VERSION}"
    legacy_workspace = DATA_DIR / f"source_project_{APP_VERSION}"
    if not source_root.exists() and legacy_workspace.is_dir():
        source_root.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(legacy_workspace, source_root, symlinks=True)
        if (source_root / "main.py").is_file():
            shutil.rmtree(legacy_workspace, ignore_errors=True)
    source_root.parent.mkdir(parents=True, exist_ok=True)
    bundled_files = [
        "agent_workflow.py", "evaluation_center.py", "qt_evaluation.py", "startup_probe.py",
        "project_memory.py", "history_search.py", "development_context.py", "qt_agent.py",
        "tests/test_agent_workflow.py", "tests/test_evaluation_center.py", "tests/test_startup_probe.py",
        "tests/test_project_memory.py", "tests/test_history_search.py", "tests/test_development_context.py",
        "tests/test_verified_transaction.py", "tests/test_qt_agent.py", "tests/test_qt_popups.py",
        "PLAN_4.4.4_RU.md", "PLAN_4.4.5_RU.md",
        "disk_inventory.py", "disk_cleanup.py", "disk_programs.py", "disk_temporary.py", "disk_personal.py",
        "qt_disk.py", "tests/test_qt_disk.py", "tests/test_disk_cleanup.py", "tests/test_disk_programs.py",
        "tests/test_disk_temporary.py", "tests/test_disk_personal.py",
        "qt_comparison.py", "qt_development.py", "qt_drafts.py", "qt_health.py", "qt_inference.py",
        "qt_progress.py", "qt_session.py",
        "tests/test_qt_comparison.py", "tests/test_qt_development.py", "tests/test_qt_drafts.py",
        "tests/test_qt_inference.py", "tests/test_qt_transport.py", "tests/test_qt_progress.py",
        "tests/test_qt_health.py",
        "qt_app.py", "qt_runtime.py", "qt_diagnostics.py", "qt_tasks.py", "qt_style.py",
        "qt_chat.py", "qt_conversations.py", "qt_workspace.py", "qt_discord.py", "qt_memory.py",
        "qt_windows.py", "qt_research.py", "qt_workshop.py", "qt_autonomy.py", "workshop_service.py",
        "qt_settings.py", "qt_updates.py", "qt_backup.py",
        "tests/test_qt_chat.py", "tests/test_qt_settings.py", "tests/test_qt_workshop.py",
        "tests/test_qt_workspace.py", "tests/test_qt_features.py", "tests/test_qt_runtime.py",
        "discord_link.py", "discord_project.py", "discord_runtime.py", "discord_studio.py",
        "tests/test_discord_link.py", "tests/test_discord_bot.py", "tests/test_discord_runtime.py", "tests/test_discord_studio.py",
        "ai_router.py", "attachments.py", "chat_stream.py", "chat_tools.py", "offline.py", "workspace_store.py", "workspace_ui.py", "architecture_knowledge.py",
        "tests/test_ai_router.py", "tests/test_architecture_knowledge.py", "tests/test_chat_features.py", "tests/test_research_settings_shutdown.py",
        "main.py", "version_info.txt", "shared_knowledge.py", "ocr_support.py", "prepare_ocr_models.py", "conversation_store.py", "secure_storage.py", "app_runtime.py", "backup_interface.py", "chat_interface.py", "cloud_interface.py", "memory_interface.py", "plugin_interface.py", "research_interface.py", "self_improvement_interface.py", "settings_interface.py", "ui_components.py", "ui_dialogs.py", "update_interface.py", "update_window.py", "voice_interface.py", "app_configuration.py", "app_helpers.py", "app_startup.py", "app_initialization_interface.py", "app_lifecycle_interface.py", "model_settings_interface.py", "ui_pages_interface.py", "ui_theme_interface.py", "temporary_storage.py", "windows_control.py", "voice_assistant.py", "voice_manager.py", "auto_memory.py", "intelligent_memory.py", "backup_manager.py", "backup_cloud.py", "context_engine.py", "improvement_delivery.py", "github_pr.py",
        "avatar_widget.py", "plugin_manager.py", "code_edits.py", "self_improvement.py", "improvement_verification.py", "improvement_testing.py", "windows_sandbox.py", "background_developer.py", "module_dependency_analyzer.py", "updater.py",
        "updater_helper.py", "web_research.py", "cloud_sync.py", "google_drive_sync.py", "resource_governor.py", "supabase_backup.py", "requirements.txt", "requirements_voice.txt", "START.bat",
        "BUILD_EXE.bat", "prepare_python_runtime.py", "verify_pe_dependencies.py", "package_onedir.py", "TEST_WINDOWS10.ps1", "INSTALL_OPTIONAL_DOCS.bat", "INSTALL_VOICE.bat",
        "INSTALLER.iss", "README_RU.md", "SUPABASE_SETUP_RU.md", "SHARED_KNOWLEDGE_SETUP_RU.md", "GOOGLE_DRIVE_SETUP_RU.md", "CHANGELOG_RU.md", "PLAN_4.3.4_RU.md", "PLAN_4.3.5_RU.md", "PLAN_4.3.6_RU.md", "PLAN_4.3.7_RU.md", "PLAN_4.3.8_RU.md", "PLAN_4.3.9_RU.md", "PLAN_4.4.0_RU.md", "PLAN_4.4.1_RU.md", "PLAN_4.4.2_RU.md", "PLAN_4.4.3_RU.md", "licenses/APACHE-2.0.txt", "sql/shared_knowledge.sql", "LICENSE.txt", "THIRD_PARTY_NOTICES.md", "licenses/GPL-3.0.txt", "licenses/LGPL-3.0.txt",
        "app_icon.ico", "app_icon.png", "app_icon_256.png", "app_icon_128.png", "app_icon_64.png", "app_icon_32.png", "app_icon_16.png",
        "ollama_storage.py", "tests/test_ollama_storage.py",
        "ollama_profile.py", "tests/test_ollama_profile.py", "development_roles.py", "evolution_memory.py", "autonomous_skills.py", "autonomous_build.py", "autonomous_development.py", "autonomy_interface.py", "tests/test_autonomy.py", "tests/test_manual_cycle.py",
        "improvement_target.py", "tests/test_improvement_target.py", "project_review.py", "project_review_ui.py", "change_history.py", "regression_tests.py", "tests/test_project_review.py",
        "tests/test_shared_knowledge.py", "tests/test_core.py", "tests/test_secure_storage.py", "tests/test_improvement_verification.py", "tests/test_interface_modules.py", "tests/test_extensions.py", "tests/test_backup_manager.py", "tests/test_backup_cloud.py", "tests/test_context_engine.py", "tests/test_onedir_update.py", "tests/test_web_research.py", "tests/test_voice_manager.py", "tests/test_cloud_sync.py", "tests/test_resource_governor.py", "tests/test_google_drive_sync.py", "tests/test_build_release.py", "tests/test_improvement_delivery.py", "tests/test_improvement_testing.py", "tests/test_windows_sandbox.py", "tests/test_intelligent_memory.py", "tests/test_supabase_backup.py", "tests/test_background_developer.py", "tests/test_module_dependency_analyzer.py", "tests/test_github_pr.py", "tests/test_multi_file_diff_recovery.py", "tests/test_code_edits.py", "tests/test_import_organization.py", "tests/test_temporary_storage.py", "tests/test_png_ocr.py",
        "hooks/hook-cryptography.py", ".github/workflows/release.yml", "sql/supabase_setup.sql",
    ]
    # Repair incomplete workspaces without overwriting local edits.
    for relative in bundled_files:
        dest = source_root / relative
        if dest.exists() or dest.is_symlink() or dest.parent.is_symlink():
            continue
        src = resource_path(f"source_project/{relative}")
        if src.is_file():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
    os.environ["ISH_PROJECT_DIR"] = str(source_root)
    os.environ["MOYA_PROJECT_DIR"] = str(source_root)  # legacy plugin compatibility
    return source_root


def atomic_json_save(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
    temporary.replace(path)


def normalize_url(url: str) -> str:
    return url.strip().rstrip("/")


def post_json(url: str, payload: dict[str, Any], headers: dict[str, str] | None = None, timeout: int = 180) -> dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request_headers = {"Content-Type": "application/json", "User-Agent": f"ISH/{APP_VERSION}"}
    if headers:
        request_headers.update(headers)
    request = urllib.request.Request(url, data=body, headers=request_headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:1200]
        raise RuntimeError(f"HTTP {exc.code}: {detail or exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Нет соединения с сервером: {exc.reason}") from exc
    except TimeoutError as exc:
        raise RuntimeError("Сервер слишком долго не отвечает. Попробуйте ещё раз.") from exc
    try:
        result = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Сервер вернул некорректный JSON. Проверьте адрес API.") from exc
    if not isinstance(result, dict):
        raise RuntimeError("Сервер вернул неожиданный формат ответа.")
    return result


def extract_openai_content(data: dict[str, Any]) -> str:
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError("Неожиданный ответ API. Проверьте совместимость провайдера с Chat Completions.") from exc
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return "\n".join(str(part.get("text", "")) for part in content if isinstance(part, dict)).strip()
    return str(content).strip()


def _get_png_ocr_model_path() -> Path:
    """Prefer the model bundled into ISH; source mode caches it in the user profile."""
    packaged = resource_path(f"ocr_models/{OCR_MODEL_FILENAME}")
    packaged_detector = packaged.parent / OCR_DET_MODEL_FILENAME
    if is_valid_ocr_model(packaged) and is_valid_ocr_detector_model(packaged_detector):
        return packaged
    source_model = Path(__file__).resolve().parent / "build_runtime" / "ocr_models" / OCR_MODEL_FILENAME
    source_detector = source_model.parent / OCR_DET_MODEL_FILENAME
    if is_valid_ocr_model(source_model) and is_valid_ocr_detector_model(source_detector):
        return source_model
    appdata = Path(os.environ.get("APPDATA") or Path.home())
    return ensure_ocr_model(appdata / "ISH" / "ocr_models")


IMAGE_FORMATS = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".bmp": "BMP", ".webp": "WEBP"}
_PDF_LOCK = threading.Lock()  # PDFium is not thread-safe, even across documents.


def open_image(path: Path):
    from PIL import Image, ImageOps

    expected = IMAGE_FORMATS[path.suffix.lower()]
    if not path.is_file() or path.stat().st_size <= 0:
        raise RuntimeError("Изображение отсутствует или пусто.")
    if path.stat().st_size > MAX_PNG_IMAGE_BYTES:
        raise RuntimeError("Максимальный размер изображения — 25 МБ.")
    try:
        with Image.open(path) as source:
            if source.format != expected:
                raise RuntimeError(f"Формат файла не совпадает с расширением {expected}.")
            if source.width * source.height > MAX_PNG_IMAGE_PIXELS:
                raise RuntimeError("Размер изображения превышает лимит 25 мегапикселей.")
            source.load()
            return opaque_rgb(ImageOps.exif_transpose(source))
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"Файл повреждён или не может быть открыт: {exc}") from exc


def opaque_rgb(image):
    from PIL import Image

    if image.width * image.height > MAX_PNG_IMAGE_PIXELS:
        raise RuntimeError("Размер изображения превышает лимит 25 мегапикселей.")
    if "A" in image.getbands() or "transparency" in image.info:
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, "white")
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return image.convert("RGB")


def image_text(image) -> str:
    model_path = _get_png_ocr_model_path()
    detector_model_path = model_path.parent / OCR_DET_MODEL_FILENAME
    lines = recognize_text(image, model_path, detector_model_path)
    text = "\n".join(line for line in lines if line.strip()).strip()
    if not text:
        raise RuntimeError("Текст на изображении не обнаружен или его качество слишком низкое.")
    return text


def _scan_page(path, index):
    try:
        import pypdfium2 as pdfium
    except ImportError as exc:
        raise RuntimeError("Для сканов PDF установите pypdfium2.") from exc
    with _PDF_LOCK, pdfium.PdfDocument(str(path)) as pdf:
        page = pdf[index]
        try:
            width, height = page.get_size()
            if min(width, height) <= 0:
                raise RuntimeError("Некорректный размер страницы PDF.")
            scale = min(2.5, 4000 / max(width, height))
            bitmap = page.render(scale=scale)
            try:
                image = bitmap.to_pil().convert("RGB")
            finally:
                bitmap.close()
        finally:
            page.close()
    return image_text(image)


def read_attachment(path: Path, *, cancel=None, progress=None) -> str:
    suffix = path.suffix.lower()
    if suffix in {".txt", ".md", ".csv", ".json", ".py", ".log", ".xml", ".html", ".htm", ".yaml", ".yml", ".ini", ".sql"}:
        # One extra character distinguishes a full file from a truncated one.
        with path.open(encoding="utf-8", errors="replace") as stream:
            text = stream.read(MAX_ATTACHMENT_CHARS + 1)
    elif suffix == ".pdf":
        try:
            from pypdf import PdfReader  # type: ignore
        except ImportError as exc:
            raise RuntimeError("Для чтения PDF установите пакет: py -m pip install pypdf") from exc
        reader = PdfReader(str(path))
        pages = []
        size = 0
        for index, page in enumerate(reader.pages):
            if cancel and cancel.is_set():
                raise InterruptedError()
            if progress:
                progress(f"Страница {index + 1} из {len(reader.pages)}")
            part = page.extract_text() or ""
            if not part.strip():
                try:
                    part = _scan_page(path, index)
                except RuntimeError as exc:
                    if not str(exc).startswith("Текст на изображении не обнаружен"):
                        raise
            if part.strip():
                pages.append(part)
                size += len(part) + 1
            if size > MAX_ATTACHMENT_CHARS:
                break
        text = "\n".join(pages)
    elif suffix == ".docx":
        try:
            from docx import Document  # type: ignore
        except ImportError as exc:
            raise RuntimeError("Для чтения DOCX установите пакет: py -m pip install python-docx") from exc
        document = Document(str(path))
        text = "\n".join(paragraph.text for paragraph in document.paragraphs)
    elif suffix in IMAGE_FORMATS:
        text = image_text(open_image(path))
    else:
        raise RuntimeError("Этот тип файла пока не поддерживается. Используйте PNG, JPEG, WEBP, BMP, TXT, MD, CSV, JSON, PDF или DOCX.")
    if not text.strip():
        raise RuntimeError("В файле не найден текст. Возможно, PDF состоит из сканов.")
    if len(text) > MAX_ATTACHMENT_CHARS:
        text = text[:MAX_ATTACHMENT_CHARS] + "\n\n[Текст сокращён: достигнут лимит вложения.]"
    return text
