"""Desktop state and provider requests. No widgets or Qt event loop dependencies."""
from __future__ import annotations

import queue
import sys
from copy import deepcopy
from pathlib import Path

import offline
from ai_router import requires_local, routing_settings, sensitive_request
from app_configuration import (
    CONFIG_PATH, DATA_DIR, DEFAULT_CONFIG, LEGACY_DATA_DIR, migrate_assistant_name,
    migrate_update_repository, normalize_config,
)
from app_helpers import atomic_json_save, prepare_source_workspace
from chat_interface import ChatInterfaceMixin
from chat_stream import Generation, Stopped
from code_edits import EditResponseError
from conversation_store import load_json
from development_roles import message_role, role_model
from improvement_delivery import default_install_root, ensure_install_layout
from intelligent_memory import normalize_memory_metadata
from ollama_profile import active_profile, cloud_model, retry_model, role_local_name
from qt_inference import InferenceMetrics
from temporary_storage import configure_temporary_storage
from updater_helper import resolve_install_dir


def load_config(*, smoke=False):
    config = deepcopy(DEFAULT_CONFIG)
    saved = load_json(CONFIG_PATH, None)
    if not isinstance(saved, dict) and not smoke:
        saved = load_json(LEGACY_DATA_DIR / "config.json", {})
    if isinstance(saved, dict):
        config.update(saved)
    normalize_config(config)
    migrate_update_repository(config)
    migrate_assistant_name(config)
    config["memory"], config["memory_metadata"] = normalize_memory_metadata(
        config.get("memory", []), config.get("memory_metadata", []))
    for mode in ("Только локально", "Только онлайн", "Авто"):
        if str(config.get("mode")).startswith(mode):
            config["mode"] = mode
            break
    running = Path(sys.executable).resolve() if getattr(sys, "frozen", False) and not smoke else None
    if running:
        config["install_dir"] = str(running.parent)
        if running.parent.name.casefold() == "app":
            config["install_root_dir"] = str(running.parent.parent)
    elif not config.get("install_dir"):
        config["install_dir"] = str(resolve_install_dir())
    layout = ensure_install_layout(config.get("install_root_dir") or default_install_root(
        legacy_install_dir=config["install_dir"], running_exe=running))
    config.update(install_root_dir=str(layout["root"]), updates_dir=str(layout["updates"]))
    offline.configure(bool(config.get("offline_mode")))
    configure_temporary_storage(config=config, config_path=CONFIG_PATH, running_path=running,
                                source_root=Path(__file__).resolve().parent)
    atomic_json_save(CONFIG_PATH, config)
    prepare_source_workspace()
    return config


def configure_limits(governor, config):
    governor.auto_game_mode = bool(config.get("auto_game_mode"))
    governor.configure(int(config["background_ram_limit_mb"]),
                       int(config["background_min_available_ram_mb"]),
                       int(config["background_cpu_limit_percent"]))
    profile = config.get("resource_profile")
    if profile in ("eco", "balanced", "gaming", "performance", "background"):
        governor.apply_profile(profile)


class BackgroundRequest(Generation):
    """Reuse the provider transport, including its loopback-only redirect policy."""

    def __init__(self, approve, cancel_event=None):
        super().__init__(queue.SimpleQueue(), None, cancel_event=cancel_event)
        self._confirm = approve
        self._external_cancel = cancel_event

    def approve(self, url, messages):
        self.check()
        args = (url, messages) if self._external_cancel is None else (url, messages, self.cancel)
        if not self._confirm(*args):
            raise Stopped("Отправка данных отменена.")


class ModelService:
    def __init__(self, approve):
        self.approve = approve
        self.providers = ChatInterfaceMixin()
        self.latencies = {}
        self.metrics = InferenceMetrics()

    def ask(self, config, api_key, pressure, messages, *, local_only=False, job=None,
            development=False, attempt=0, images=None, sensitive_input=False, memory=None,
            memory_metadata=None, cancel_event=None, progress=None):
        """Called only from workers. Keep EditRequest intact through the provider call."""
        settings = {
            **routing_settings(config),
            "online_url": config.get("online_url", ""),
            "online_model": config.get("online_model", ""),
            "api_key": api_key,
            "ollama_url": config.get("ollama_url", ""),
            "ollama_model": config.get("ollama_model", ""),
            "ollama_profile": active_profile(config),
            "temperature": float(config.get("temperature", 0.7)),
            "resource_pressure": pressure,
            "development_context_limit": config.get("development_context_limit", 12288),
            "latencies": self.latencies.copy(),
            "images": images, "sensitive_input": sensitive_input,
            "job": job or BackgroundRequest(self.approve, cancel_event),
            "inference_metrics": self.metrics,
        }
        settings["job"].check()
        if images:
            settings["ollama_model"] = config.get("vision_model", "")
        if not job or development:
            settings["stream_replies"] = False
        mode = "Только локально" if local_only else str(config.get("mode", "Авто"))
        if development:
            settings.update(ollama_model=role_local_name(config, messages),
                            online_model=role_model(config, messages) or settings["online_model"],
                            task_profile="self_improvement", temperature=min(.35, .15 + .1 * max(0, attempt)))
            return self._develop(mode, messages, settings, config, attempt, progress)
        if job and memory:
            settings.update(memory=memory, memory_metadata=memory_metadata or [],
                            memory_semantic_enabled=bool(config.get("memory_semantic_enabled", True)
                                and not sensitive_input and not local_only and offline.local_url(settings["ollama_url"])),
                            memory_embedding_model=config.get("memory_embedding_model", "nomic-embed-text"),
                            memory_cache_path=str(DATA_DIR / "memory_embeddings.json"))
            messages = self.providers._apply_intelligent_memory(messages, settings)
        answer, source = self.providers._run_providers(mode, settings, messages)
        if job:
            job.source = source
        return answer

    def _develop(self, mode, messages, settings, config, attempt, progress):
        def starting(provider):
            settings["job"].check()
            if progress:
                progress(dict(model=settings[provider + "_model"], attempt=attempt + 1, role=message_role(messages)))

        private = (mode == "Только локально" or requires_local(settings) or
                   (sensitive_request(mode, messages, settings)
                    and not settings["allow_sensitive_cloud_fallback"]))
        # A late retry can change the local model, never the configured endpoint.
        if attempt >= 2 and (private or mode != "Только онлайн"):
            primary = settings["ollama_model"]
            fallback = retry_model(config, primary, attempt, cancel=settings["job"].cancel)
            if fallback != primary:
                settings["ollama_model"] = fallback
                private = True
        if not private and mode == "Только онлайн" and not str(settings["api_key"] or "").strip():
            raise RuntimeError("Для режима «Только онлайн» укажи API-ключ в настройках.")
        if settings["api_key"] and not private:
            if settings["confirm_online"]:
                settings["job"].approve(settings["online_url"], messages)
            starting("online")
            try:
                return self.providers._call_online(settings, messages)
            except (EditResponseError, Stopped):
                raise
            except Exception:
                if mode == "Только онлайн":
                    raise
        if private and cloud_model(settings["ollama_model"]):
            raise RuntimeError("В локальном режиме выбери загруженную модель Ollama.")
        if private and not offline.local_url(settings["ollama_url"]):
            raise RuntimeError("Для локального режима укажи адрес Ollama на localhost.")
        settings["local_only"] = private or offline.local_url(settings["ollama_url"])
        starting("ollama")
        return self.providers._call_ollama(settings, messages)
