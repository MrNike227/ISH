"""Bounded, local experience for autonomous tasks. Never store free-form model or user text."""
from __future__ import annotations

import json
import re
import time
from collections import Counter
from datetime import datetime

from autonomous_build import TARGETS, BuildRejected
from autonomous_skills import GOALS, SkillRejected, validate

LIMIT = 160
SUCCESS = {
    "skill": "Навык подключён",
    "build": "Сборка принята в Sandbox",
}
FAILURE = {
    "examples": "Локальный подбор исчерпан. Измени примеры или проверь настройки локальной модели.",
    "invalid_examples": "Укажи до четырёх пар «вход => результат» через ||, суммарно до 400 символов.",
    "duplicate": "Навык повторяет подключённый или содержит неподдерживаемые операции.",
    "critic": "Критик не подтвердил соответствие навыка цели и примерам.",
    "checks": "Недостаточно независимых примеров.",
    "mismatch": "Операции не прошли контрольные примеры.",
    "format": "Неверный формат ответа модели.",
    "operations": "Недопустимая последовательность операций.",
    "sandbox": "Нужны установленная версия ISH и готовая Windows Sandbox.",
    "tests": "Сборка не прошла тесты.",
    "review": "Сборка не получила одобрения на ревью.",
    "quality": "Проверь базовые тесты, число проверок и время выполнения в отчёте Sandbox.",
    "io": "Ошибка соединения или доступа к файлу.",
    "error": "Задача завершилась с ошибкой.",
}
ROLLBACK = {
    "manual": "Откат по команде пользователя",
    "verification": "Автооткат после ошибки самопроверки",
    "execution": "Автооткат после сбоя выполнения",
    "slow": "Автооткат после трёх медленных запусков",
    "archive": "Автооткат повреждённой сборки",
}
LABELS = {**SUCCESS, **FAILURE, **ROLLBACK, "unchanged": "Предложений нет"}


def valid_key(key):
    return isinstance(key, str) and (key in GOALS or key in TARGETS or key == "Python"
                                     or re.fullmatch(r"текст-[a-f0-9]{8}", key) is not None)


def validate_memory(events):
    if not isinstance(events, list) or len(events) > LIMIT:
        raise ValueError("Неверный размер памяти попыток.")
    for event in events:
        if (not isinstance(event, dict) or set(event) != {"time", "key", "result", "steps", "digest"}
                or type(event["time"]) is not int or not 0 <= event["time"] <= 32_503_680_000
                or not valid_key(event["key"]) or not isinstance(event["result"], str)
                or event["result"] not in LABELS or not isinstance(event["digest"], str)
                or event["digest"] and not re.fullmatch("[a-f0-9]{64}", event["digest"])):
            raise ValueError("Повреждена запись памяти попыток.")
        if event["steps"] != []:
            validate(event["steps"])


def remember(state, key, result, *, steps=None, digest=""):
    # Corrupted programs can be rolled back on load. Do not copy their contents.
    if not valid_key(key):
        return
    if digest and (not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest)):
        digest = ""
    event = dict(time=int(time.time()), key=key, result=result, steps=list(steps or []), digest=digest)
    validate_memory([event])
    state["attempts"] = [event, *state["attempts"][:LIMIT - 1]]


def failure_reason(exc):
    if isinstance(exc, (SkillRejected, BuildRejected)) and exc.reason in FAILURE:
        return exc.reason
    if isinstance(exc, (KeyError, AttributeError, TypeError, json.JSONDecodeError)):
        return "format"
    if isinstance(exc, OSError):
        return "io"
    return "error"


def lessons(state, key):
    """Only this task's recent setbacks, up to its latest success. Blind checks never see them."""
    result = []
    for event in state["attempts"]:
        if event["key"] != key:
            continue
        reason = event["result"]
        if reason in SUCCESS:
            break
        item = LABELS[reason]
        if event["steps"]:
            item += " (" + " → ".join(event["steps"]) + ")"
        if item not in result:
            result.append(item)
        if len(result) == 3:
            break
    return result


def memory_text(state):
    events = state["attempts"]
    if not events:
        return "Память попыток пока пуста. Здесь появятся результаты задач и откаты."
    counts = Counter(event["result"] for event in events)
    lines = [f"Последние события · {len(events)} из {LIMIT}",
             f"Успешно {sum(counts[k] for k in SUCCESS)} · ошибок {sum(counts[k] for k in FAILURE)}"
             f" · без изменений {counts['unchanged']} · откатов {sum(counts[k] for k in ROLLBACK)}", ""]
    for event in events:
        stamp = datetime.fromtimestamp(event["time"])
        line = f"{stamp:%d.%m.%Y %H:%M} · {event['key']} · {LABELS[event['result']]}"
        if event["steps"]:
            line += " · " + " → ".join(event["steps"])
        if event["digest"]:
            line += " · " + event["digest"][:12]
        lines.append(line)
    return "\n".join(lines)
