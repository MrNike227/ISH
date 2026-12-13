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


def route_providers(
    messages: list[dict[str, str]], settings: Mapping[str, Any]
) -> tuple[str, ...]:
    """Return a stable preferred/fallback order for auto mode.

    The legacy online-first behavior is preserved unless the user opts in
    to smart routing. Sensitive-looking content uses local-first routing.
    """
    online = bool(str(settings.get("api_key", "")).strip())
    if not online:
        return ("local",)
    if not bool(settings.get("smart_routing_enabled", False)):
        return ("online", "local")
    user_text = "\n".join(
        str(msg.get("content", "")) for msg in messages
        if msg.get("role") == "user"
    )
    if _PRIVATE.search(user_text):
        return ("local", "online") if bool(settings.get("allow_sensitive_cloud_fallback", False)) else ("local",)
    preference = str(settings.get("smart_routing_preference", "balanced")).casefold()
    if preference in {"local", "privacy", "economy"}:
        return ("local", "online")
    return ("online", "local")
