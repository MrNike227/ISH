# -*- coding: utf-8 -*-
"""Opt-in, privacy-filtered access to the community knowledge catalogue.

This module never reads local chats, memories, settings, files or credentials.
Callers must explicitly provide a single public knowledge item for submission.
New submissions are private to their author until moderation approves them.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

MAX_TITLE_CHARS = 180
MAX_CONTENT_CHARS = 12000
MAX_QUERY_CHARS = 160
MAX_RESULTS = 30
EMAIL_RE = re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b")
PHONE_RE = re.compile(r"(?<!\w)(?:\+?\d[\d ()-]{7,}\d)(?!\w)")
SECRET_RE = re.compile(r"(?i)\b(?:sk-[A-Za-z0-9_-]{16,}|sb_secret_[A-Za-z0-9_-]+|gh[pousr]_[A-Za-z0-9]{20,})\b")
PRIVATE_MARKERS = (
    "мой пароль", "моя почта", "мой адрес", "мой телефон", "меня зовут",
    "my password", "my email", "my address", "my phone", "my name is",
)


class SharedKnowledgeError(RuntimeError):
    """Safe, actionable error from the shared knowledge service."""


def sanitize_public_text(value: str, *, max_chars: int = MAX_CONTENT_CHARS) -> str:
    """Remove common personal identifiers and reject likely personal disclosures."""
    if not isinstance(value, str):
        raise SharedKnowledgeError("Текст знания должен быть строкой.")
    text = value.replace("\x00", "").strip()
    if not text:
        raise SharedKnowledgeError("Нельзя отправить пустое знание.")
    lowered = text.casefold()
    if any(marker in lowered for marker in PRIVATE_MARKERS):
        raise SharedKnowledgeError("Похоже, текст содержит личные сведения. Удали их перед публикацией.")
    text = SECRET_RE.sub("[СЕКРЕТ УДАЛЁН]", text)
    text = EMAIL_RE.sub("[EMAIL УДАЛЁН]", text)
    text = PHONE_RE.sub("[ТЕЛЕФОН УДАЛЁН]", text)
    text = re.sub(r"(?i)\b(?:bearer\s+)[A-Za-z0-9._~-]{16,}", "Bearer [ТОКЕН УДАЛЁН]", text)
    text = text[:max_chars].strip()
    if len(text) < 20:
        raise SharedKnowledgeError("После проверки осталось слишком мало полезного текста.")
    return text


def validate_source_url(value: str) -> str:
    url = str(value or "").strip()
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise SharedKnowledgeError("Источник должен быть публичной HTTPS-ссылкой без логина и пароля.")
    if len(url) > 2048:
        raise SharedKnowledgeError("Ссылка на источник слишком длинная.")
    return url


def build_knowledge_record(title: str, content: str, source_url: str, category: str = "general", language: str = "ru") -> dict[str, Any]:
    clean_title = sanitize_public_text(title, max_chars=MAX_TITLE_CHARS)
    clean_content = sanitize_public_text(content)
    source = validate_source_url(source_url)
    clean_category = re.sub(r"[^a-z0-9_-]", "", str(category or "general").casefold())[:32] or "general"
    clean_language = str(language or "ru").casefold()
    if clean_language not in {"ru", "en", "nl", "de", "fr", "es", "other"}:
        clean_language = "other"
    digest_source = "\n".join((clean_title.casefold(), clean_content.casefold(), source)).encode("utf-8")
    return {
        "title": clean_title,
        "content": clean_content,
        "source_url": source,
        "category": clean_category,
        "language": clean_language,
        "content_hash": hashlib.sha256(digest_source).hexdigest(),
    }


class SharedKnowledgeClient:
    """Supabase REST client for the shared, moderated knowledge table.

    Use a normal authenticated user's access token and public/publishable key.
    Never pass a service-role key from a desktop application.
    """
    def __init__(self, project_url: str, publishable_key: str, access_token: str, timeout: int = 15) -> None:
        parsed = urlsplit(str(project_url or "").strip().rstrip("/"))
        host = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme != "https" or not host.endswith(".supabase.co") or parsed.username or parsed.password or parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
            raise SharedKnowledgeError("Укажи корректный HTTPS URL проекта Supabase.")
        if not publishable_key or not access_token:
            raise SharedKnowledgeError("Для общей базы требуется подключённый аккаунт Supabase.")
        if "service_role" in publishable_key.casefold() or publishable_key.casefold().startswith("sb_secret_"):
            raise SharedKnowledgeError("Нельзя использовать service-role/secret key в настольном приложении.")
        self.base_url = f"https://{host}"
        self.publishable_key = str(publishable_key).strip()
        self.access_token = str(access_token).strip()
        self.timeout = max(5, min(int(timeout), 30))

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None, prefer: str = "") -> Any:
        import json
        headers = {
            "apikey": self.publishable_key,
            "Authorization": "Bearer " + self.access_token,
            "Accept": "application/json",
            "User-Agent": "MoyaIshka/4.3.3-shared-knowledge",
        }
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if prefer:
            headers["Prefer"] = prefer
        request = Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urlopen(request, timeout=self.timeout) as response:
                raw = response.read(2 * 1024 * 1024 + 1)
            if len(raw) > 2 * 1024 * 1024:
                raise SharedKnowledgeError("Ответ общей базы превышает допустимый размер.")
            return json.loads(raw.decode("utf-8")) if raw else None
        except HTTPError as exc:
            detail = exc.read(2000).decode("utf-8", errors="replace")
            if exc.code in {401, 403}:
                raise SharedKnowledgeError("Нет доступа к общей базе. Проверь вход и SQL-политики Supabase.") from exc
            if exc.code == 409 or "23505" in detail:
                raise SharedKnowledgeError("Это знание уже отправлялось ранее.") from exc
            raise SharedKnowledgeError(f"Ошибка общей базы HTTP {exc.code}: {detail[:500]}") from exc
        except URLError as exc:
            raise SharedKnowledgeError(f"Не удалось подключиться к общей базе: {exc.reason}") from exc
        except TimeoutError as exc:
            raise SharedKnowledgeError("Общая база не ответила вовремя.") from exc
        except (ValueError, UnicodeError) as exc:
            raise SharedKnowledgeError("Общая база вернула некорректный ответ.") from exc

    def submit(self, title: str, content: str, source_url: str, category: str = "general", language: str = "ru") -> dict[str, Any]:
        """Submit one explicitly selected public item; status is always pending."""
        record = build_knowledge_record(title, content, source_url, category, language)
        result = self._request("POST", "/rest/v1/shared_knowledge", record, "return=representation")
        if not isinstance(result, list) or not result or not isinstance(result[0], dict):
            raise SharedKnowledgeError("Знание отправлено, но сервер не подтвердил запись.")
        return result[0]

    def search(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        if not isinstance(query, str):
            raise SharedKnowledgeError("Поисковый запрос должен быть строкой.")
        term = query.replace("\\x00", "").strip()
        term = SECRET_RE.sub("", term)
        term = EMAIL_RE.sub("", term)
        term = PHONE_RE.sub("", term)
        # Restrict filter characters to avoid PostgREST filter injection.
        term = re.sub(r"[^\w\s.-]", " ", term, flags=re.UNICODE).strip()[:MAX_QUERY_CHARS]
        if len(term) < 2:
            return []
        params = urlencode({
            "select": "id,title,content,source_url,category,language,created_at",
            "status": "eq.approved",
            "or": f"(title.ilike.*{term}*,content.ilike.*{term}*)",
            "order": "created_at.desc",
            "limit": str(max(1, min(int(limit), MAX_RESULTS))),
        })
        result = self._request("GET", "/rest/v1/shared_knowledge?" + params)
        if not isinstance(result, list):
            raise SharedKnowledgeError("Общая база вернула неожиданный формат результатов.")
        return [row for row in result if isinstance(row, dict)]
