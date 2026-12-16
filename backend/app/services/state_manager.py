"""Structured Conversation State Manager (Upgrade #5).
Persists analytical context (active metric, dimensions, filters, cleared filters) in auth.db
so multi-turn follow-up context survives server restarts and multi-worker deployments."""

import re
import json
import time
import sqlite3
import logging
from typing import Dict, List, Optional
from pydantic import BaseModel
import sqlglot
from sqlglot import exp
from app.config import get_settings

logger = logging.getLogger(__name__)
SESSION_TTL = 3600


class ConversationState(BaseModel):
    session_id: str
    active_metric: Optional[str] = None
    active_dimensions: List[str] = []
    active_filters: Dict[str, str] = {}
    cleared_filters_last_turn: List[str] = []
    last_sql: Optional[str] = None
    turn_count: int = 0


def _get_conn() -> sqlite3.Connection:
    auth_db = getattr(get_settings(), "auth_db_path", "./auth.db") or "./auth.db"
    conn = sqlite3.connect(auth_db, check_same_thread=False)
    conn.row_factory = sqlite3.Row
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


def _save_state(state: ConversationState) -> None:
    now = time.time()
    conn = _get_conn()
    try:
        row = conn.execute(
            "SELECT session_id FROM analytics_sessions WHERE session_id = ?",
            (state.session_id,),
        ).fetchone()
        payload = state.model_dump_json()
        if row:
            conn.execute(
                "UPDATE analytics_sessions SET state_json = ?, last_used = ? WHERE session_id = ?",
                (payload, now, state.session_id),
            )
        else:
            conn.execute(
                """
                INSERT INTO analytics_sessions
                    (session_id, user_id, datasource_id, history_json, state_json, created_at, last_used, expires_at)
                VALUES (?, NULL, 'default', '[]', ?, ?, ?, ?)
                """,
                (state.session_id, payload, now, now, now + SESSION_TTL),
            )
        conn.commit()
    finally:
        conn.close()


def get_conversation_state(session_id: str) -> ConversationState:
    """Retrieves or initializes persistent structured analytical state for a session."""
    conn = _get_conn()
    try:
        row = conn.execute(
            "SELECT state_json FROM analytics_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row and row["state_json"] and row["state_json"] != "{}":
            try:
                data = json.loads(row["state_json"])
                if data.get("session_id"):
                    return ConversationState(**data)
            except Exception as e:
                logger.warning(f"Failed to load persisted state for {session_id}: {e}")
    finally:
        conn.close()

    return ConversationState(session_id=session_id)


def _canonical_filter_key(col_name: str) -> str:
    c = col_name.lower()
    if "region" in c:
        return "region"
    if "category" in c:
        return "category"
    if "payment" in c:
        return "payment_method"
    if "date" in c or "month" in c:
        return "month"
    return c


def apply_prompt_filter_intents(
    session_id: str,
    prompt: str,
    explicit_clear_filters: Optional[List[str]] = None,
) -> ConversationState:
    """
    Detect explicit user requests to broaden scope or clear specific filters
    BEFORE generating the next SQL query (e.g., 'all regions', 'clear filters').
    """
    state = get_conversation_state(session_id)
    cleared: List[str] = []
    p_lower = prompt.lower()

    # 1. Explicit UI filter clear requests
    if explicit_clear_filters:
        if "*" in explicit_clear_filters or "all" in explicit_clear_filters:
            cleared.extend(list(state.active_filters.keys()))
            state.active_filters.clear()
        else:
            for key in explicit_clear_filters:
                if key in state.active_filters:
                    state.active_filters.pop(key, None)
                    cleared.append(key)

    # 2. Natural-language scope-broadening intents
    if re.search(r"\b(?:clear|remove|reset|drop)\s+(?:all\s+)?filters?\b|\bwithout\s+filters?\b|\bno\s+filters?\b", p_lower):
        cleared.extend(list(state.active_filters.keys()))
        state.active_filters.clear()

    if re.search(r"\b(?:all|every|across(?:\s+all)?)\s+(?:customer\s+)?regions?\b|\bglobally\b", p_lower):
        if "region" in state.active_filters:
            state.active_filters.pop("region", None)
            cleared.append("region")

    if re.search(r"\b(?:all|every|across(?:\s+all)?)\s+(?:product\s+)?categor(?:y|ies)\b", p_lower):
        if "category" in state.active_filters:
            state.active_filters.pop("category", None)
            cleared.append("category")

    if re.search(r"\b(?:all|every|across(?:\s+all)?)\s+payment\s+methods?\b", p_lower):
        if "payment_method" in state.active_filters:
            state.active_filters.pop("payment_method", None)
            cleared.append("payment_method")

    if re.search(r"\b(?:all|every|entire)\s+(?:months?|years?|dates?|time|period)\b", p_lower):
        for tk in ("month", "year"):
            if tk in state.active_filters:
                state.active_filters.pop(tk, None)
                cleared.append(tk)

    state.cleared_filters_last_turn = sorted(set(cleared))
    _save_state(state)
    return state


def _extract_where_filters_ast(sql: str) -> Dict[str, str]:
    """Extract equality/date filter predicates from SQL WHERE clause via sqlglot AST."""
    extracted: Dict[str, str] = {}
    try:
        parsed = sqlglot.parse_one(sql, read="sqlite")
        where_node = parsed.args.get("where")
        if not where_node:
            return extracted

        for eq in where_node.find_all(exp.EQ):
            left, right = eq.this, eq.expression
            if not isinstance(right, (exp.Literal, exp.Neg)):
                continue
            val_str = right.name if hasattr(right, "name") else str(right.this)
            val_str = val_str.strip("'\"")

            # Check strftime('%Y-%m', col) = '2023-05' or strftime('%Y', col) = '2023'
            if isinstance(left, (exp.Anonymous, exp.Func, exp.TimeToStr)):
                func_sql = left.sql(dialect="sqlite").lower()
                if "strftime" in func_sql:
                    if "%y-%m" in func_sql or re.match(r"^\d{4}-\d{2}$", val_str):
                        extracted["month"] = val_str
                    elif "%y" in func_sql or re.match(r"^\d{4}$", val_str):
                        extracted["year"] = val_str
                    continue

            col_nodes = list(left.find_all(exp.Column))
            col_name = left.name if isinstance(left, exp.Column) else (col_nodes[0].name if col_nodes else "")
            if col_name:
                key = _canonical_filter_key(col_name)
                if key == "month" and re.match(r"^\d{4}$", val_str):
                    extracted["year"] = val_str
                else:
                    extracted[key] = val_str

        # Fallback regex for LIKE / >= date range filters (e.g. order_date >= '2023-01-01' or LIKE '2023-05%')
        where_sql = where_node.sql(dialect="sqlite")
        ym_like = re.search(r"(\d{4}-\d{2})%", where_sql)
        if ym_like and "month" not in extracted:
            extracted["month"] = ym_like.group(1)
        y_range = re.search(r"['\"](\d{4})-01-01['\"]", where_sql)
        if y_range and "year" not in extracted and "month" not in extracted:
            extracted["year"] = y_range.group(1)

    except Exception as e:
        logger.debug(f"AST filter extraction fallback: {e}")
    return extracted


def update_state_from_turn(
    session_id: str,
    prompt: str,
    sql: str,
    columns: Optional[List[str]] = None,
) -> ConversationState:
    """
    Introspects executed SQL and user prompt to update persistent analytical state in auth.db.
    """
    state = get_conversation_state(session_id)
    state.turn_count += 1
    state.last_sql = sql

    sql_upper = sql.upper()

    # 1. Infer active metric
    metric_candidates = [
        ("TOTAL_REVENUE", "total_revenue"),
        ("REVENUE", "total_revenue"),
        ("QUANTITY_SOLD", "quantity_sold"),
        ("QUANTITY", "quantity_sold"),
        ("RATING", "rating"),
        ("PRICE", "unit_price"),
    ]
    for pattern, metric in metric_candidates:
        if pattern in sql_upper:
            state.active_metric = metric
            break

    # 2. Infer active dimensions from GROUP BY
    dim_candidates = ["category", "region", "payment_method", "order_date"]
    new_dims = []
    if "GROUP BY" in sql_upper:
        group_part = sql_upper.split("GROUP BY")[1].split("ORDER BY")[0].split("LIMIT")[0]
        for dim in dim_candidates:
            if dim.upper() in group_part:
                new_dims.append(dim)
    if new_dims:
        state.active_dimensions = new_dims

    # 3. Extract active filters via AST; respect any filters cleared this turn
    sql_filters = _extract_where_filters_ast(sql)
    for k, v in sql_filters.items():
        if k in state.cleared_filters_last_turn:
            continue
        state.active_filters[k] = v
        if k == "month" and "year" in state.active_filters:
            state.active_filters.pop("year", None)

    state.cleared_filters_last_turn = []
    _save_state(state)
    return state


def clear_session_filters(session_id: str, filter_keys: Optional[List[str]] = None) -> ConversationState:
    """Explicitly clear one or all active filters for a session."""
    state = get_conversation_state(session_id)
    if not filter_keys or "*" in filter_keys:
        state.active_filters.clear()
    else:
        for k in filter_keys:
            state.active_filters.pop(k, None)
    _save_state(state)
    return state


def build_state_prompt_context(session_id: str) -> str:
    """Formats active and explicitly cleared state for injection into the LLM planning prompt."""
    state = get_conversation_state(session_id)
    if state.turn_count == 0 and not state.active_filters and not state.cleared_filters_last_turn:
        return ""

    parts = [
        "\n--- Structured Analytical State (Multi-Turn Context) ---",
        f"Active Metric: {state.active_metric or 'None specified'}",
        f"Active Dimensions: {', '.join(state.active_dimensions) if state.active_dimensions else 'None specified'}",
    ]
    if state.active_filters:
        filters_str = ", ".join(f"{k}={v}" for k, v in state.active_filters.items())
        parts.append(f"Active Filters (PRESERVE in WHERE unless user overrides): {filters_str}")
    if state.cleared_filters_last_turn:
        parts.append(
            f"Explicitly Cleared Filters (DO NOT apply these in WHERE): {', '.join(state.cleared_filters_last_turn)}"
        )
    if state.last_sql:
        parts.append(f"Previous SQL: {state.last_sql}")
    parts.append(
        "Note: Keep active filters across follow-ups (e.g. changing only month keeps region), "
        "but omit any filter listed under Explicitly Cleared Filters.\n"
    )

    return "\n".join(parts)


def reset_conversation_state(session_id: str) -> None:
    """Resets persistent state for a cleared session."""
    fresh = ConversationState(session_id=session_id)
    _save_state(fresh)
