"""Chat-scoped access to legacy personal memory and isolated local project records.

All database access happens on the Store owner thread. The model worker receives
a snapshot of exactly one scope, never a connection or the whole project list.
"""
from __future__ import annotations

import json
import re
import sqlite3

from ai_router import requires_local, sensitive_text
from auto_memory import extract_memory_candidate
from intelligent_memory import MAX_MEMORY_TEXT, add_or_update_memory, contains_sensitive_data, normalize_memory_metadata


_CORRECTION = re.compile(r"(?:запомни\s+)?(?:поправка|исправление)\s*[:—]\s*(.{3,500})", re.I)
_PREFERENCE = re.compile(r"(?:всегда|впредь|по умолчанию) (?:отвечай|пиши|обращайся ко мне) .{2,170}", re.I)


def chat_project(store, cid):
    if store.is_temporary(cid):
        return None, ""
    row = store.db.execute(
        "SELECT p.id,p.title FROM conversation_projects c JOIN projects p ON p.id=c.project_id "
        "WHERE c.conversation_id=?", (cid,),
    ).fetchone()
    return (row[0], row[1]) if row else (None, "")


def set_chat_project(store, cid, project):
    """Bind a chat once. Moving an existing history would carry its private context across scopes."""
    if store.is_temporary(cid) or store.options(cid)["excluded"]:
        raise ValueError("Для проекта нужен обычный диалог.")
    if chat_project(store, cid)[0] == project:
        return
    if store.db.execute("SELECT 1 FROM messages WHERE conversation_id=? LIMIT 1", (cid,)).fetchone():
        raise ValueError("Для другой памяти создайте новый диалог.")
    with store.db as db:
        db.execute("DELETE FROM conversation_projects WHERE conversation_id=?", (cid,))
        if project is not None:
            db.execute("INSERT INTO conversation_projects(conversation_id,project_id) VALUES(?,?)", (cid, project))


def read_records(host, project):
    if project is None:
        return normalize_memory_metadata(host.config.get("memory", []), host.config.get("memory_metadata", []))
    row = host.store.db.execute("SELECT records FROM project_memory WHERE project_id=?", (project,)).fetchone()
    if not row:
        return [], []
    try:
        records = json.loads(row[0])
        if (isinstance(records, list) and all(
                isinstance(item, list) and len(item) == 2 and isinstance(item[0], str) and isinstance(item[1], dict)
                for item in records)):
            return normalize_memory_metadata([item[0] for item in records], [item[1] for item in records])
    except (TypeError, ValueError, RecursionError):
        pass
    raise ValueError("Не удалось прочитать память проекта. Проверьте резервную копию базы.")


def write_records(host, project, texts, metadata):
    """Project records are part of the local database, never the personal cloud settings."""
    if project is None:
        return host.save_config({"memory": texts, "memory_metadata": metadata}) is not False
    with host.store.db as db:
        if texts:
            encoded = json.dumps(list(zip(texts, metadata, strict=True)), ensure_ascii=False)
            db.execute("INSERT OR REPLACE INTO project_memory(project_id,records) VALUES(?,?)", (project, encoded))
        else:
            db.execute("DELETE FROM project_memory WHERE project_id=?", (project,))
    return True


def _private(host, cid):
    return (requires_local(host.config) or host.store.is_temporary(cid)
            or bool(host.store.options(cid)["excluded"]) or not host.store.get_conversation(cid))


def chat_memory_config(host, cid, private):
    snapshot = dict(host.config, memory=[], memory_metadata=[])
    if private or _private(host, cid):
        return snapshot
    try:
        project, _ = chat_project(host.store, cid)
        snapshot["memory"], snapshot["memory_metadata"] = read_records(host, project)
    except (ValueError, sqlite3.Error):
        host.notify("Не удалось прочитать память. Ответ будет подготовлен без неё.")
    return snapshot


def remember_chat(host, cid, prompt, *, correction=False):
    """Save only explicit user statements. Never persist the previous model reply."""
    if _private(host, cid) or (not correction and not host.config.get("auto_memory", True)):
        return "disabled"
    prompt = prompt.strip()
    if (sensitive_text(prompt) or contains_sensitive_data(prompt) or
            "[Контекст файла:" in prompt or not 1 <= len(prompt) <= MAX_MEMORY_TEXT):
        return "blocked"
    if not correction:
        if "?" in prompt or "\n" in prompt:
            return "ignored"
        match = _CORRECTION.fullmatch(prompt)
        if match:
            correction = True
            prompt = match.group(1).strip()
        elif not _PREFERENCE.fullmatch(prompt):
            prompt = extract_memory_candidate(prompt)
            if not prompt:
                return "ignored"
    try:
        project, _ = chat_project(host.store, cid)
        texts, metadata = read_records(host, project)
        texts, metadata, action = add_or_update_memory(
            texts, metadata, prompt, source="correction" if correction else "automatic")
        if action in ("empty", "blocked"):
            return action
        return action if write_records(host, project, texts, metadata) else "error"
    except (OSError, sqlite3.Error, ValueError):
        host.notify("Не удалось сохранить запись. Проверьте доступ к памяти.")
        return "error"
