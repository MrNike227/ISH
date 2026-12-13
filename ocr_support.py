# -*- coding: utf-8 -*-
"""Local, checksum-verified OCR model support for PNG attachments."""
from __future__ import annotations

import hashlib
import os
import threading
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from app_configuration import APP_VERSION

OCR_MODEL_FILENAME = "cyrillic_PP-OCRv5_rec_mobile.onnx"
OCR_MODEL_URL = (
    "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.10.0/"
    "onnx/PP-OCRv5/rec/cyrillic_PP-OCRv5_rec_mobile.onnx"
)
OCR_MODEL_SHA256 = "90f761b4bfcce0c8c561c0cb5c887b0971d3ec01c32164bdf7374a35b0982711"
OCR_DET_MODEL_FILENAME = "ch_PP-OCRv5_det_mobile.onnx"
OCR_DET_MODEL_URL = (
    "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.10.0/"
    "onnx/PP-OCRv5/det/ch_PP-OCRv5_det_mobile.onnx"
)
OCR_DET_MODEL_SHA256 = "4d97c44a20d30a81aad087d6a396b08f786c4635742afc391f6621f5c6ae78ae"
MAX_OCR_MODEL_BYTES = 100 * 1024 * 1024
DOWNLOAD_CHUNK_BYTES = 1024 * 1024

_MODEL_LOCK = threading.Lock()
_ENGINE_LOCK = threading.Lock()
_INFERENCE_LOCK = threading.Lock()
_ENGINE: Any = None
_ENGINE_MODEL_PATHS: tuple[str, str] | None = None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(2 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_valid_model(path: str | Path, expected_sha256: str) -> bool:
    candidate = Path(path)
    try:
        return (
            candidate.is_file()
            and 0 < candidate.stat().st_size <= MAX_OCR_MODEL_BYTES
            and sha256_file(candidate) == expected_sha256
        )
    except OSError:
        return False


def is_valid_ocr_model(path: str | Path) -> bool:
    return _is_valid_model(path, OCR_MODEL_SHA256)


def is_valid_ocr_detector_model(path: str | Path) -> bool:
    return _is_valid_model(path, OCR_DET_MODEL_SHA256)


def _ensure_model(
    destination_dir: Path,
    filename: str,
    url: str,
    expected_sha256: str,
) -> Path:
    target = destination_dir / filename
    if _is_valid_model(target, expected_sha256):
        return target
    temporary = destination_dir / f".{filename}.{os.getpid()}.{uuid.uuid4().hex}.part"
    request = urllib.request.Request(
        url,
        headers={"User-Agent": f"ISH-OCR/{APP_VERSION}", "Accept": "application/octet-stream"},
    )
    digest = hashlib.sha256()
    total = 0
    try:
        with urllib.request.urlopen(request, timeout=120) as response, temporary.open("xb") as output:
            announced = response.headers.get("Content-Length")
            if announced:
                try:
                    if int(announced) > MAX_OCR_MODEL_BYTES:
                        raise RuntimeError("Размер OCR-модели превышает допустимый лимит.")
                except ValueError:
                    pass
            while True:
                chunk = response.read(DOWNLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_OCR_MODEL_BYTES:
                    raise RuntimeError("Размер OCR-модели превышает допустимый лимит.")
                digest.update(chunk)
                output.write(chunk)
            output.flush()
            os.fsync(output.fileno())
        if total <= 0 or digest.hexdigest() != expected_sha256:
            raise RuntimeError(f"SHA-256 OCR-модели {filename} не совпадает. Файл отклонён.")
        os.replace(temporary, target)
        return target
    except Exception as exc:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        if isinstance(exc, RuntimeError):
            raise
        raise RuntimeError(
            "Не удалось загрузить локальные OCR-модели. "
            "Проверь подключение к интернету и повтори попытку."
        ) from exc


def ensure_ocr_model(destination_dir: str | Path) -> Path:
    """Download and verify both OCR models; return the Cyrillic recognition model."""
    folder = Path(destination_dir).expanduser().resolve()
    with _MODEL_LOCK:
        folder.mkdir(parents=True, exist_ok=True)
        _ensure_model(folder, OCR_DET_MODEL_FILENAME, OCR_DET_MODEL_URL, OCR_DET_MODEL_SHA256)
        return _ensure_model(folder, OCR_MODEL_FILENAME, OCR_MODEL_URL, OCR_MODEL_SHA256)


def recognize_text(
    image: Any,
    model_path: str | Path,
    detector_model_path: str | Path,
) -> list[str]:
    """Run on-device Cyrillic OCR using only the two supplied local ONNX models."""
    global _ENGINE, _ENGINE_MODEL_PATHS
    path = str(Path(model_path).expanduser().resolve())
    detection_path = str(Path(detector_model_path).expanduser().resolve())
    if not is_valid_ocr_model(path):
        raise RuntimeError("Файл локальной OCR-модели распознавания отсутствует или повреждён.")
    if not is_valid_ocr_detector_model(detection_path):
        raise RuntimeError("Файл локальной OCR-модели обнаружения текста отсутствует или повреждён.")
    model_paths = (path, detection_path)
    with _ENGINE_LOCK:
        if _ENGINE is None or _ENGINE_MODEL_PATHS != model_paths:
            try:
                from rapidocr import EngineType, ModelType, OCRVersion, RapidOCR
            except ImportError as exc:
                raise RuntimeError(
                    "Компонент OCR не установлен. Установи полную сборку ISH с поддержкой OCR."
                ) from exc
            _ENGINE = RapidOCR(
                params={
                    "Global.use_cls": False,
                    "Det.engine_type": EngineType.ONNXRUNTIME,
                    "Det.lang_type": "multi",
                    "Det.model_type": ModelType.MOBILE,
                    "Det.ocr_version": OCRVersion.PPOCRV5,
                    "Det.model_path": detection_path,
                    "Rec.engine_type": EngineType.ONNXRUNTIME,
                    "Rec.lang_type": "cyrillic",
                    "Rec.model_type": ModelType.MOBILE,
                    "Rec.ocr_version": OCRVersion.PPOCRV5,
                    "Rec.model_path": path,
                }
            )
            _ENGINE_MODEL_PATHS = model_paths
        engine = _ENGINE
    try:
        with _INFERENCE_LOCK:
            result = engine(image)
    except Exception as exc:
        raise RuntimeError(f"Не удалось распознать текст на изображении: {exc}") from exc
    texts = getattr(result, "txts", None)
    if texts is None:
        return []
    return [str(item).strip() for item in texts if str(item).strip()]
