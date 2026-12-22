"""
Database initialization - Creates auth, sessions, uploaded_datasources, rate_limits,
and conversations tables in dedicated auth_db_path.
Ensures physical separation of credentials from analytics datasets.
"""
import sqlite3
import logging
import os
import uuid
import time
from datetime import datetime, timedelta, timezone
from typing import Optional
from app.config import get_settings

logger = logging.getLogger(__name__)


def connect_auth_db(auth_db_path: Optional[str] = None, row_factory: bool = False) -> sqlite3.Connection:
    """
    Open an auth.db SQLite connection configured with WAL mode and busy_timeout
    so concurrent requests and multi-worker instances avoid database lock errors.
    """
    target_path = auth_db_path or getattr(get_settings(), "auth_db_path", "./auth.db") or "./auth.db"
    conn = sqlite3.connect(target_path, timeout=10.0, check_same_thread=False)
    if row_factory:
        conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.OperationalError:
        pass
    return conn


def init_auth_tables():
    """
    Initialize users, sessions, analytics_sessions, uploaded_datasources, rate_limits,
    conversations, and conversation_turns tables in auth_db_path.
    Purges any legacy auth tables from sample.db to enforce physical isolation.
    """
    settings = get_settings()
    auth_db_path = settings.auth_db_path or "./auth.db"
    os.makedirs(getattr(settings, "uploads_dir", "./uploads") or "./uploads", exist_ok=True)

    conn = connect_auth_db(auth_db_path)
    cursor = conn.cursor()

    try:
        # Users Table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id TEXT PRIMARY KEY,
                email TEXT UNIQUE NOT NULL,
                hashed_password TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_login TIMESTAMP,
                is_active BOOLEAN DEFAULT TRUE,
                role TEXT DEFAULT 'user'
            )
        """)
        try:
            cursor.execute("ALTER TABLE users ADD COLUMN role TEXT DEFAULT 'user'")
        except sqlite3.OperationalError:
            pass
        logger.info(f"✓ users table ready in {auth_db_path}")

        # Sessions Table (stores SHA-256 hashes of access & refresh tokens)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                access_token_hash TEXT UNIQUE NOT NULL,
                refresh_token_hash TEXT UNIQUE NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expires_at TIMESTAMP NOT NULL,
                revoked_at TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            )
        """)
        logger.info(f"✓ sessions table ready in {auth_db_path}")

        # Conversations Table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS conversations (
                conversation_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                title TEXT,
                datasource_id TEXT DEFAULT 'default',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            )
        """)
        logger.info(f"✓ conversations table ready in {auth_db_path}")

        # Conversation Turns Table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS conversation_turns (
                turn_id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id TEXT NOT NULL,
                turn_number INTEGER,
                user_prompt TEXT NOT NULL,
                sql_generated TEXT,
                charts TEXT,
                insight_summary TEXT,
                data_limitations TEXT,
                execution_time_ms INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (conversation_id) REFERENCES conversations(conversation_id)
            )
        """)
        logger.info(f"✓ conversation_turns table ready in {auth_db_path}")

        # Analytics Sessions Table (persists chat sessions, turns, and structured filter state across workers/restarts)
        cursor.execute("""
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
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_analytics_sessions_expires ON analytics_sessions(expires_at)")

        # Uploaded Datasources Table (shared across workers & restarts with owner binding)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS uploaded_datasources (
                datasource_id TEXT PRIMARY KEY,
                owner_user_id TEXT,
                db_file_path TEXT NOT NULL,
                table_name TEXT NOT NULL DEFAULT 'uploaded_data',
                original_filename TEXT,
                file_size INTEGER DEFAULT 0,
                row_count INTEGER DEFAULT 0,
                schema_json TEXT NOT NULL DEFAULT '{}',
                warnings_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_uploaded_ds_owner ON uploaded_datasources(owner_user_id)")

        # Shared Rate Limits Table (multi-worker sliding window)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS rate_limits (
                client_key TEXT NOT NULL,
                route_key TEXT NOT NULL,
                timestamp REAL NOT NULL
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_rate_limits_lookup ON rate_limits(client_key, route_key, timestamp)")

        # Admin Role-Change & Bootstrap Audit Trail
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS admin_audit_logs (
                audit_id TEXT PRIMARY KEY,
                actor_user_id TEXT,
                actor_email TEXT NOT NULL,
                action TEXT NOT NULL,
                target_user_id TEXT,
                target_email TEXT,
                old_value TEXT,
                new_value TEXT,
                details TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_admin_audit_created ON admin_audit_logs(created_at DESC)")

        # Performance Indexes
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_users_email ON users(email)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_sessions_access_hash ON sessions(access_token_hash)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_sessions_refresh_hash ON sessions(refresh_token_hash)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_conversations_user ON conversations(user_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_turns_conversation ON conversation_turns(conversation_id)")
        conn.commit()
        logger.info("✓ Authentication, session, datasource, and rate-limit tables initialized in auth.db")

    finally:
        conn.close()

    # Physical Isolation: Migrate and Purge Legacy Auth Tables from Analytics DB
    analytics_db = settings.db_path
    if os.path.exists(analytics_db):
        try:
            a_conn = sqlite3.connect(analytics_db)
            a_cur = a_conn.cursor()
            a_cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='users'")
            if a_cur.fetchone():
                logger.info("Migrating existing accounts from analytics db to auth db...")
                a_conn.row_factory = sqlite3.Row
                cur2 = a_conn.cursor()
                cur2.execute("SELECT user_id, email, hashed_password, created_at, last_login, is_active, role FROM users")
                old_users = cur2.fetchall()

                auth_conn = connect_auth_db(auth_db_path)
                auth_cur = auth_conn.cursor()
                for u in old_users:
                    try:
                        auth_cur.execute("""
                            INSERT OR IGNORE INTO users (user_id, email, hashed_password, created_at, last_login, is_active, role)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                        """, (u["user_id"], u["email"], u["hashed_password"], u["created_at"], u["last_login"], u["is_active"], u["role"]))
                    except Exception:
                        pass
                auth_conn.commit()
                auth_conn.close()

                a_cur.execute("DROP TABLE IF EXISTS sessions")
                a_cur.execute("DROP TABLE IF EXISTS users")
                a_cur.execute("DROP TABLE IF EXISTS conversation_turns")
                a_cur.execute("DROP TABLE IF EXISTS conversations")
                a_conn.commit()
                logger.info("✓ Purged auth and identity tables from analytics sample.db")

            a_conn.close()
        except Exception as e:
            logger.warning(f"Note during legacy purge: {e}")


def bootstrap_initial_admin(
    email: Optional[str] = None,
    password: Optional[str] = None,
    only_if_no_admin: bool = True,
) -> Optional[dict]:
    """
    Create or promote an initial administrator account when configured via environment variables
    or invoked explicitly via CLI. Records the action in admin_audit_logs.
    """
    settings = get_settings()
    target_email = (email if email is not None else getattr(settings, "admin_bootstrap_email", "") or "").strip().lower()
    target_password = password if password is not None else getattr(settings, "admin_bootstrap_password", "") or ""

    if not target_email:
        return None

    from app.services.auth_service import AuthService

    conn = connect_auth_db(row_factory=True)
    try:
        if only_if_no_admin:
            existing_admin = conn.execute("SELECT user_id FROM users WHERE role = 'admin' LIMIT 1").fetchone()
            if existing_admin:
                return None

        existing_user = conn.execute(
            "SELECT user_id, email, role FROM users WHERE LOWER(email) = ?",
            (target_email,),
        ).fetchone()

        audit_id = str(uuid.uuid4())
        if existing_user:
            old_role = existing_user["role"] or "user"
            conn.execute("UPDATE users SET role = 'admin', is_active = TRUE WHERE user_id = ?", (existing_user["user_id"],))
            conn.execute(
                """
                INSERT INTO admin_audit_logs (audit_id, actor_user_id, actor_email, action, target_user_id, target_email, old_value, new_value, details)
                VALUES (?, NULL, 'system', 'ADMIN_BOOTSTRAP', ?, ?, ?, 'admin', 'Promoted existing account to initial admin')
                """,
                (audit_id, existing_user["user_id"], existing_user["email"], old_role),
            )
            conn.commit()
            logger.info(f"✓ Bootstrapped admin role for existing user {existing_user['email']}")
            return {"user_id": existing_user["user_id"], "email": existing_user["email"], "role": "admin", "promoted": True}

        if not target_password:
            logger.warning("ADMIN_BOOTSTRAP_EMAIL provided without ADMIN_BOOTSTRAP_PASSWORD; skipping new admin creation.")
            return None

        is_valid, err_msg = AuthService.validate_password_strength(target_password)
        if not is_valid:
            raise ValueError(f"Admin bootstrap password policy failed: {err_msg}")

        user_id = str(uuid.uuid4())
        hashed_pw = AuthService.hash_password(target_password)
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """
            INSERT INTO users (user_id, email, hashed_password, created_at, is_active, role)
            VALUES (?, ?, ?, ?, TRUE, 'admin')
            """,
            (user_id, target_email, hashed_pw, now),
        )
        conn.execute(
            """
            INSERT INTO admin_audit_logs (audit_id, actor_user_id, actor_email, action, target_user_id, target_email, old_value, new_value, details)
            VALUES (?, NULL, 'system', 'ADMIN_BOOTSTRAP', ?, ?, 'none', 'admin', 'Created initial administrator account')
            """,
            (audit_id, user_id, target_email),
        )
        conn.commit()
        logger.info(f"✓ Created initial admin user {target_email}")
        return {"user_id": user_id, "email": target_email, "role": "admin", "created": True}
    finally:
        conn.close()


def purge_expired_data(
    retention_days: Optional[int] = None,
    uploads_hours: Optional[int] = None,
) -> dict:
    """
    Enforce the documented data retention lifecycle:
      - Uploaded datasets & SQLite files older than uploads_retention_hours (default 24h)
      - Expired analytics sessions (1h TTL)
      - Expired/revoked auth sessions & old rate limit timestamps
      - Saved conversations & turns older than data_retention_days (default 30d)
    """
    settings = get_settings()
    days = int(retention_days if retention_days is not None else getattr(settings, "data_retention_days", 30))
    hours = int(uploads_hours if uploads_hours is not None else getattr(settings, "uploads_retention_hours", 24))

    now_ts = time.time()
    now_utc = datetime.now(timezone.utc)
    conv_cutoff = (now_utc - timedelta(days=days)).isoformat()
    upload_cutoff = (now_utc - timedelta(hours=hours)).isoformat()

    stats = {
        "analytics_sessions_purged": 0,
        "auth_sessions_purged": 0,
        "rate_limits_purged": 0,
        "conversations_purged": 0,
        "uploads_purged": 0,
    }

    auth_db_path = settings.auth_db_path or "./auth.db"
    if not os.path.exists(auth_db_path):
        return stats

    conn = connect_auth_db(auth_db_path, row_factory=True)
    try:
        cur = conn.execute("DELETE FROM analytics_sessions WHERE expires_at < ?", (now_ts,))
        stats["analytics_sessions_purged"] = cur.rowcount

        cur = conn.execute(
            "DELETE FROM sessions WHERE revoked_at IS NOT NULL OR expires_at < ?",
            (now_utc.isoformat(),),
        )
        stats["auth_sessions_purged"] = cur.rowcount

        cur = conn.execute("DELETE FROM rate_limits WHERE timestamp < ?", (now_ts - 3600,))
        stats["rate_limits_purged"] = cur.rowcount

        old_convs = conn.execute(
            "SELECT conversation_id FROM conversations WHERE updated_at < ?",
            (conv_cutoff,),
        ).fetchall()
        if old_convs:
            ids = [r["conversation_id"] for r in old_convs]
            placeholders = ",".join("?" for _ in ids)
            conn.execute(f"DELETE FROM conversation_turns WHERE conversation_id IN ({placeholders})", ids)
            cur = conn.execute(f"DELETE FROM conversations WHERE conversation_id IN ({placeholders})", ids)
            stats["conversations_purged"] = cur.rowcount

        old_uploads = conn.execute(
            "SELECT datasource_id, db_file_path FROM uploaded_datasources WHERE created_at < ?",
            (upload_cutoff,),
        ).fetchall()
        for row in old_uploads:
            db_path = row["db_file_path"]
            if db_path and os.path.exists(db_path):
                try:
                    os.remove(db_path)
                except OSError:
                    pass
            conn.execute("DELETE FROM uploaded_datasources WHERE datasource_id = ?", (row["datasource_id"],))
            stats["uploads_purged"] += 1

        conn.commit()
    finally:
        conn.close()
    return stats


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Initialize Asklytics auth database & optionally bootstrap an admin user.")
    parser.add_argument("--create-admin", action="store_true", help="Create or promote an admin account")
    parser.add_argument("--email", type=str, default=None, help="Admin email (defaults to ADMIN_BOOTSTRAP_EMAIL)")
    parser.add_argument("--password", type=str, default=None, help="Admin password (defaults to ADMIN_BOOTSTRAP_PASSWORD)")
    args = parser.parse_args()

    init_auth_tables()
    if args.create_admin:
        res = bootstrap_initial_admin(email=args.email, password=args.password, only_if_no_admin=False)
        print(res or "No admin created (missing email/password)")
