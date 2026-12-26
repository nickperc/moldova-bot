"""Постоянное хранилище бота (SQLite)."""
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import config

_SCHEMA = """
CREATE TABLE IF NOT EXISTS magarych (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id         INTEGER NOT NULL,
    debtor_id       INTEGER,
    debtor_username TEXT,
    debtor_name     TEXT NOT NULL,
    reason          TEXT NOT NULL,
    created_by      INTEGER NOT NULL,
    created_at      TEXT NOT NULL,
    closed_by       INTEGER,
    closed_at       TEXT
);
CREATE INDEX IF NOT EXISTS idx_magarych_chat ON magarych (chat_id, closed_at);
"""


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(config.DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        with conn:  # commit при успехе, rollback при ошибке
            yield conn
    finally:
        conn.close()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init_db() -> None:
    Path(config.DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    with _connect() as conn:
        conn.executescript(_SCHEMA)


def add_magarych(
    chat_id: int,
    debtor_id: int | None,
    debtor_username: str | None,
    debtor_name: str,
    reason: str,
    created_by: int,
) -> int:
    with _connect() as conn:
        cur = conn.execute(
            "INSERT INTO magarych (chat_id, debtor_id, debtor_username, debtor_name,"
            " reason, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (chat_id, debtor_id, debtor_username, debtor_name, reason, created_by, _now()),
        )
        return cur.lastrowid


def get_magarych(chat_id: int, record_id: int) -> sqlite3.Row | None:
    with _connect() as conn:
        return conn.execute(
            "SELECT * FROM magarych WHERE chat_id = ? AND id = ?", (chat_id, record_id)
        ).fetchone()


def list_magarych(chat_id: int) -> list[sqlite3.Row]:
    """Все записи чата, открытые и закрытые, от старых к новым."""
    with _connect() as conn:
        return conn.execute(
            "SELECT * FROM magarych WHERE chat_id = ? ORDER BY id", (chat_id,)
        ).fetchall()


def close_magarych(chat_id: int, record_id: int, closed_by: int) -> bool:
    """False, если запись уже закрыта или удалена."""
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE magarych SET closed_by = ?, closed_at = ?"
            " WHERE chat_id = ? AND id = ? AND closed_at IS NULL",
            (closed_by, _now(), chat_id, record_id),
        )
        return cur.rowcount == 1


def delete_magarych(chat_id: int, record_id: int) -> bool:
    with _connect() as conn:
        cur = conn.execute(
            "DELETE FROM magarych WHERE chat_id = ? AND id = ?", (chat_id, record_id)
        )
        return cur.rowcount == 1


def migrate_chat(old_chat_id: int, new_chat_id: int) -> None:
    """Группа стала супергруппой: Telegram выдаёт ей новый ID."""
    with _connect() as conn:
        conn.execute(
            "UPDATE magarych SET chat_id = ? WHERE chat_id = ?", (new_chat_id, old_chat_id)
        )
