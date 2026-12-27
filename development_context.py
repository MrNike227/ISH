"""Smaller views of ISH's own development requests. Never truncate arbitrary messages."""
from __future__ import annotations

import json

from self_improvement import build_model_source_context


class DevelopmentText(str):
    """Ordinary provider text with a local-only function to rebuild a smaller view."""

    def __new__(cls, full, compact):
        text = super().__new__(cls, full)
        text.compact = compact
        return text

    def __add__(self, extra):
        # A caller may append an instruction or structured findings. Keep these intact.
        return DevelopmentText(super().__add__(extra), lambda limit: self.compact(limit) + extra)

    def __reduce__(self):
        # The reconstruction callback must never leave the process.
        return str, (str(self),)


def fragment(source, focus, limit):
    if source is None or len(source) <= limit:
        return source
    # The existing selector works with full AST nodes, original indentation
    # and line numbers. It rejects a statement which cannot be split safely.
    return build_model_source_context(source, focus + "\nПроверь улучшение.", max_chars=limit)


def structured(fields, *, focus="", sources=None, optional=()):
    """Omit reference material first. Keep goals, paths, contracts and patches."""
    def encode(data):
        return json.dumps(data, ensure_ascii=False)

    def compact(limit):
        result = {k: v for k, v in fields.items() if k not in optional}
        for key, original in (sources or {}).items():
            if limit is not None and len(result.get(key) or "") > limit:
                result[key] = fragment(original, focus, limit)
        return encode(result)

    return DevelopmentText(encode(fields), compact)


def fit_messages(messages, byte_budget):
    """Measure the actual serialized message contents, including any retry hint."""
    candidates = [(i, m["content"]) for i, m in enumerate(messages)
                  if m.get("role") == "user" and isinstance(m.get("content"), DevelopmentText)]
    if not candidates or byte_budget <= 0:
        return None
    for limit in (None, 5200, 4000, 3200, 2500, 2000):
        attempt = list(messages)
        try:
            for index, content in candidates:
                attempt[index] = dict(messages[index], content=content.compact(limit))
        except ValueError:
            continue
        if sum(len(m["content"].encode("utf-8")) for m in attempt) <= byte_budget:
            return attempt
    return None
