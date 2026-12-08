#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Prepare the pinned Cyrillic OCR model for source runs and Windows packaging."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from ocr_support import ensure_ocr_model


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("build_runtime") / "ocr_models",
        help="Каталог для локальной OCR-модели.",
    )
    args = parser.parse_args()
    model = ensure_ocr_model(args.output_dir)
    detection = args.output_dir / "ch_PP-OCRv5_det_mobile.onnx"
    print(f"OCR-модель распознавания готова: {model}")
    print(f"OCR-модель обнаружения текста готова: {detection}")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    raise SystemExit(main())
