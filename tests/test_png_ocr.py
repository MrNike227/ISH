# -*- coding: utf-8 -*-
from __future__ import annotations

import hashlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("APPDATA", tempfile.mkdtemp(prefix="ish_png_test_"))
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import main  # Bind app_helpers globals exactly as the production app does.
import app_helpers
import ocr_support
from PIL import Image, ImageDraw, ImageFont


class _FakeResponse(io.BytesIO):
    def __init__(self, content: bytes):
        super().__init__(content)
        self.headers = {"Content-Length": str(len(content))}


class PngAttachmentTests(unittest.TestCase):
    def _make_png(self, path: Path, *, mode: str = "RGBA", size=(400, 140)) -> Path:
        image = Image.new(mode, size, (0, 0, 0, 0) if mode == "RGBA" else "white")
        draw = ImageDraw.Draw(image)
        draw.text((18, 30), "ISH 123", fill=(0, 0, 0, 255) if mode == "RGBA" else "black")
        image.save(path, format="PNG")
        return path

    def test_png_attachment_adds_locally_recognized_text(self):
        with tempfile.TemporaryDirectory() as temp:
            path = self._make_png(Path(temp) / "screen.png")
            received = {}

            def fake_recognize(image, model_path, detector_model_path):
                received["mode"] = image.mode
                received["size"] = image.size
                received["models"] = (model_path, detector_model_path)
                return ["Проверка документа", "Сумма: 1 250 ₽"]

            with (
                mock.patch.object(app_helpers, "_get_png_ocr_model_path", return_value=Path(temp) / "rec.onnx"),
                mock.patch.object(app_helpers, "recognize_text", side_effect=fake_recognize),
            ):
                extracted = app_helpers.read_attachment(path)

            self.assertIn("Проверка документа", extracted)
            self.assertIn("Сумма: 1 250 ₽", extracted)
            self.assertEqual(received["mode"], "RGB")
            self.assertEqual(received["size"], (400, 140))

    def test_png_with_no_detected_text_returns_clear_error(self):
        with tempfile.TemporaryDirectory() as temp:
            path = self._make_png(Path(temp) / "empty.png", mode="RGB")
            with (
                mock.patch.object(app_helpers, "_get_png_ocr_model_path", return_value=Path(temp) / "model.onnx"),
                mock.patch.object(app_helpers, "recognize_text", return_value=[]),
            ):
                with self.assertRaisesRegex(RuntimeError, "Текст на изображении не обнаружен"):
                    app_helpers.read_attachment(path)

    def test_non_png_content_with_png_extension_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "not_really_png.png"
            path.write_text("not an image", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "повреждён или не может быть открыт"):
                app_helpers.read_attachment(path)

    def test_png_file_size_limit_is_enforced_before_decoding(self):
        with tempfile.TemporaryDirectory() as temp:
            path = self._make_png(Path(temp) / "large.png")
            with mock.patch.object(app_helpers, "MAX_PNG_IMAGE_BYTES", 1):
                with self.assertRaisesRegex(RuntimeError, "25 МБ"):
                    app_helpers.read_attachment(path)

    def test_png_pixel_limit_is_enforced_before_decoding(self):
        with tempfile.TemporaryDirectory() as temp:
            path = self._make_png(Path(temp) / "large.png", size=(20, 20))
            with mock.patch.object(app_helpers, "MAX_PNG_IMAGE_PIXELS", 100):
                with self.assertRaisesRegex(RuntimeError, "25 мегапикселей"):
                    app_helpers.read_attachment(path)

    def test_ocr_model_download_is_sha256_verified_and_cached(self):
        payload = b"small test model bytes"
        expected = hashlib.sha256(payload).hexdigest()
        with tempfile.TemporaryDirectory() as temp:
            with (
                mock.patch.object(ocr_support, "OCR_MODEL_SHA256", expected),
                mock.patch.object(ocr_support, "OCR_DET_MODEL_SHA256", expected),
                mock.patch.object(ocr_support.urllib.request, "urlopen", side_effect=lambda *args, **kwargs: _FakeResponse(payload)) as urlopen,
            ):
                path = ocr_support.ensure_ocr_model(temp)
                self.assertEqual(path.read_bytes(), payload)
                self.assertEqual(ocr_support.ensure_ocr_model(temp), path)
                self.assertTrue((Path(temp) / ocr_support.OCR_DET_MODEL_FILENAME).is_file())
                self.assertEqual(urlopen.call_count, 2)

    def test_ocr_model_with_wrong_checksum_is_not_saved(self):
        payload = b"tampered model bytes"
        with tempfile.TemporaryDirectory() as temp:
            with (
                mock.patch.object(ocr_support, "OCR_MODEL_SHA256", "0" * 64),
                mock.patch.object(ocr_support, "OCR_DET_MODEL_SHA256", "0" * 64),
                mock.patch.object(ocr_support.urllib.request, "urlopen", return_value=_FakeResponse(payload)),
            ):
                with self.assertRaisesRegex(RuntimeError, "SHA-256"):
                    ocr_support.ensure_ocr_model(temp)
            self.assertFalse((Path(temp) / ocr_support.OCR_MODEL_FILENAME).exists())
            self.assertFalse((Path(temp) / ocr_support.OCR_DET_MODEL_FILENAME).exists())

    @unittest.skipUnless(
        (ROOT / "build_runtime" / "ocr_models" / ocr_support.OCR_MODEL_FILENAME).is_file()
        and (ROOT / "build_runtime" / "ocr_models" / ocr_support.OCR_DET_MODEL_FILENAME).is_file(),
        "OCR integration model is prepared by the Windows release workflow.",
    )
    def test_real_ocr_recognizes_russian_png_text(self):
        font_path = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "arial.ttf"
        if not font_path.is_file():
            self.skipTest("Arial font is not available on this test host.")
        image = Image.new("RGB", (1100, 190), "white")
        draw = ImageDraw.Draw(image)
        draw.text((35, 40), "ПРОВЕРКА 123", font=ImageFont.truetype(str(font_path), 72), fill="black")
        model_path = ROOT / "build_runtime" / "ocr_models" / ocr_support.OCR_MODEL_FILENAME
        detector_path = ROOT / "build_runtime" / "ocr_models" / ocr_support.OCR_DET_MODEL_FILENAME
        lines = ocr_support.recognize_text(image, model_path, detector_path)
        normalized = "".join(ch for ch in " ".join(lines).upper() if ch.isalnum())
        self.assertIn("ПРОВЕРКА", normalized)


if __name__ == "__main__":
    unittest.main(verbosity=2)
