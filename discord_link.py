"""One Discord application per ISH installation, with isolated local replies."""
from __future__ import annotations

import json
import os
import queue
import re
from pathlib import Path
from urllib.parse import urlsplit

from app_helpers import atomic_json_save
from chat_stream import Generation
from discord_project import BotProject
from module_dependency_analyzer import _is_link
from offline import local_url

LINK = "discord_link.json"
FOLDER = "DiscordBot"
ENTRY = "bot.py"


def _validated_id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{14,19}", value):
        raise ValueError("Укажи Application ID из Discord Developer Portal (15–20 цифр).")
    return value


def load_link(data_dir: Path) -> tuple[str, BotProject] | None:
    path = data_dir / LINK
    if not os.path.lexists(path):
        return None
    if _is_link(path) or not path.is_file() or path.stat().st_size > 1024:
        raise ValueError("Проверь файл привязки discord_link.json.")
    record = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(record, dict) or record.keys() != {"application_id"}:
        raise ValueError("Некорректный файл привязки discord_link.json.")
    application_id = _validated_id(record["application_id"])
    project = BotProject(data_dir / FOLDER)
    if not project.path(ENTRY).is_file():
        raise ValueError("Восстанови файл DiscordBot/bot.py.")
    return application_id, project


def bind_link(data_dir: Path, application_id: str, *, previous_id: str = "") -> tuple[str, BotProject]:
    """Only explicit binding creates files. Never adopt an existing unlinked Python project."""
    _validated_id(application_id)
    current = load_link(data_dir)
    if (current[0] if current else "") != previous_id:
        raise ValueError("Привязка бота изменилась вне ИШ. Перезапусти программу.")
    temp = data_dir / (LINK + ".tmp")
    if os.path.lexists(temp) and _is_link(temp):
        raise ValueError("Проверь временный файл привязки Discord.")
    if current:
        project = current[1]
    else:
        try:
            project = BotProject.create(data_dir, FOLDER)
        except FileExistsError as exc:
            raise ValueError("Папка DiscordBot уже существует. Проверь её и перенеси в безопасное место.") from exc
    atomic_json_save(data_dir / LINK, {"application_id": application_id})
    return application_id, project


def local_model(config: dict) -> str:
    url = str(config.get("ollama_url", ""))
    model = str(config.get("ollama_model") or "").strip()
    if not local_url(url) or model.lower().endswith((":cloud", "-cloud")):
        return ""
    parts = urlsplit(url)
    if parts.username is not None or parts.password is not None or parts.path.strip("/") or parts.query or parts.fragment:
        return ""
    return model


def answer_question(call_ollama, url: str, model: str, question: str, *, job: Generation | None = None) -> str:
    # A private, non-streaming job selects ISH's loopback-only transport (no proxy,
    # redirects or cloud fallback). Do not pass the app configuration, chats or tools.
    settings = dict(ollama_url=url, ollama_model=model, local_only=True, stream_replies=False,
                    job=job or Generation(queue.SimpleQueue(), None), resource_pressure=True)
    if not local_model(settings):
        return "Настрой локальную модель Ollama в ИШ."
    messages = [
        {"role": "system", "content": "Ты ИШ. Ответь кратко, до 1900 символов. Тебе доступен только этот вопрос."},
        {"role": "user", "content": question},
    ]
    try:
        answer = call_ollama(settings, messages).strip()
        if answer:
            return answer if len(answer) <= 2000 else answer[:1999] + "…"
    except Exception:
        # Local exceptions may include private URLs, headers or returned content.
        pass
    return "ИШ не получила ответ. Проверь локальную модель Ollama."
