"""Opt-in local model selection, streaming installation and per-request resource limits."""
from __future__ import annotations

import http.client
import json
import os
import re
import threading
import time
from contextlib import closing, contextmanager
from urllib.parse import urlsplit

import offline
from chat_stream import Stopped, cancellable_connection
from development_context import fit_messages
from development_roles import message_role, role_model
from ollama_storage import check_download
from resource_governor import gpu_stats, psutil

# Minimum RAM and dedicated VRAM in MiB, allowing for hardware reservations.
TIERS = (
    (15_000, 7600, "qwen3:8b", "qwen2.5-coder:7b"),
    (11_000, 5400, "qwen3:4b", "qwen2.5-coder:3b"),
    (7400, 0, "qwen2.5:3b", "qwen2.5-coder:3b"),
    (0, 0, "qwen2.5:1.5b", "qwen2.5:1.5b"),
)
PROFILE_BUTTON = "Максимальный интеллект · скачать и настроить"
LARGE = "qwen3:14b"
_inference = threading.Lock()


class ContextLimitError(RuntimeError):
    """The source does not fit. The caller may retry with a narrower AST excerpt."""


class InferenceQueue:
    """One local job at a time. Foreground requests lead each handoff, FIFO within a class."""

    def __init__(self):
        self._changed = threading.Condition()
        self._waiting = []
        self._running = False

    @contextmanager
    def reserve(self, background, cancelled):
        entry = (int(background), object())
        with self._changed:
            self._waiting.append(entry)
            try:
                while True:
                    if cancelled is not None and cancelled.is_set():
                        raise Stopped()
                    if not self._running and min(self._waiting, key=lambda pair: pair[0]) is entry:
                        self._running = True
                        break
                    self._changed.wait(.1)
            finally:
                self._waiting.remove(entry)
                self._changed.notify_all()
        try:
            yield
        finally:
            with self._changed:
                self._running = False
                self._changed.notify_all()


_queue = InferenceQueue()


@contextmanager
def background_request(cancel):
    """Use the chat-aware local inference queue for a single background job."""
    with _queue.reserve(True, cancel), _inference:
        if cancel is not None and cancel.is_set():
            raise Stopped()
        yield


def select_models(ram_mb, vram_mb, threads, large=False):
    if large and ram_mb < 20_000 and vram_mb < 11_500:
        raise ValueError("Для профиля 14B рекомендуем от 20 ГБ ОЗУ или 12 ГБ видеопамяти.")
    for ram, vram, chat, code in TIERS:
        if ram_mb >= ram and vram_mb >= vram:
            break
    if not vram_mb and ram_mb >= 15_000 and threads >= 8:
        chat = "qwen3:4b"
    deep = LARGE if large else chat
    return dict(chat=chat, code=code, deep=deep)


def detect(large):
    gpu = gpu_stats()
    ram = psutil.virtual_memory().total // 2**20 if psutil else 0
    threads = os.cpu_count() or 1
    vram = gpu[3] if gpu else 0
    description = f"Потоки ЦП · {threads}    ОЗУ · {ram / 1024:.1f} ГиБ    "
    description += f"{gpu[0]} ({vram} МиБ)" if gpu else "видеопамять не определена"
    return select_models(ram, vram, threads, large), description


def active_profile(config):
    profile = config.get("ollama_profile")
    if (not isinstance(profile, dict) or not isinstance(profile.get("url"), str)
            or profile["url"] != config.get("ollama_url")
            or profile.get("chat") != config.get("ollama_model")):
        return None
    chat, code, deep = (profile.get(key) for key in ("chat", "code", "deep"))
    valid_pairs = [(row[2], row[3]) for row in TIERS]
    if (chat, code) in valid_pairs and deep in (chat, LARGE) and offline.local_url(str(profile["url"])):
        return profile
    return None


def role_local_name(config, messages):
    override = role_model(config, messages)
    if override:
        return override
    profile = active_profile(config)
    if profile:
        return profile["code"] if message_role(messages) in ("coder", "tester") else profile["chat"]
    return str(config.get("ollama_model") or "").strip()


def chat_settings(settings, messages):
    """Select the actual local chat model before emitting the route to the UI."""
    profile = active_profile(settings)
    if not profile or settings.get("images"):
        return settings
    query = next((str(m.get("content", "")) for m in reversed(messages) if m.get("role") == "user"), "")
    complex_query = bool(
        len(query) > 600 or re.search(r"сравни|разбер|обоснуй|объясни|доказ|проанализ|подробно|"
                                     r"архитектур|алгоритм|напиши код|debug|analy[sz]e|explain|compare", query, re.I))
    deep = complex_query and not settings.get("resource_pressure")
    if deep and profile["deep"] == LARGE:
        deep = large_model_fits()
    return dict(settings, ollama_model=profile["deep" if deep else "chat"], deep_reply=deep,
                reduced_load=complex_query and not deep)


def large_model_fits():
    """Conservative headroom check, not an assurance of a particular placement by Ollama."""
    if not psutil or _inference.locked():
        return False
    available = psutil.virtual_memory().available // 2**20
    gpu = gpu_stats()
    free = gpu[3] - gpu[2] if gpu else 0
    if gpu and free < 4096:
        return False
    return available >= (8192 if free >= 11_500 else 12_288 if free >= 6144 else 16_384)


def usage_label(data, name):
    """Report the server's allocation for this loaded model, not its download size."""
    for model in data.get("models", []):
        if name not in (model.get("name"), model.get("model")):
            continue
        total, video = model.get("size"), model.get("size_vram")
        if type(video) is int and type(total) is int and 0 <= video <= total and total > 0:
            return (f"Последний замер Ollama · {name} · видеопамять {video / 2**30:.1f} ГиБ "
                    f"из {total / 2**30:.1f} ГиБ памяти модели")
    return ""


def _measure(base, name, stop, notify):
    # With keep_alive=0 the model may already be gone after the last token.
    while not stop.wait(0.6):
        try:
            conn = _connection(base, timeout=3)
            try:
                conn.request("GET", "/api/ps")
                response = conn.getresponse()
                if response.status != 200:
                    return
                label = usage_label(json.loads(response.read(1 << 20)), name)
            finally:
                conn.close()
            if label and not stop.is_set():
                notify(label)
                return
        except (OSError, http.client.HTTPException, ValueError, TypeError, AttributeError):
            return


def cloud_model(name: str) -> bool:
    """Ollama accepts bare model names as aliases of their :latest tag."""
    return name.strip().casefold().removesuffix(":latest").endswith((":cloud", "-cloud"))


def retry_model(config, current, attempt, *, cancel=None):
    """Retry with a known installed local model. Never pull, redirect or change user settings."""
    if attempt < 2 or not current or cloud_model(current):
        return current
    base = config.get("ollama_url", "")
    if not offline.local_url(base):
        return current
    try:
        available = installed(base, timeout=3, cancel=cancel)
    except (OSError, ValueError, RuntimeError, TypeError, AttributeError, KeyError, http.client.HTTPException):
        return current
    profile = active_profile(config) or {}
    candidates = [
        config.get("developer_coder_model"), profile.get("code"), config.get("ollama_model"),
        config.get("developer_tester_model"), profile.get("chat"), config.get("developer_analyst_model"),
        config.get("developer_reviewer_model"), config.get("developer_architect_model"),
        *(row[3] for row in TIERS), *(row[2] for row in TIERS),
    ]
    for name in candidates:
        if not isinstance(name, str) or not name.strip():
            continue
        name = name.strip()
        if name not in available and (":" in name or name + ":latest" not in available):
            continue
        key = name.casefold().removesuffix(":latest")
        if (key == current.casefold().removesuffix(":latest") or "embed" in key or "rerank" in key
                or cloud_model(name) or (key == LARGE and not large_model_fits())):
            continue
        return name
    return current


def _configure_inference(settings, payload, managed):
    work = settings.get("task_profile") == "self_improvement"
    adaptive = settings.get("inference_metrics") is not None
    options = payload["options"]
    # Skip a synchronous driver query for short, manually configured chat requests.
    length = sum(len(m.get("content", "").encode("utf-8")) for m in payload["messages"])
    gpu = gpu_stats() if managed or work or length > 6000 else None
    free = gpu[3] - gpu[2] if gpu else None
    try:
        ram = psutil.virtual_memory().available // 2**20 if psutil else None
    except (OSError, RuntimeError):
        ram = None
    pressure = settings.get("resource_pressure") or (ram is not None and ram < 4096)
    tight = pressure or (free is not None and free < 4096)
    deep = settings.get("deep_reply") and not tight and not work
    long_input = length > 6000
    context = 8192 if work or deep or long_input else 4096
    if tight:
        context = 4096
    elif free is not None and free >= 11_500 and (work or long_input):
        context = 12288

    role = message_role(payload["messages"]) if work else ""
    if work and (adaptive or role):
        # Conservative UTF-8 estimate plus chat template overhead. Never cut 'old' fragments.
        overhead = 32 * len(payload["messages"]) + 96
        prompt = (length + 2) // 3 + overhead
        requested = options["num_predict"]
        # The loaded model itself may account for most of the used VRAM. Keep
        # small batches, but allow a larger KV cache when system RAM can help.
        if (context == 4096 and not pressure and ram is not None and ram >= 8192
                and prompt + requested > context):
            context = 8192
        if role:
            # Busy CPU or an already resident model does not imply RAM exhaustion.
            # Expand only when the actual request needs it. Never alter ordinary chat.
            limit = settings.get("development_context_limit", 12288)
            if type(limit) is not int or limit not in (4096, 8192, 12288, 16384):
                limit = 12288
            if ram is not None and ram < 4096:
                limit = 4096
            context = min(context, limit)
            if ram is not None:
                for size, reserve in ((8192, 6144), (12288, 10240), (16384, 12288)):
                    if context < size <= limit and ram >= reserve and prompt + requested > context:
                        context = size
        room = context - prompt
        minimum = min(1024, requested)
        if room < minimum:
            # Only typed ISH prompts can be rebuilt. Keep all instructions, the
            # retry hint and the reserve, including a margin for the tokenizer.
            budget = (context - overhead - minimum - 128) * 3
            fitted = fit_messages(payload["messages"], budget)
            if fitted:
                payload["messages"] = fitted
                length = sum(len(m["content"].encode("utf-8")) for m in fitted)
                prompt = (length + 2) // 3 + overhead
                room = context - prompt
        if room < minimum:
            raise ContextLimitError(
                f"Код не помещается в доступный контекст Ollama ({context} токенов). "
                f"На вход нужно примерно {prompt}, на ответ — минимум {minimum}. "
                "Уточни функцию или сократи задание."
            )
        options["num_predict"] = min(room, requested)
    options.update(num_ctx=context, num_batch=min(options.get("num_batch", 128), 32 if tight else 128))
    if deep:
        options["num_predict"] = 4096
    if payload["model"].startswith("qwen3:") and (managed or work):
        payload["think"] = bool(deep and not work)
    # A per-request lease is reset by a later client. Never issue an unload for a bystander.
    if adaptive:
        minutes = max(0, min(120, int(settings.get("model_idle_minutes", 2))))
        payload["keep_alive"] = f"{minutes}m" if minutes and not pressure else 0
    elif managed:
        payload["keep_alive"] = 0


@contextmanager
def inference(settings, payload):
    """Serialize local inference and expose a collector for the response's final counters."""
    profile = settings.get("ollama_profile")
    managed = bool(profile and not settings.get("images") and payload["model"] in
                   (profile["chat"], profile["deep"], profile["code"]))
    metrics = settings.get("inference_metrics")
    adaptive = metrics is not None and offline.local_url(settings.get("ollama_url", ""))
    local_development = (settings.get("task_profile") == "self_improvement"
                         and message_role(payload.get("messages", []))
                         and offline.local_url(settings.get("ollama_url", "")))
    if not managed and not adaptive and not local_development:
        yield None
        return

    work = settings.get("task_profile") == "self_improvement"
    job = settings.get("job")
    cancel = settings.get("cancel_event") or getattr(job, "cancel", None)
    with _queue.reserve(work, cancel), _inference:
        if job:
            job.check()
        _configure_inference(settings, payload, managed)
        stop = threading.Event()
        if managed and settings.get("ollama_usage"):
            threading.Thread(target=_measure, args=(profile["url"], payload["model"], stop, settings["ollama_usage"]),
                             daemon=True, name="ISH-Ollama-Memory").start()
        measure_first = job is not None and settings.get("stream_replies") and job.first_token is None
        if measure_first:
            job.started = time.monotonic()

        def collect(data):
            metrics.record(payload, data, work, job.first_token if measure_first else None)

        try:
            yield collect if adaptive else None
        finally:
            stop.set()


def _connection(base, timeout=90):
    url = urlsplit(base)
    if (not offline.local_url(base) or url.username is not None or url.password is not None
            or url.query or url.fragment or url.path.strip("/")):
        raise ValueError("Для настройки укажи локальный адрес Ollama без пути, например http://localhost:11434.")
    kind = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    host = "127.0.0.1" if url.hostname == "localhost" else url.hostname
    return kind(host, url.port or 11434, timeout=timeout)


def installed(base, *, timeout=90, cancel=None):
    conn = _connection(base, timeout=timeout)
    try:
        with cancellable_connection(conn, cancel):
            conn.request("GET", "/api/tags")
            with closing(conn.getresponse()) as response:
                if response.status != 200:
                    raise RuntimeError(f"Не удалось получить список моделей Ollama (HTTP {response.status}).")
                items = json.loads(response.read(4 << 20))["models"]
        # Cloud aliases may be listed by /api/tags alongside installed weights.
        return {m.get("name") or m.get("model") for m in items
                if isinstance(m, dict) and not (m.get("remote_host") or m.get("remote_model"))}
    finally:
        conn.close()


def _pull(base, name, notify, check):
    conn = _connection(base)
    try:
        check()
        conn.request("POST", "/api/pull", json.dumps(dict(model=name, stream=True)).encode(),
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"Загрузка {name} не удалась (HTTP {response.status}).")
        last = ""
        while True:
            check()
            line = response.readline(65536)
            if not line:
                raise RuntimeError(f"Ollama прервала загрузку {name}.")
            item = json.loads(line)
            if item.get("error"):
                raise RuntimeError(str(item["error"])[:250])
            if item.get("status") == "success":
                return
            total = item.get("total") or 0
            percent = int((item.get("completed") or 0) * 100 / total) if total else None
            label = f"{name} · " + (f"слой {percent}%" if percent is not None else "подготовка и проверка…")
            if label != last:
                notify(label)
                last = label
    finally:
        conn.close()


def prepare(base, large, offline_mode, cancelled, notify):
    """Return a profile only when Ollama confirms every requested model is installed."""
    def check():
        if cancelled():
            raise InterruptedError()
        if offline_mode or offline.active():
            raise RuntimeError("Для загрузки недостающих моделей отключи автономный режим.")

    if cancelled():
        raise InterruptedError()
    models, description = detect(large)
    notify(description)
    available = installed(base)
    missing = [name for name in dict.fromkeys(models.values()) if name not in available]
    if not missing:
        check_download(base, missing, notify)
    for index, name in enumerate(missing):
        check()
        check_download(base, missing[index:], notify)
        notify(f"Загружаю {name}…")
        _pull(base, name, notify, check)
    if missing and not set(models.values()).issubset(installed(base)):
        raise RuntimeError("Ollama не подтвердила установку всех моделей.")
    if cancelled():
        raise InterruptedError()
    return dict(models, url=base, hardware=description)
