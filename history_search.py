"""Private, read-only search over saved messages. No persistent index or remote API."""
from __future__ import annotations

import heapq
import http.client
import json
import math
import re
import sqlite3
import threading
from contextlib import closing
from dataclasses import dataclass, replace
from itertools import islice
from pathlib import Path

from chat_stream import Stopped, cancellable_connection
from intelligent_memory import _cosine, _expanded_tokens, _tokens, contains_sensitive_data
from offline import local_url
from ollama_profile import _connection, background_request, cloud_model, installed


BATCH = 16
LIMIT = 50
_MAX_LENGTH = 65536
_SECRET = re.compile(r"(?i)-----BEGIN [A-Z ]*PRIVATE KEY|\bauthorization\s*[:=]")


def protected_text(text):
    # Overlap windows to catch keys across boundaries while bounding regex work
    # for long unbroken words (e.g. encoded data pasted into a conversation).
    return bool(_SECRET.search(text)) or any(
        contains_sensitive_data(text[i:i + 512]) for i in range(0, len(text), 384)
    )


@dataclass(frozen=True)
class Hit:
    conversation: str
    message: int
    title: str
    project: str
    author: str
    timestamp: str
    excerpt: str


@dataclass(frozen=True)
class SearchResult:
    hits: tuple[Hit, ...]
    scanned: int
    semantic: bool
    reason: str


def _check(stop):
    if stop.is_set():
        raise Stopped()


def _embeddings(base, model, texts, stop):
    """Use a direct loopback connection with neither proxy nor redirects."""
    body = json.dumps({"model": model, "input": texts, "keep_alive": "1m"},
                      ensure_ascii=False).encode("utf-8")
    with (background_request(stop), closing(_connection(base, timeout=12)) as conn,
          cancellable_connection(conn, stop)):
        conn.request("POST", "/api/embed", body=body, headers={"Content-Type": "application/json"})
        with closing(conn.getresponse()) as response:
            if response.status != 200:
                raise ValueError("Ollama не вернула векторы.")
            data = json.loads(response.read(4 << 20))
    vectors = data.get("embeddings") if isinstance(data, dict) else None
    if not isinstance(vectors, list) or len(vectors) != len(texts):
        raise ValueError("Неполный ответ Ollama.")
    for vector in vectors:
        if (not isinstance(vector, list) or not 1 <= len(vector) <= 4096
                or any(type(v) not in (int, float) or not math.isfinite(v) or abs(v) > 1e10 for v in vector)
                or not any(vector)):
            raise ValueError("Некорректный вектор.")
    return vectors


def _model_reason(base, model, enabled, pressure, stop):
    if not enabled:
        return "Смысловой поиск отключён в настройках памяти."
    if pressure:
        return "Высокая нагрузка на компьютер."
    if not local_url(base) or not model or cloud_model(model):
        return "Нужна локальная модель эмбеддингов."
    names = installed(base, timeout=3, cancel=stop)
    if model not in names and model + ":latest" not in names:
        return "Модель эмбеддингов не установлена локально."
    return ""


def _batches(db, project, all_projects, stop):
    # Keyset pagination releases the read lock between calls to Ollama.
    before = None
    scope = "" if all_projects else " AND p.project_id IS ?"
    while True:
        _check(stop)
        sql = """
            SELECT m.id, m.conversation_id, m.role, m.created_at, m.content,
                   substr(c.title, 1, 100) title, substr(j.title, 1, 80) project
              FROM messages m JOIN conversations c ON c.id=m.conversation_id
              LEFT JOIN chat_options o ON o.conversation_id=c.id
              LEFT JOIN conversation_projects p ON p.conversation_id=c.id
              LEFT JOIN projects j ON j.id=p.project_id
             WHERE m.role IN ('user','assistant') AND coalesce(o.excluded,0)=0
               AND m.source <> 'Vision' AND length(m.content) BETWEEN 1 AND ?
               AND instr(m.content,'[Контекст файла:')=0
        """ + scope
        params = [_MAX_LENGTH] if all_projects else [_MAX_LENGTH, project]
        if before is not None:
            sql += " AND m.id < ?"
            params.append(before)
        rows = db.execute(sql + " ORDER BY m.id DESC LIMIT ?", (*params, BATCH)).fetchall()
        if not rows:
            return
        before = rows[-1]["id"]
        eligible = []
        for row in rows:
            _check(stop)
            if row["content"].strip() and not protected_text(row["content"]):
                eligible.append(row)
        if eligible:
            yield eligible
        if len(rows) < BATCH:
            return


def _candidate(row, query, terms):
    text = " ".join(row["content"].split())
    folded = text.casefold()
    position = folded.find(query)
    if position >= 0:
        lexical = 1.0
    else:
        matches = terms.intersection(_tokens(folded))
        lexical = min(.92, len(matches) / max(1, len(terms)))
        position = min((folded.find(word) for word in matches), default=0)
    # Keep only a short preview in the final list of results.
    start = max(0, position - 48)
    excerpt = ("…" if start else "") + text[start:start + 190] + ("…" if len(text) > start + 190 else "")
    title, project = row["title"], row["project"] or ""
    hit = Hit(row["conversation_id"], row["id"], "Диалог" if protected_text(title) else title,
              "Проект" if protected_text(project) else project,
              "Вы" if row["role"] == "user" else "ИШ", row["created_at"], excerpt)
    return lexical, hit, text


def _passages(candidates):
    for score, hit, text in candidates:
        for i in range(0, len(text), 1000):
            yield score, hit, text[i:i + 1200]
            if i + 1200 >= len(text):
                break


def _rank_semantic(candidates, vector, base, model, stop):
    """Cover the full reply with overlapping passages, retaining one hit per message."""
    best = {}
    passages = _passages(candidates)
    while batch := list(islice(passages, BATCH)):
        _check(stop)
        vectors = _embeddings(base, model, [item[2] for item in batch], stop)
        for (score, hit, passage), other in zip(batch, vectors, strict=True):
            if len(vector) != len(other):
                raise ValueError("Размерность изменилась.")
            similarity = max(0.0, _cosine(vector, other))
            if not score and similarity < .4:
                continue
            rank = .68 * similarity + .32 * score
            if hit.message not in best or rank > best[hit.message][0]:
                if not score:
                    hit = replace(hit, excerpt=passage[:190] + ("…" if len(passage) > 190 else ""))
                best[hit.message] = rank, hit
    return best.values()


def _offer(heap, score, hit):
    item = (score, hit.message, hit)
    if len(heap) < LIMIT:
        heapq.heappush(heap, item)
    elif item > heap[0]:
        heapq.heapreplace(heap, item)


_UNAVAILABLE = (OSError, ValueError, RuntimeError, TypeError, KeyError, OverflowError,
                RecursionError, http.client.HTTPException)


def search_history(path: Path, query: str, stop: threading.Event, *, project=None, all_projects=False,
                   base="", model="", enabled=False, pressure=False, progress=None):
    """Bound memory to a database batch plus top results, independent of history size."""
    _check(stop)
    query = " ".join(query.split())
    if not 1 <= len(query) <= 300 or protected_text(query):
        raise ValueError("Нужен запрос до 300 символов без личных данных и ключей.")
    terms = _expanded_tokens(query)
    lexical, semantic = [], []
    scanned = 0
    vector = None
    reason = ""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        db.set_progress_handler(stop.is_set, 1000)
        try:
            for rows in _batches(db, project, all_projects, stop):
                candidates = [_candidate(row, query.casefold(), terms) for row in rows]
                for score, hit, _ in candidates:
                    if score:
                        _offer(lexical, score, hit)
                scanned += len(candidates)
                if progress:
                    progress(scanned)
                _check(stop)
                if reason:
                    continue
                try:
                    if vector is None:
                        reason = _model_reason(base, model, enabled, pressure, stop)
                        if reason:
                            continue
                        vector = _embeddings(base, model, [query], stop)[0]
                    for rank, hit in _rank_semantic(candidates, vector, base, model, stop):
                        _offer(semantic, rank, hit)
                except _UNAVAILABLE:
                    # Do not mix scores across incompatible or partially processed batches.
                    reason = "Нет ответа от локальной модели эмбеддингов."
        except sqlite3.OperationalError:
            _check(stop)
            raise
    _check(stop)
    used = vector is not None and not reason
    hits = tuple(entry[2] for entry in sorted(semantic if used else lexical, reverse=True))
    return SearchResult(hits, scanned, used, reason)


def still_available(db, hit, project, all_projects):
    """Check permissions and identity again just before navigating to a result."""
    row = db.execute("""
        SELECT m.content, p.project_id FROM messages m
          LEFT JOIN chat_options o ON o.conversation_id=m.conversation_id
          LEFT JOIN conversation_projects p ON p.conversation_id=m.conversation_id
         WHERE m.id=? AND m.conversation_id=? AND coalesce(o.excluded,0)=0
           AND m.role IN ('user','assistant') AND m.source<>'Vision'
           AND length(m.content) BETWEEN 1 AND ? AND instr(m.content,'[Контекст файла:')=0
    """, (hit.message, hit.conversation, _MAX_LENGTH)).fetchone()
    return bool(row and (all_projects or row["project_id"] == project)
                and not protected_text(row["content"]))
