"""
Schema introspection — reads SQLite PRAGMA or PostgreSQL information_schema and formats a compact
string for the query planner. Strictly restricted to approved analytics tables.
"""
import sqlite3
import json
import logging
from typing import Set, Optional
from app.database.connection import (
    get_file_connection,
    open_datasource_connection,
    get_postgres_connection,
)
from app.config import get_settings

logger = logging.getLogger(__name__)

# Strict allow-list for default analytics datasource
DEFAULT_ANALYTICS_TABLES: Set[str] = {"amazon_sales"}

# Explicit deny-list of sensitive system, identity, and application tables
DENIED_TABLES: Set[str] = {
    "users",
    "sessions",
    "analytics_sessions",
    "admin_audit_logs",
    "uploaded_datasources",
    "rate_limits",
    "conversations",
    "conversation_turns",
    "sqlite_sequence",
    "sqlite_stat1",
}


def _get_conn(datasource_id: str, user_id: Optional[str] = None) -> tuple:
    if datasource_id == "default":
        return get_file_connection(get_settings().db_path), True
    conn, should_close = open_datasource_connection(datasource_id, user_id=user_id)
    if conn is None:
        raise ValueError(f"Unknown datasource: {datasource_id}")
    return conn, should_close


def _get_postgres_compact_schema() -> str:
    """Introspect allowed PostgreSQL tables in public schema via information_schema."""
    conn = get_postgres_connection()
    try:
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute(
            """
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
            """
        )
        raw_tables = [r[0] for r in cur.fetchall()]
        tables = [
            t for t in raw_tables
            if t.lower() in DEFAULT_ANALYTICS_TABLES and t.lower() not in DENIED_TABLES
        ]
        if not tables:
            return "NO_AUTHORIZED_TABLES"

        parts = ["SQL_DIALECT: PostgreSQL"]
        for table in tables:
            cur.execute(
                """
                SELECT column_name, data_type
                FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = %s
                ORDER BY ordinal_position
                """,
                (table,),
            )
            cols = cur.fetchall()
            col_defs = ", ".join(f"{c[0]} {c[1]}" for c in cols)
            parts.append(f"TABLE {table}({col_defs})")

            cur.execute(f'SELECT COUNT(*) FROM "{table}"')
            total_rows = cur.fetchone()[0]
            parts.append(f"TOTAL ROWS: {total_rows}")

            col_stats = []
            for cname, ctype in cols:
                ctype_up = (ctype or "").upper()
                try:
                    if any(k in ctype_up for k in ("INT", "NUM", "DEC", "REAL", "DOUBLE", "FLOAT")):
                        cur.execute(f'SELECT MIN("{cname}"), MAX("{cname}") FROM "{table}"')
                        row = cur.fetchone()
                        col_stats.append(f"  {cname}: range [{row[0]}, {row[1]}]")
                    else:
                        cur.execute(f'SELECT COUNT(DISTINCT "{cname}") FROM "{table}"')
                        dc = cur.fetchone()[0]
                        if dc <= 12:
                            cur.execute(f'SELECT DISTINCT "{cname}" FROM "{table}" LIMIT 12')
                            vals = [r[0] for r in cur.fetchall()]
                            col_stats.append(f"  {cname}: {dc} distinct values = {vals}")
                        else:
                            col_stats.append(f"  {cname}: {dc} distinct values")
                except Exception:
                    pass
            if col_stats:
                parts.append("COLUMN STATS:\n" + "\n".join(col_stats))

            cur.execute(f'SELECT * FROM "{table}" LIMIT 2')
            colnames = [d[0] for d in cur.description]
            sample_rows = [dict(zip(colnames, r)) for r in cur.fetchall()]
            parts.append(f"SAMPLE ROWS:\n{json.dumps(sample_rows, indent=2, default=str)}")
        return "\n".join(parts)
    finally:
        conn.close()


def get_compact_schema(datasource_id: str = "default", user_id: Optional[str] = None) -> str:
    """
    Introspects only allow-listed analytics tables (PostgreSQL when USE_POSTGRES=true on default,
    otherwise SQLite). Enforces owner isolation when user_id is supplied.
    """
    settings = get_settings()
    if datasource_id == "default" and settings.use_postgres:
        return _get_postgres_compact_schema()

    conn, should_close = _get_conn(datasource_id, user_id=user_id)
    try:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
        raw_tables = [r["name"] for r in cur.fetchall()]

        # Filter strictly: allow-list for default, deny-list for all
        if datasource_id == "default":
            tables = [
                t for t in raw_tables
                if t.lower() in DEFAULT_ANALYTICS_TABLES
                and t.lower() not in DENIED_TABLES
                and not t.lower().startswith("sqlite_")
            ]
        else:
            tables = [
                t for t in raw_tables
                if t.lower() not in DENIED_TABLES
                and not t.lower().startswith("sqlite_")
            ]

        if not tables:
            logger.warning(f"No authorized analytics tables found for datasource: {datasource_id}")
            return "NO_AUTHORIZED_TABLES"

        parts = []
        for table in tables:
            cur.execute(f'PRAGMA table_info("{table}")')
            cols = cur.fetchall()
            col_defs = ", ".join(f"{c['name']} {c['type']}" for c in cols)
            parts.append(f"TABLE {table}({col_defs})")

            # Total row count
            cur.execute(f'SELECT COUNT(*) as n FROM "{table}"')
            total_rows = cur.fetchone()["n"]
            parts.append(f"TOTAL ROWS: {total_rows}")

            # Per-column statistics
            col_stats = []
            for c in cols:
                name, ctype = c["name"], (c["type"] or "").upper()
                try:
                    if any(t in ctype for t in ("INT", "REAL", "NUM", "FLOAT", "DOUBLE")):
                        cur.execute(f'SELECT MIN("{name}"), MAX("{name}") FROM "{table}"')
                        row = cur.fetchone()
                        col_stats.append(f'  {name}: range [{row[0]}, {row[1]}]')
                    else:
                        cur.execute(f'SELECT COUNT(DISTINCT "{name}") FROM "{table}"')
                        dc = cur.fetchone()[0]
                        if dc <= 12:
                            cur.execute(f'SELECT DISTINCT "{name}" FROM "{table}" LIMIT 12')
                            vals = [r[0] for r in cur.fetchall()]
                            col_stats.append(f'  {name}: {dc} distinct values = {vals}')
                        else:
                            col_stats.append(f'  {name}: {dc} distinct values')
                except Exception:
                    pass
            if col_stats:
                parts.append("COLUMN STATS:\n" + "\n".join(col_stats))

            # Sample rows for concrete context
            cur.execute(f'SELECT * FROM "{table}" LIMIT 2')
            rows = [dict(r) for r in cur.fetchall()]
            parts.append(f"SAMPLE ROWS:\n{json.dumps(rows, indent=2, default=str)}")

        return "\n".join(parts)
    finally:
        if should_close:
            conn.close()
