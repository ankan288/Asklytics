"""
Asklytics: Conversation & profile storage service.
Uses Supabase PostgreSQL when configured; seamlessly falls back to local SQLite auth.db
so conversation history and turns persist reliably in Local Built-in Auth mode.
"""
import uuid
import json
import sqlite3
import logging
from datetime import datetime
from typing import Optional
from supabase import create_client, Client
from app.config import get_settings
from app.database.init_auth_tables import connect_auth_db

logger = logging.getLogger(__name__)

_supabase_client: Client = None


def _use_supabase() -> bool:
    s = get_settings()
    return bool(s.supabase_url and s.supabase_key)


def _get_auth_conn() -> sqlite3.Connection:
    auth_db = getattr(get_settings(), "auth_db_path", "./auth.db") or "./auth.db"
    return connect_auth_db(auth_db, row_factory=True)


def get_supabase_client() -> Client:
    """Get or initialize the Supabase client."""
    global _supabase_client
    if _supabase_client is None:
        settings = get_settings()
        if not settings.supabase_url:
            raise ValueError("SUPABASE_URL not set in .env")
        if not settings.supabase_key:
            raise ValueError("SUPABASE_KEY not set in .env")
        _supabase_client = create_client(settings.supabase_url, settings.supabase_key)
    return _supabase_client


def close_supabase_client() -> None:
    global _supabase_client
    if _supabase_client is not None:
        _supabase_client = None


# ============================================================================
# PROFILE OPERATIONS
# ============================================================================

async def create_profile(user_id: str, email: str, full_name: str = None, avatar_url: str = None) -> dict:
    if not _use_supabase():
        return {"id": user_id, "email": email, "full_name": full_name, "avatar_url": avatar_url}
    client = get_supabase_client()
    response = client.table("profiles").insert({
        "id": user_id, "email": email, "full_name": full_name, "avatar_url": avatar_url
    }).execute()
    return response.data[0] if response.data else None


async def get_profile(user_id: str) -> dict:
    if not _use_supabase():
        conn = _get_auth_conn()
        try:
            row = conn.execute("SELECT user_id AS id, email, created_at, role FROM users WHERE user_id = ?", (user_id,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()
    client = get_supabase_client()
    response = client.table("profiles").select("*").eq("id", user_id).execute()
    return response.data[0] if response.data else None


async def update_profile(user_id: str, full_name: str = None, avatar_url: str = None) -> dict:
    if not _use_supabase():
        return await get_profile(user_id)
    client = get_supabase_client()
    update_data = {}
    if full_name is not None:
        update_data["full_name"] = full_name
    if avatar_url is not None:
        update_data["avatar_url"] = avatar_url
    if not update_data:
        return await get_profile(user_id)
    response = client.table("profiles").update(update_data).eq("id", user_id).execute()
    return response.data[0] if response.data else None


# ============================================================================
# CONVERSATION OPERATIONS (Local auth.db fallback + Supabase)
# ============================================================================

async def create_conversation(
    user_id: str,
    title: str = None,
    datasource_id: str = "default"
) -> dict:
    """Create a new persistent conversation."""
    if not _use_supabase():
        conv_id = str(uuid.uuid4())
        now = datetime.utcnow().isoformat()
        conn = _get_auth_conn()
        try:
            conn.execute(
                """
                INSERT INTO conversations (conversation_id, user_id, title, datasource_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (conv_id, user_id, title, datasource_id, now, now),
            )
            conn.commit()
            return {
                "id": conv_id,
                "user_id": user_id,
                "title": title,
                "datasource_id": datasource_id,
                "created_at": now,
                "updated_at": now,
            }
        finally:
            conn.close()

    client = get_supabase_client()
    response = client.table("conversations").insert({
        "user_id": user_id,
        "title": title,
        "datasource_id": datasource_id
    }).execute()
    return response.data[0] if response.data else None


async def get_conversation(conversation_id: str) -> Optional[dict]:
    """Get single conversation with all its turns."""
    if not _use_supabase():
        conn = _get_auth_conn()
        try:
            row = conn.execute(
                "SELECT conversation_id AS id, user_id, title, datasource_id, created_at, updated_at "
                "FROM conversations WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            if not row:
                return None
            conv = dict(row)
            turn_rows = conn.execute(
                "SELECT turn_id AS id, turn_number, user_prompt, sql_generated, charts, insight_summary, "
                "data_limitations, execution_time_ms, created_at "
                "FROM conversation_turns WHERE conversation_id = ? ORDER BY turn_number ASC",
                (conversation_id,),
            ).fetchall()
            turns = []
            for tr in turn_rows:
                td = dict(tr)
                if isinstance(td.get("charts"), str):
                    try:
                        td["charts"] = json.loads(td["charts"])
                    except Exception:
                        pass
                turns.append(td)
            conv["turns"] = turns
            return conv
        finally:
            conn.close()

    client = get_supabase_client()
    response = client.table("conversations").select(
        "*, conversation_turns(id, turn_number, user_prompt, sql_generated, charts, insight_summary, data_limitations, execution_time_ms, created_at)"
    ).eq("id", conversation_id).execute()
    if response.data:
        conversation = response.data[0]
        if "conversation_turns" in conversation:
            conversation["turns"] = conversation.pop("conversation_turns")
        return conversation
    return None


async def list_conversations(user_id: str, limit: int = 50, offset: int = 0) -> list:
    """List all conversations for a user (most recent first)."""
    if not _use_supabase():
        conn = _get_auth_conn()
        try:
            rows = conn.execute(
                """
                SELECT c.conversation_id AS id, c.title, c.datasource_id, c.created_at, c.updated_at,
                       COUNT(t.turn_id) AS turn_count
                FROM conversations c
                LEFT JOIN conversation_turns t ON c.conversation_id = t.conversation_id
                WHERE c.user_id = ?
                GROUP BY c.conversation_id
                ORDER BY c.updated_at DESC
                LIMIT ? OFFSET ?
                """,
                (user_id, limit, offset),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    client = get_supabase_client()
    response = client.table("conversations").select(
        "id, title, created_at, updated_at, conversation_turns(count)"
    ).eq("user_id", user_id).order("updated_at", desc=True).range(offset, offset + limit - 1).execute()

    conversations = response.data if response.data else []
    for conv in conversations:
        if "conversation_turns" in conv and conv["conversation_turns"]:
            conv["turn_count"] = len(conv["conversation_turns"])
        else:
            conv["turn_count"] = 0
        conv.pop("conversation_turns", None)
    return conversations


async def update_conversation_title(conversation_id: str, title: str) -> dict:
    if not _use_supabase():
        conn = _get_auth_conn()
        try:
            conn.execute(
                "UPDATE conversations SET title = ?, updated_at = ? WHERE conversation_id = ?",
                (title, datetime.utcnow().isoformat(), conversation_id),
            )
            conn.commit()
            return await get_conversation(conversation_id)
        finally:
            conn.close()
    client = get_supabase_client()
    response = client.table("conversations").update({"title": title}).eq("id", conversation_id).execute()
    return response.data[0] if response.data else None


async def delete_conversation(conversation_id: str) -> None:
    if not _use_supabase():
        conn = _get_auth_conn()
        try:
            conn.execute("DELETE FROM conversation_turns WHERE conversation_id = ?", (conversation_id,))
            conn.execute("DELETE FROM conversations WHERE conversation_id = ?", (conversation_id,))
            conn.commit()
            return
        finally:
            conn.close()
    client = get_supabase_client()
    client.table("conversations").delete().eq("id", conversation_id).execute()


async def add_conversation_turn(
    conversation_id: str,
    user_prompt: str,
    sql_generated: str = None,
    charts: dict = None,
    insight_summary: str = None,
    data_limitations: str = None,
    execution_time_ms: int = None
) -> dict:
    """Add a persistent turn to a conversation."""
    if not _use_supabase():
        now = datetime.utcnow().isoformat()
        conn = _get_auth_conn()
        try:
            row = conn.execute(
                "SELECT COALESCE(MAX(turn_number), 0) AS max_turn FROM conversation_turns WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            next_turn = int(row["max_turn"]) + 1 if row else 1
            charts_str = json.dumps(charts) if charts is not None else None
            cur = conn.execute(
                """
                INSERT INTO conversation_turns
                    (conversation_id, turn_number, user_prompt, sql_generated, charts, insight_summary, data_limitations, execution_time_ms, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (conversation_id, next_turn, user_prompt, sql_generated, charts_str, insight_summary, data_limitations, execution_time_ms, now),
            )
            conn.execute(
                "UPDATE conversations SET updated_at = ? WHERE conversation_id = ?",
                (now, conversation_id),
            )
            conn.commit()
            return {"id": cur.lastrowid, "conversation_id": conversation_id, "turn_number": next_turn, "created_at": now}
        finally:
            conn.close()

    client = get_supabase_client()
    turns_response = client.table("conversation_turns").select("turn_number").eq("conversation_id", conversation_id).order("turn_number", desc=True).limit(1).execute()
    next_turn_number = 1
    if turns_response.data:
        next_turn_number = turns_response.data[0]["turn_number"] + 1
    response = client.table("conversation_turns").insert({
        "conversation_id": conversation_id,
        "turn_number": next_turn_number,
        "user_prompt": user_prompt,
        "sql_generated": sql_generated,
        "charts": charts,
        "insight_summary": insight_summary,
        "data_limitations": data_limitations,
        "execution_time_ms": execution_time_ms
    }).execute()
    return response.data[0] if response.data else None
