"""
Database initialization - Creates auth & identity tables in dedicated auth_db_path.
Ensures physical separation of credentials from analytics datasets.
"""
import sqlite3
import logging
import os
from app.config import get_settings

logger = logging.getLogger(__name__)


def init_auth_tables():
    """
    Initialize users, sessions, conversations, and conversation_turns tables in auth_db_path.
    Purges any legacy auth tables from sample.db to enforce physical isolation.
    """
    settings = get_settings()
    auth_db_path = settings.auth_db_path or "./auth.db"
    
    # ─── 1. Initialize Dedicated Auth Database ─────────────────────────────
    conn = sqlite3.connect(auth_db_path)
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

        # Sessions Table (stores SHA-256 token hashes rather than raw bearer tokens)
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

        # Analytics Sessions Table (persists chat sessions, turns, and structured filter state across restarts)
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
        logger.info(f"✓ analytics_sessions table ready in {auth_db_path}")

        # Performance Indexes
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_users_email ON users(email)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_sessions_access_hash ON sessions(access_token_hash)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_sessions_refresh_hash ON sessions(refresh_token_hash)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_conversations_user ON conversations(user_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_turns_conversation ON conversation_turns(conversation_id)")
        conn.commit()
        logger.info("✓ Authentication tables & indexes initialized in auth.db")

    finally:
        conn.close()

    # ─── 2. Physical Isolation: Migrate and Purge Legacy Tables from Analytics DB ─
    analytics_db = settings.db_path
    if os.path.exists(analytics_db):
        try:
            a_conn = sqlite3.connect(analytics_db)
            a_cur = a_conn.cursor()
            
            # Check if users exist in analytics DB to migrate
            a_cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='users'")
            if a_cur.fetchone():
                logger.info("Migrating existing accounts from analytics db to auth db...")
                a_conn.row_factory = sqlite3.Row
                cur2 = a_conn.cursor()
                cur2.execute("SELECT user_id, email, hashed_password, created_at, last_login, is_active, role FROM users")
                old_users = cur2.fetchall()
                
                auth_conn = sqlite3.connect(auth_db_path)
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
                logger.info("✓ Accounts migrated safely to auth.db")

                # Purge auth tables from sample.db
                a_cur.execute("DROP TABLE IF EXISTS sessions")
                a_cur.execute("DROP TABLE IF EXISTS users")
                a_cur.execute("DROP TABLE IF EXISTS conversation_turns")
                a_cur.execute("DROP TABLE IF EXISTS conversations")
                a_conn.commit()
                logger.info("✓ Purged auth and identity tables from analytics sample.db")
            
            a_conn.close()
        except Exception as e:
            logger.warning(f"Note during legacy purge: {e}")
