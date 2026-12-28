"""Local project knowledge and application scheduler, backed by the chat database."""
from __future__ import annotations

import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY, title TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS conversation_projects (
    conversation_id TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS project_chats ON conversation_projects(project_id);
CREATE TABLE IF NOT EXISTS project_memory (
    project_id INTEGER PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
    records TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS materials (
    id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    type TEXT NOT NULL, title TEXT NOT NULL, content TEXT NOT NULL, changed TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS project_items ON materials(project_id, changed);
CREATE TABLE IF NOT EXISTS scheduled_tasks (
    id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    action TEXT NOT NULL, body TEXT NOT NULL, due INTEGER NOT NULL, interval INTEGER NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);
INSERT OR IGNORE INTO projects(id,title) VALUES (1,'Мои материалы');
"""


class Workspace:
    def __init__(self, db: sqlite3.Connection):
        self.db = db
        db.executescript(SCHEMA)

    def projects(self):
        return list(self.db.execute("SELECT id,title FROM projects ORDER BY id"))

    def add_project(self, title):
        if not title.strip():
            raise ValueError("Нужно название проекта.")
        with self.db:
            return self.db.execute("INSERT INTO projects(title) VALUES(?)", (title.strip()[:80],)).lastrowid

    def save(self, project, title, content, kind="Заметка", item=None):
        if not title.strip() or not content.strip():
            raise ValueError("Введи заголовок и текст.")
        with self.db:
            if item is None:
                return self.db.execute("INSERT INTO materials(project_id,type,title,content) VALUES(?,?,?,?)",
                                       (project, kind, title.strip(), content)).lastrowid
            self.db.execute("UPDATE materials SET title=?,content=?,changed=CURRENT_TIMESTAMP WHERE id=? AND project_id=?",
                            (title.strip(), content, item, project))
            return item

    def search(self, project, query=""):
        return list(self.db.execute(
            "SELECT id,type,title,changed FROM materials WHERE project_id=? AND "
            "instr(fold(title||' '||content),?) ORDER BY changed DESC,id DESC",
            (project, query.strip().casefold())))

    def material(self, item):
        return self.db.execute("SELECT * FROM materials WHERE id=?", (item,)).fetchone()

    def remove(self, item):
        with self.db:
            self.db.execute("DELETE FROM materials WHERE id=?", (item,))

    def schedule(self, project, action, body, due, interval):
        if action not in ("Напоминание", "Исследование", "Запись в журнал") or not body.strip():
            raise ValueError("Укажи действие и текст задачи.")
        if interval < 0:
            raise ValueError("Отрицательный интервал.")
        with self.db:
            return self.db.execute("INSERT INTO scheduled_tasks(project_id,action,body,due,interval) VALUES(?,?,?,?,?)",
                                   (project, action, body.strip(), int(due), int(interval))).lastrowid

    def tasks(self):
        return list(self.db.execute("SELECT * FROM scheduled_tasks ORDER BY active DESC,due"))

    def cancel(self, ident):
        with self.db:
            self.db.execute("DELETE FROM scheduled_tasks WHERE id=?", (ident,))

    def claim(self, now, web_available):
        """Advance the occurrence before dispatch. Missed intervals only fire once."""
        with self.db:
            row = self.db.execute("SELECT * FROM scheduled_tasks WHERE active=1 AND due<=? "
                                  "AND (action<>'Исследование' OR ?) ORDER BY due,id LIMIT 1",
                                  (now, web_available)).fetchone()
            if row is None:
                return None
            due, period = row["due"], row["interval"]
            if period:
                due += ((now - due) // period + 1) * period
            self.db.execute("UPDATE scheduled_tasks SET active=?,due=? WHERE id=?",
                            (bool(period), due, row["id"]))
            if row["action"] == "Запись в журнал":
                self.db.execute("INSERT INTO materials(project_id,type,title,content) VALUES(?,?,?,?)",
                                (row["project_id"], "Журнал", row["body"][:48], row["body"]))
            return row
