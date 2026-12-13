# -*- coding: utf-8 -*-
"""Deterministic, privacy-aware routing for the automatic chat mode.

This module never executes requests or sends content to a remote provider.
Explicit "online only" and "local only" modes are handled by the caller.
"""
from __future__ import annotations

import re
from typing import Mapping, Any

_PRIVATE = re.compile(
    r"(?i)(?:password|парол[ьи]|api[_ -]?key|секрет|"
    r"private[_ -]?key|bearer\s+\S+|токен\s*[:=]|"
    r"\b(?:sk-[a-zA-Z0-9_-]{12,})\b)"
)


STRATEGIES = {
    "По задаче": "balanced", "Экономичный": "local",
    "Максимальное качество": "quality", "Конфиденциальный": "privacy",
    "Быстрый": "fast", "Обычный порядок": "legacy",
}


def routing_settings(config):
    return {key: config.get(key, default) for key, default in {
        "smart_routing_enabled": True, "smart_routing_preference": "balanced",
        "allow_sensitive_cloud_fallback": False, "confirm_online": True,
        "offline_mode": False, "stream_replies": True, "model_idle_minutes": 2,
    }.items()}


def requires_local(settings):
    return bool(settings.get("offline_mode") or settings.get("temporary") or
                settings.get("smart_routing_preference") == "privacy" or settings.get("images"))


def sensitive_text(text: str) -> bool:
    return bool(_PRIVATE.search(text))


def sensitive_request(mode, messages, settings):
    return mode == "Авто" and settings.get("smart_routing_enabled") and (
        settings.get("sensitive_input") or any(sensitive_text(str(m.get("content", ""))) for m in messages)
    )


def route(mode, messages, settings):
    if requires_local(settings):
        return ("local",), "автономный или приватный запрос"
    if mode == "Только локально":
        return ("local",), "выбрано вручную"
    if mode == "Только онлайн":
        return ("online",), "выбрано вручную"
    if not str(settings.get("api_key", "")).strip():
        return ("local",), "облако не настроено"
    cloud, local = ("online", "local"), ("local", "online")
    if not settings.get("smart_routing_enabled"):
        return cloud, "обычный порядок"
    if sensitive_request(mode, messages, settings):
        order = local if settings.get("allow_sensitive_cloud_fallback") else ("local",)
        return order, "возможны личные данные"
    pref = settings.get("smart_routing_preference", "balanced")
    if pref in {"local", "economy"}:
        return local, "экономия запросов"
    if pref == "fast":
        latency = settings.get("latencies", {})
        if all(key in latency for key in cloud):
            order = local if latency["local"] < latency["online"] else cloud
            return order, "по времени предыдущих ответов"
        return (cloud if "local" in latency else local), "оценка скорости модели"
    if pref == "quality":
        return cloud, "приоритет выбранной облачной модели"
    query = next((str(m["content"]) for m in reversed(messages) if m.get("role") == "user"), "")
    if settings.get("resource_pressure") or len(query) > 1200 or re.search(
            r"анализ|исследу|код|сравни|доказ|проект", query, re.I):
        return cloud, "сложная задача или нагрузка на ПК"
    return local, "короткий запрос"


def route_providers(messages: list[dict[str, str]], settings: Mapping[str, Any]) -> tuple[str, ...]:
    return route("Авто", messages, settings)[0]
