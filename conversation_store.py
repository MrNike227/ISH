# -*- coding: utf-8 -*-
"""SQLite persistence for conversations and shared serialization helpers.

This module owns chat history storage. It has no dependency on the Tkinter
application shell, so persistence can be tested and evolved independently.
"""
from __future__ import annotations

import json
import re
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from workspace_store import Workspace


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def pretty_time(value: str | None) -> str:
    if not value:
        return ""
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%d.%m.%Y %H:%M")
    except (ValueError, TypeError):
        return value


def load_json(path: Path, default: Any) -> Any:
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return default

class Store:
    """SQLite storage for chats, messages and user memories."""
    def __init__(self, path: Path) -> None:
        self.path = path
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.create_function("fold", 1, lambda value: str(value or "").casefold())
        self._create_schema()
        self.workspace = Workspace(self.db)
        self._temporary: Store | None = None

    def _create_schema(self) -> None:
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS conversations (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
            role TEXT NOT NULL CHECK(role IN ('user','assistant','system')),
            content TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            sync_id TEXT
        );
        CREATE TABLE IF NOT EXISTS chat_options (
            conversation_id TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
            pinned INTEGER NOT NULL DEFAULT 0,
            folder TEXT NOT NULL DEFAULT '',
            excluded INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages(conversation_id, id);
        """)
        columns = {str(row[1]) for row in self.db.execute("PRAGMA table_info(messages)")}
        if "sync_id" not in columns:
            self.db.execute("ALTER TABLE messages ADD COLUMN sync_id TEXT")
        self.db.execute("UPDATE messages SET sync_id=lower(hex(randomblob(16))) WHERE sync_id IS NULL OR sync_id=''")
        self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_sync_id ON messages(sync_id)")
        self.db.commit()

    def create_conversation(self, title: str = "Новый диалог") -> str:
        identifier = uuid.uuid4().hex
        stamp = now_iso()
        self.db.execute("INSERT INTO conversations(id,title,created_at,updated_at) VALUES(?,?,?,?)", (identifier, title, stamp, stamp))
        self.db.commit()
        return identifier

    def ensure_conversation(self) -> str:
        row = self.db.execute("SELECT id FROM conversations ORDER BY updated_at DESC LIMIT 1").fetchone()
        return str(row["id"]) if row else self.create_conversation()

    def _connection(self, cid: str | None) -> sqlite3.Connection:
        if self.is_temporary(cid):
            return self._temporary.db
        return self.db

    def is_temporary(self, cid: str | None) -> bool:
        return bool(self._temporary and cid and self._temporary.db.execute(
            "SELECT 1 FROM conversations WHERE id=?", (cid,)
        ).fetchone())

    def has_temporary_chats(self) -> bool:
        return bool(self._temporary and self._temporary.db.execute("SELECT 1 FROM conversations LIMIT 1").fetchone())

    def create_temporary(self) -> str:
        # A separate in-memory database never participates in file backups or sync.
        if self._temporary is None:
            self._temporary = Store(Path(":memory:"))
        return self._temporary.create_conversation("Временный диалог")

    def options(self, cid: str) -> dict:
        row = self._connection(cid).execute(
            "SELECT pinned, folder, excluded FROM chat_options WHERE conversation_id=?", (cid,)
        ).fetchone()
        result = dict(row) if row else dict(pinned=0, folder="", excluded=0)
        if self.is_temporary(cid):
            result["excluded"] = 1
        return result

    def set_options(self, cid: str, **changes) -> None:
        options = self.options(cid)
        options.update(changes)
        with self._connection(cid) as db:
            db.execute("INSERT OR REPLACE INTO chat_options VALUES(?,?,?,?)", (
                cid, bool(options["pinned"]), str(options["folder"]).strip()[:50], bool(options["excluded"])
            ))

    def list_conversations(self, search: str = "") -> list[sqlite3.Row]:
        sql = """SELECT c.*, COALESCE(o.pinned,0) pinned, COALESCE(o.folder,'') folder,
                 COALESCE(o.excluded,0) excluded,
                 (SELECT substr(content,1,160) FROM messages WHERE conversation_id=c.id
                  ORDER BY id DESC LIMIT 1) snippet
                 FROM conversations c LEFT JOIN chat_options o ON c.id=o.conversation_id"""
        term = search.strip().casefold()
        if term:
            sql += """ WHERE instr(fold(c.title),?1) OR instr(fold(o.folder),?1) OR EXISTS
                       (SELECT 1 FROM messages WHERE conversation_id=c.id AND instr(fold(content),?1))"""
        rows = list(self.db.execute(sql, (term,) if term else ()))
        if self._temporary:
            rows.extend(self._temporary.list_conversations(search))
        return sorted(rows, key=lambda row: (row["pinned"], row["updated_at"]), reverse=True)

    def conversation_ids(self) -> set[str]:
        """Return conversation IDs without treating sqlite3.Row as a dict."""
        ids = {row[0] for row in self.db.execute("SELECT id FROM conversations")}
        if self._temporary:
            ids.update(self._temporary.conversation_ids())
        return ids

    def get_conversation(self, identifier: str) -> sqlite3.Row | None:
        db = self._connection(identifier)
        return db.execute("SELECT * FROM conversations WHERE id=?", (identifier,)).fetchone()

    def rename_conversation(self, identifier: str, title: str) -> None:
        db = self._connection(identifier)
        db.execute("UPDATE conversations SET title=?,updated_at=? WHERE id=?", (title.strip()[:100] or "Новый диалог", now_iso(), identifier))
        db.commit()

    def delete_conversation(self, identifier: str) -> None:
        db = self._connection(identifier)
        db.execute("DELETE FROM conversations WHERE id=?", (identifier,))
        db.commit()

    def add_message(self, conversation_id: str, role: str, content: str, source: str = "", sync_id: str | None = None) -> None:
        stamp = now_iso()
        with self._connection(conversation_id) as db:
            db.execute(
                "INSERT INTO messages(conversation_id,role,content,source,created_at,sync_id) VALUES(?,?,?,?,?,?)",
                (conversation_id, role, content, source, stamp, sync_id or uuid.uuid4().hex),
            )
            title = ""
            if role == "user":
                title = re.sub(r"\s+", " ", content.split("\n\n[Контекст файла", 1)[0]).strip()
                if len(title) > 58:
                    title = title[:57] + "…"
            db.execute(
                "UPDATE conversations SET updated_at=?, "
                "title=CASE WHEN title='Новый диалог' AND ?<>'' THEN ? ELSE title END WHERE id=?",
                (stamp, title, title, conversation_id),
            )

    def last_answer(self, cid: str) -> str:
        row = self._connection(cid).execute(
            "SELECT content FROM messages WHERE conversation_id=? AND role='assistant' "
            "ORDER BY id DESC LIMIT 1", (cid,)
        ).fetchone()
        return row[0] if row else ""

    def folders(self) -> list[str]:
        names = {r[0] for r in self.db.execute("SELECT DISTINCT folder FROM chat_options WHERE folder<>''")}
        if self._temporary:
            names.update(self._temporary.folders())
        return sorted(names)

    def sync_conversations(self):
        """One ordered query, omitting temporary and locally excluded chats in SQL."""
        rows = self.db.execute("""
            SELECT c.id, c.title, c.created_at, c.updated_at, m.id, m.sync_id, m.role, m.content, m.source, m.created_at
            FROM conversations c LEFT JOIN chat_options o ON c.id=o.conversation_id
            LEFT JOIN messages m ON m.conversation_id=c.id
            WHERE coalesce(o.excluded,0)=0 ORDER BY c.id,m.id
        """)
        result = []
        for r in rows:
            if not result or r[0] != result[-1]["id"]:
                result.append(dict(id=r[0], title=r[1], created_at=r[2], updated_at=r[3], messages=[]))
            if r[4] is not None:
                result[-1]["messages"].append(dict(sync_id=r[5], role=r[6], content=r[7], source=r[8], created_at=r[9]))
        return result

    def get_messages(self, conversation_id: str, limit: int | None = None) -> list[sqlite3.Row]:
        db = self._connection(conversation_id)
        if limit:
            rows = db.execute("SELECT * FROM (SELECT * FROM messages WHERE conversation_id=? ORDER BY id DESC LIMIT ?) ORDER BY id", (conversation_id, limit))
        else:
            rows = db.execute("SELECT * FROM messages WHERE conversation_id=? ORDER BY id", (conversation_id,))
        return list(rows)

    def get_message_page(
        self, conversation_id: str, *, before_id: int | None = None, limit: int = 50
    ) -> list[sqlite3.Row]:
        """Read a page of history without materializing the whole conversation.

        Returned rows are oldest-first. Pass the smallest previously returned
        message ID as before_id to fetch the next (older) page.
        """
        db = self._connection(conversation_id)
        limit = max(1, min(int(limit), 500))
        if before_id is None:
            rows = db.execute(
                "SELECT * FROM messages WHERE conversation_id=? "
                "ORDER BY id DESC LIMIT ?", (conversation_id, limit)
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT * FROM messages WHERE conversation_id=? AND id<? "
                "ORDER BY id DESC LIMIT ?", (conversation_id, int(before_id), limit)
            ).fetchall()
        return list(reversed(rows))

    def search_messages(
        self, query: str, *, conversation_id: str | None = None, limit: int = 50
    ) -> list[sqlite3.Row]:
        """Safe literal substring search; no FTS query syntax is exposed."""
        term = str(query).strip()
        if not term:
            return []
        limit = max(1, min(int(limit), 200))
        sql = "SELECT * FROM messages WHERE instr(fold(content),?)"
        args = [term.casefold()]
        if conversation_id is not None:
            sql += " AND conversation_id=?"
            args.append(conversation_id)
        return list(self._connection(conversation_id).execute(
            sql + " ORDER BY id DESC LIMIT ?", (*args, limit)
        ))

    def branch_before(self, cid: str, message_id: int) -> str:
        """Editing keeps the original transcript and sync IDs intact."""
        db = self._connection(cid)
        parent = self.get_conversation(cid)
        if parent is None:
            raise ValueError("Исходный диалог не найден.")
        title = "Временный диалог" if db is not self.db else "Ветка · " + parent["title"][:80]
        branch = uuid.uuid4().hex
        stamp = now_iso()
        with db:
            db.execute("INSERT INTO conversations(id,title,created_at,updated_at) VALUES(?,?,?,?)",
                       (branch, title, stamp, stamp))
            db.execute(
                "INSERT INTO chat_options(conversation_id,pinned,folder,excluded) "
                "SELECT ?,pinned,folder,excluded FROM chat_options WHERE conversation_id=?",
                (branch, cid),
            )
            db.execute(
                "INSERT INTO conversation_projects(conversation_id,project_id) "
                "SELECT ?,project_id FROM conversation_projects WHERE conversation_id=?",
                (branch, cid),
            )
            db.execute(
                "INSERT INTO messages(conversation_id,role,content,source,created_at,sync_id) "
                "SELECT ?,role,content,source,created_at,lower(hex(randomblob(16))) FROM messages "
                "WHERE conversation_id=? AND id<? ORDER BY id", (branch, cid, message_id),
            )
        return branch

    def clear_messages(self, conversation_id: str) -> None:
        db = self._connection(conversation_id)
        db.execute("DELETE FROM messages WHERE conversation_id=?", (conversation_id,))
        db.execute("UPDATE conversations SET title='Новый диалог',updated_at=? WHERE id=?", (now_iso(), conversation_id))
        db.commit()

    def export_markdown(self, conversation_id: str) -> str:
        conversation = self.get_conversation(conversation_id)
        title = conversation["title"] if conversation else "Диалог"
        lines = [f"# {title}", "", f"Экспортировано: {pretty_time(now_iso())}", ""]
        rows = self._connection(conversation_id).execute(
            "SELECT role,content,created_at FROM messages WHERE conversation_id=? ORDER BY id", (conversation_id,)
        )
        for row in rows:
            if row["role"] == "user":
                label = "Вы"
            elif row["role"] == "assistant":
                label = "ИИ"
            else:
                continue
            lines += [f"## {label} · {pretty_time(row['created_at'])}", "", row["content"], ""]
        return "\n".join(lines)

    def import_legacy_history(self, history_path: Path) -> None:
        if self.db.execute("SELECT 1 FROM conversations LIMIT 1").fetchone():
            return
        legacy = load_json(history_path, [])
        if not isinstance(legacy, list) or not legacy:
            self.create_conversation()
            return
        cid, stamp = uuid.uuid4().hex, now_iso()
        with self.db:
            self.db.execute("INSERT INTO conversations(id,title,created_at,updated_at) VALUES(?,?,?,?)",
                            (cid, "Импортированная история", stamp, stamp))
            self.db.executemany(
                "INSERT INTO messages(conversation_id,role,content,created_at,sync_id) "
                "VALUES(?,?,?,?,lower(hex(randomblob(16))))",
                ((cid, item["role"], item["content"], stamp) for item in legacy
                 if isinstance(item, dict) and item.get("role") in ("user", "assistant")
                 and isinstance(item.get("content"), str)),
            )

    def close(self) -> None:
        if self._temporary:
            self._temporary.close()
        self.db.close()
