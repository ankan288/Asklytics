"""Persistent analytics session store backed by auth.db with TTL, ownership binding, and restart survival."""
import uuid
import time
import json
import sqlite3
import logging
from typing import Optional
from app.config import get_settings
from app.database.init_auth_tables import connect_auth_db

logger = logging.getLogger(__name__)
SESSION_TTL = 3600  # 1 hour
MAX_HISTORY = 10    # keep last 10 turns per session


def _get_conn() -> sqlite3.Connection:
    auth_db = getattr(get_settings(), "auth_db_path", "./auth.db") or "./auth.db"
    conn = connect_auth_db(auth_db, row_factory=True)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS analytics_sessions (
            session_id TEXT PRIMARY KEY,
            user_id TEXT,
            datasource_id TEXT NOT NULL DEFAULT 'default',
            history_json TEXT NOT NULL DEFAULT '[]',
            state_json TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL,
            last_used REAL NOT NULL,
            expires_at REAL NOT NULL
        )
    """)
    return conn


def create_session(datasource_id: str = "default", user_id: Optional[str] = None) -> str:
    session_id = str(uuid.uuid4())
    now = time.time()
    expires_at = now + SESSION_TTL
    conn = _get_conn()
    try:
        conn.execute(
            """
            INSERT INTO analytics_sessions
                (session_id, user_id, datasource_id, history_json, state_json, created_at, last_used, expires_at)
            VALUES (?, ?, ?, '[]', '{}', ?, ?, ?)
            """,
            (session_id, user_id, datasource_id, now, now, expires_at),
        )
        conn.commit()
    finally:
        conn.close()
    _cleanup_expired()
    return session_id


class _PersistentSessionDict(dict):
    """Dict wrapper that persists TTL mutations (e.g. last_used) straight back to SQLite."""

    def __init__(self, session_id: str, data: dict):
        super().__init__(data)
        self._session_id = session_id

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        if key == "last_used":
            conn = _get_conn()
            try:
                conn.execute(
                    "UPDATE analytics_sessions SET last_used = ?, expires_at = ? WHERE session_id = ?",
                    (float(value), float(value) + SESSION_TTL, self._session_id),
                )
                conn.commit()
            finally:
                conn.close()


def get_session(session_id: str, user_id: Optional[str] = None) -> Optional[dict]:
    conn = _get_conn()
    try:
        row = conn.execute(
            "SELECT * FROM analytics_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if not row:
            return None

        now = time.time()
        # Enforce expiry
        if now - row["last_used"] > SESSION_TTL or now > row["expires_at"]:
            conn.execute("DELETE FROM analytics_sessions WHERE session_id = ?", (session_id,))
            conn.commit()
            return None

        if user_id is not None and row["user_id"] is not None and row["user_id"] != user_id:
            raise PermissionError("Forbidden: Session belongs to another account.")

        conn.execute(
            "UPDATE analytics_sessions SET last_used = ?, expires_at = ? WHERE session_id = ?",
            (now, now + SESSION_TTL, session_id),
        )
        conn.commit()

        return _PersistentSessionDict(
            row["session_id"],
            {
                "session_id": row["session_id"],
                "datasource_id": row["datasource_id"],
                "user_id": row["user_id"],
                "history": json.loads(row["history_json"] or "[]"),
                "created_at": row["created_at"],
                "last_used": now,
            },
        )
    finally:
        conn.close()


def assert_session_owner(session_id: str, user_id: Optional[str]) -> None:
    """Verify that an existing session belongs to user_id."""
    conn = _get_conn()
    try:
        row = conn.execute(
            "SELECT user_id FROM analytics_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row and row["user_id"] is not None and row["user_id"] != user_id:
            raise PermissionError("Forbidden: Session belongs to another account.")
    finally:
        conn.close()


def append_history(session_id: str, user_prompt: str, sql: str, chart_titles: list[str]) -> None:
    conn = _get_conn()
    try:
        row = conn.execute(
            "SELECT history_json FROM analytics_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if not row:
            return
        history = json.loads(row["history_json"] or "[]")
        history.append({
            "user_prompt": user_prompt,
            "sql": sql,
            "chart_titles": chart_titles,
        })
        history = history[-MAX_HISTORY:]
        now = time.time()
        conn.execute(
            "UPDATE analytics_sessions SET history_json = ?, last_used = ?, expires_at = ? WHERE session_id = ?",
            (json.dumps(history), now, now + SESSION_TTL, session_id),
        )
        conn.commit()
    finally:
        conn.close()


def get_history(session_id: str) -> list[dict]:
    conn = _get_conn()
    try:
        row = conn.execute(
            "SELECT history_json, last_used, expires_at FROM analytics_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if not row:
            return []
        now = time.time()
        if now - row["last_used"] > SESSION_TTL or now > row["expires_at"]:
            return []
        return json.loads(row["history_json"] or "[]")
    finally:
        conn.close()


def delete_session(session_id: str, user_id: Optional[str] = None) -> bool:
    if user_id is not None:
        assert_session_owner(session_id, user_id)
    conn = _get_conn()
    try:
        cur = conn.execute("DELETE FROM analytics_sessions WHERE session_id = ?", (session_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def rebind_session_datasource(session_id: str, datasource_id: str, user_id: Optional[str] = None) -> None:
    """Explicitly switch a session's bound datasource while resetting incompatible history and state."""
    if user_id is not None:
        assert_session_owner(session_id, user_id)
    now = time.time()
    conn = _get_conn()
    try:
        conn.execute(
            """
            UPDATE analytics_sessions
            SET datasource_id = ?, history_json = '[]', state_json = '{}', last_used = ?, expires_at = ?
            WHERE session_id = ?
            """,
            (datasource_id, now, now + SESSION_TTL, session_id),
        )
        conn.commit()
    finally:
        conn.close()


def _cleanup_expired() -> None:
    now = time.time()
    conn = _get_conn()
    try:
        cur = conn.execute(
            "DELETE FROM analytics_sessions WHERE (? - last_used) > ? OR ? > expires_at",
            (now, SESSION_TTL, now),
        )
        conn.commit()
        if cur.rowcount:
            logger.info(f"Cleaned up {cur.rowcount} expired analytics sessions.")
    finally:
        conn.close()
