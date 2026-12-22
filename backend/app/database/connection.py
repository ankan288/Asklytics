import sqlite3
import os
import logging
from typing import Optional
from contextlib import contextmanager

try:
    import psycopg2
    import psycopg2.extras
    from psycopg2.pool import SimpleConnectionPool
    POSTGRES_AVAILABLE = True
except ImportError:
    POSTGRES_AVAILABLE = False

from app.config import get_settings
from app.database.init_auth_tables import connect_auth_db

logger = logging.getLogger(__name__)

# Process-local cache of connections; authoritative metadata lives in auth.db uploaded_datasources
_inmemory: dict[str, sqlite3.Connection] = {}
_inmemory_owners: dict[str, Optional[str]] = {}

_postgres_pool: Optional["SimpleConnectionPool"] = None


def init_postgres_pool():
    """Initialize PostgreSQL connection pool when USE_POSTGRES=true."""
    global _postgres_pool
    settings = get_settings()

    if not settings.use_postgres:
        return
    if not settings.postgres_url:
        raise RuntimeError("POSTGRES_URL must be configured when USE_POSTGRES=true.")
    if not POSTGRES_AVAILABLE:
        raise RuntimeError("psycopg2 is required when USE_POSTGRES=true.")

    _postgres_pool = SimpleConnectionPool(1, 10, settings.postgres_url)
    logger.info("✅ PostgreSQL connection pool initialized")


@contextmanager
def get_database_connection():
    """Get appropriate analytics database connection based on environment."""
    settings = get_settings()

    if settings.use_postgres and _postgres_pool:
        conn = _postgres_pool.getconn()
        try:
            yield conn
        finally:
            _postgres_pool.putconn(conn)
    else:
        conn = sqlite3.connect(settings.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()


def get_file_connection(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def get_postgres_connection():
    settings = get_settings()
    if not settings.postgres_url or not POSTGRES_AVAILABLE:
        raise Exception("PostgreSQL not configured or psycopg2 not installed")
    conn = psycopg2.connect(settings.postgres_url)
    conn.autocommit = True
    return conn


def _lookup_persisted_datasource(datasource_id: str) -> Optional[dict]:
    """Look up persisted uploaded datasource metadata from shared auth.db."""
    auth_db = getattr(get_settings(), "auth_db_path", "./auth.db") or "./auth.db"
    if not os.path.exists(auth_db):
        return None
    conn = connect_auth_db(auth_db, row_factory=True)
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='uploaded_datasources'"
        )
        if not cur.fetchone():
            return None
        row = cur.execute(
            "SELECT * FROM uploaded_datasources WHERE datasource_id = ?",
            (datasource_id,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def register_inmemory(
    datasource_id: str,
    conn: sqlite3.Connection,
    owner_id: Optional[str] = None,
) -> None:
    """Register connection in local cache bound to owner_id."""
    _inmemory[datasource_id] = conn
    _inmemory_owners[datasource_id] = owner_id


def get_datasource_owner(datasource_id: str) -> Optional[str]:
    if datasource_id in _inmemory_owners:
        return _inmemory_owners.get(datasource_id)
    meta = _lookup_persisted_datasource(datasource_id)
    return meta.get("owner_user_id") if meta else None


def assert_datasource_access(datasource_id: str, user_id: Optional[str]) -> None:
    """
    Enforce strict tenant/owner isolation on uploaded datasources across all workers & restarts.
    """
    if datasource_id == "default":
        return

    meta = _lookup_persisted_datasource(datasource_id)
    if datasource_id not in _inmemory and meta is None:
        return  # Unknown datasource handled downstream as 404/ValueError

    owner_id = meta.get("owner_user_id") if meta is not None else _inmemory_owners.get(datasource_id)
    if owner_id is not None and owner_id != user_id:
        raise PermissionError(
            "Forbidden: You do not have permission to access another account's uploaded dataset."
        )


def open_datasource_connection(
    datasource_id: str,
    user_id: Optional[str] = None,
) -> tuple[Optional[sqlite3.Connection], bool]:
    """
    Open a read-only SQLite connection to an uploaded datasource.
    Supports both process-local connections and shared persisted SQLite dataset files across workers/restarts.
    Returns (conn, should_close).
    """
    if user_id is not None:
        assert_datasource_access(datasource_id, user_id)

    # 1. Prefer persisted SQLite dataset file so reads are consistent across workers & restarts
    meta = _lookup_persisted_datasource(datasource_id)
    if meta and meta.get("db_file_path") and os.path.exists(meta["db_file_path"]):
        db_file = os.path.abspath(meta["db_file_path"])
        try:
            conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True, check_same_thread=False)
        except Exception:
            conn = sqlite3.connect(db_file, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn, True

    # 2. Fallback to process-local in-memory connection (unit tests)
    conn = _inmemory.get(datasource_id)
    return conn, False


def get_inmemory(datasource_id: str, user_id: Optional[str] = None) -> Optional[sqlite3.Connection]:
    """Get SQLite connection for datasource, enforcing owner isolation across workers & restarts."""
    if user_id is not None:
        assert_datasource_access(datasource_id, user_id)
    if datasource_id in _inmemory:
        return _inmemory[datasource_id]
    conn, _should_close = open_datasource_connection(datasource_id, user_id=user_id)
    return conn


def remove_inmemory(datasource_id: str) -> None:
    """Remove an uploaded datasource from local cache and persistent registry/disk."""
    conn = _inmemory.pop(datasource_id, None)
    _inmemory_owners.pop(datasource_id, None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass

    meta = _lookup_persisted_datasource(datasource_id)
    if meta and meta.get("db_file_path") and os.path.exists(meta["db_file_path"]):
        try:
            os.remove(meta["db_file_path"])
        except Exception:
            pass

    auth_db = getattr(get_settings(), "auth_db_path", "./auth.db") or "./auth.db"
    if os.path.exists(auth_db):
        try:
            aconn = connect_auth_db(auth_db)
            aconn.execute("DELETE FROM uploaded_datasources WHERE datasource_id = ?", (datasource_id,))
            aconn.commit()
            aconn.close()
        except Exception:
            pass


def list_datasources(user_id: Optional[str] = None) -> list[str]:
    """List datasources accessible to the given user_id across persisted & in-memory stores."""
    found = set()
    auth_db = getattr(get_settings(), "auth_db_path", "./auth.db") or "./auth.db"
    if os.path.exists(auth_db):
        try:
            aconn = connect_auth_db(auth_db, row_factory=True)
            if user_id is None:
                rows = aconn.execute("SELECT datasource_id FROM uploaded_datasources").fetchall()
            else:
                rows = aconn.execute(
                    "SELECT datasource_id FROM uploaded_datasources WHERE owner_user_id IS NULL OR owner_user_id = ?",
                    (user_id,),
                ).fetchall()
            for r in rows:
                found.add(r["datasource_id"])
            aconn.close()
        except Exception:
            pass

    for ds_id in _inmemory:
        if user_id is None or _inmemory_owners.get(ds_id) in (None, user_id):
            found.add(ds_id)

    return ["default"] + sorted(found)


def execute_query(query: str, datasource_id: str = "default", user_id: Optional[str] = None) -> list[dict]:
    if datasource_id == "default":
        with get_database_connection() as conn:
            settings = get_settings()
            if settings.use_postgres:
                cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
                cursor.execute(query)
                return [dict(row) for row in cursor.fetchall()]
            cursor = conn.execute(query)
            columns = [d[0] for d in cursor.description]
            return [dict(zip(columns, row)) for row in cursor.fetchall()]
    else:
        conn, should_close = open_datasource_connection(datasource_id, user_id=user_id)
        if not conn:
            raise Exception(f"Datasource {datasource_id} not found")
        try:
            cursor = conn.execute(query)
            columns = [d[0] for d in cursor.description]
            return [dict(zip(columns, row)) for row in cursor.fetchall()]
        finally:
            if should_close:
                conn.close()
