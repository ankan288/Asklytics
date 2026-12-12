import sqlite3
import os
from typing import Optional, Union, Any
from contextlib import contextmanager

# For PostgreSQL support in production
try:
    import psycopg2
    import psycopg2.extras
    from psycopg2.pool import SimpleConnectionPool
    POSTGRES_AVAILABLE = True
except ImportError:
    POSTGRES_AVAILABLE = False

from app.config import get_settings

# Registry for in-memory connections (uploaded CSVs) and their owning user_ids
_inmemory: dict[str, sqlite3.Connection] = {}
_inmemory_owners: dict[str, Optional[str]] = {}

# PostgreSQL connection pool for production
_postgres_pool: Optional[SimpleConnectionPool] = None


def init_postgres_pool():
    """Initialize PostgreSQL connection pool for production"""
    global _postgres_pool
    settings = get_settings()

    if not settings.postgres_url or not POSTGRES_AVAILABLE:
        return

    try:
        _postgres_pool = SimpleConnectionPool(
            1, 10,  # min=1, max=10 connections
            settings.postgres_url
        )
        print("✅ PostgreSQL connection pool initialized")
    except Exception as e:
        print(f"❌ Failed to initialize PostgreSQL pool: {e}")
        _postgres_pool = None


@contextmanager
def get_database_connection():
    """
    Get appropriate database connection based on environment
    - Production: PostgreSQL (Supabase)
    - Development: SQLite (local file)
    """
    settings = get_settings()

    if settings.use_postgres and _postgres_pool:
        # Production PostgreSQL connection
        conn = _postgres_pool.getconn()
        try:
            yield conn
        finally:
            _postgres_pool.putconn(conn)
    else:
        # Development SQLite connection
        conn = sqlite3.connect(settings.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()


def get_file_connection(db_path: str) -> sqlite3.Connection:
    """Legacy SQLite connection for local development"""
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def get_postgres_connection():
    """Get PostgreSQL connection for production queries"""
    settings = get_settings()
    if not settings.postgres_url or not POSTGRES_AVAILABLE:
        raise Exception("PostgreSQL not configured or psycopg2 not installed")

    conn = psycopg2.connect(settings.postgres_url)
    conn.autocommit = True
    return conn


def register_inmemory(
    datasource_id: str,
    conn: sqlite3.Connection,
    owner_id: Optional[str] = None,
) -> None:
    """Register in-memory SQLite connection bound to its uploading owner_id."""
    _inmemory[datasource_id] = conn
    _inmemory_owners[datasource_id] = owner_id


def get_datasource_owner(datasource_id: str) -> Optional[str]:
    """Return owner user_id for a registered in-memory datasource."""
    return _inmemory_owners.get(datasource_id)


def assert_datasource_access(datasource_id: str, user_id: Optional[str]) -> None:
    """
    Enforce strict tenant/owner isolation on uploaded datasources.
    The 'default' demo datasource is accessible to any authenticated user.
    Custom uploaded datasources can ONLY be accessed by their owner.
    """
    if datasource_id == "default":
        return
    if datasource_id not in _inmemory:
        return  # Unknown datasource handled downstream as ValueError/404
    owner_id = _inmemory_owners.get(datasource_id)
    if owner_id is not None and owner_id != user_id:
        raise PermissionError(
            "Forbidden: You do not have permission to access another account's uploaded dataset."
        )


def get_inmemory(datasource_id: str, user_id: Optional[str] = None) -> Optional[sqlite3.Connection]:
    """Get in-memory SQLite connection, checking owner isolation when user_id is supplied."""
    if user_id is not None:
        assert_datasource_access(datasource_id, user_id)
    return _inmemory.get(datasource_id)


def remove_inmemory(datasource_id: str) -> None:
    """Remove an in-memory datasource and its owner binding."""
    conn = _inmemory.pop(datasource_id, None)
    _inmemory_owners.pop(datasource_id, None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def list_datasources(user_id: Optional[str] = None) -> list[str]:
    """List datasources accessible to the given user_id."""
    if user_id is None:
        return ["default"] + list(_inmemory.keys())
    owned = [ds_id for ds_id in _inmemory if _inmemory_owners.get(ds_id) in (None, user_id)]
    return ["default"] + owned


def execute_query(query: str, datasource_id: str = "default", user_id: Optional[str] = None) -> list[dict]:
    """
    Execute SQL query against appropriate database
    - default: Main database (SQLite dev / PostgreSQL prod)
    - other: In-memory CSV uploads (owner-checked)
    """
    if datasource_id == "default":
        with get_database_connection() as conn:
            settings = get_settings()

            if settings.use_postgres:
                cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
                cursor.execute(query)
                results = cursor.fetchall()
                return [dict(row) for row in results]
            else:
                cursor = conn.execute(query)
                columns = [description[0] for description in cursor.description]
                return [dict(zip(columns, row)) for row in cursor.fetchall()]
    else:
        conn = get_inmemory(datasource_id, user_id=user_id)
        if not conn:
            raise Exception(f"Datasource {datasource_id} not found")

        cursor = conn.execute(query)
        columns = [description[0] for description in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]
