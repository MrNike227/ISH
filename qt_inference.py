"""Private, bounded Ollama telemetry. No request/response text or connection credentials."""
from __future__ import annotations

import json
import math
import re
import threading
from collections import deque
from contextlib import closing
from dataclasses import dataclass

from ollama_profile import _connection


@dataclass(frozen=True)
class LoadedModel:
    name: str
    vram_bytes: int | None
    size_bytes: int | None


@dataclass(frozen=True)
class InferenceSample:
    model: str
    phase: str
    first_token_ms: float | None
    tokens_per_second: float | None
    context: int


def _label(name):
    if isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,199}", name) and "://" not in name:
        return name
    return "Ollama"


def _bytes(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def loaded_models(base: str) -> tuple[LoadedModel, ...]:
    """Query loopback directly, never following redirects or loading an idle model."""
    conn = _connection(base, timeout=3)
    try:
        conn.request("GET", "/api/ps")
        with closing(conn.getresponse()) as response:
            if response.status != 200:
                raise RuntimeError(f"Ollama вернула HTTP {response.status}.")
            data = json.loads(response.read(1 << 20))
    finally:
        conn.close()
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        raise ValueError("Ollama не вернула список загруженных моделей.")
    rows = []
    for item in data["models"][:100]:
        if not isinstance(item, dict):
            continue
        name = _label(item.get("name") or item.get("model"))
        size, vram = _bytes(item.get("size")), _bytes(item.get("size_vram"))
        if vram is not None and size is not None and vram > size:
            vram = None
        rows.append(LoadedModel(name, vram, size))
    return tuple(rows)


class InferenceMetrics:
    def __init__(self):
        self._samples = deque(maxlen=100)
        self._lock = threading.Lock()

    def record(self, payload, response, development, first_token):
        if not isinstance(response, dict):
            return
        count, duration = response.get("eval_count"), response.get("eval_duration")
        speed = None
        # Ollama reports nanoseconds of decoding time, excluding prompt evaluation.
        if type(count) is int and type(duration) is int and 0 < count <= 2**31 and 0 < duration <= 2**63:
            speed = count * 1e9 / duration
        latency = None
        if type(first_token) in (float, int) and math.isfinite(first_token) and first_token >= 0:
            latency = first_token * 1000
        sample = InferenceSample(_label(payload["model"]), "Саморазвитие" if development else "Чат",
                                 latency, speed, payload["options"]["num_ctx"])
        with self._lock:
            self._samples.append(sample)

    def snapshot(self):
        with self._lock:
            return tuple(self._samples)

    def clear(self):
        with self._lock:
            self._samples.clear()
