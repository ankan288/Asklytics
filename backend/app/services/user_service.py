"""
User service - Identity and session management with dedicated auth database.
Stores only SHA-256 hashes of bearer credentials, handles refresh token rotation,
legacy password rehashing, and fail-closed revocation enforcement.
"""
import sqlite3
import uuid
import logging
import hashlib
from datetime import datetime, timedelta
from typing import Dict, Optional, List, Any
from app.config import get_settings
from app.services.auth_service import AuthService

logger = logging.getLogger(__name__)


class UserService:
    """Handles user CRUD and fail-closed session operations with dedicated auth database."""

    def __init__(self):
        self.settings = get_settings()

    def _get_connection(self) -> sqlite3.Connection:
        """Get connection to dedicated authentication database."""
        auth_db_path = getattr(self.settings, "auth_db_path", "./auth.db") or "./auth.db"
        conn = sqlite3.connect(auth_db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def create_user(self, email: str, hashed_password: str, role: str = "user") -> str:
        """Create a new user with specified role."""
        user_id = str(uuid.uuid4())
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO users (user_id, email, hashed_password, created_at, role)
                VALUES (?, ?, ?, ?, ?)
            """, (user_id, email.lower().strip(), hashed_password, datetime.utcnow().isoformat(), role))
            conn.commit()
            logger.info(f"✓ User created: {user_id} with role {role}")
            return user_id
        except sqlite3.IntegrityError:
            raise ValueError("Email already registered")
        except Exception as e:
            logger.error(f"Error creating user: {e}")
            raise
        finally:
            conn.close()

    def update_password_hash(self, user_id: str, new_hashed_password: str) -> None:
        """Upgrade legacy password hash to bcrypt upon successful login."""
        conn = self._get_connection()
        try:
            conn.execute(
                "UPDATE users SET hashed_password = ? WHERE user_id = ?",
                (new_hashed_password, user_id),
            )
            conn.commit()
        finally:
            conn.close()

    def get_user_by_email(self, email: str) -> Optional[Dict]:
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM users WHERE LOWER(email) = LOWER(?)", (email.strip(),))
            row = cursor.fetchone()
            return dict(row) if row else None
        except Exception as e:
            logger.error(f"Error fetching user by email: {e}")
            return None
        finally:
            conn.close()

    def get_user_by_id(self, user_id: str) -> Optional[Dict]:
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
            row = cursor.fetchone()
            return dict(row) if row else None
        except Exception as e:
            logger.error(f"Error fetching user by ID: {e}")
            return None
        finally:
            conn.close()

    def update_last_login(self, user_id: str) -> None:
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("""
                UPDATE users SET last_login = ? WHERE user_id = ?
            """, (datetime.utcnow().isoformat(), user_id))
            conn.commit()
        except Exception as e:
            logger.error(f"Error updating last login: {e}")
        finally:
            conn.close()

    def list_users(self, limit: int = 50) -> List[Dict]:
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT user_id, email, role, created_at, last_login, is_active
                FROM users
                ORDER BY created_at DESC
                LIMIT ?
            """, (limit,))
            return [dict(row) for row in cursor.fetchall()]
        except Exception as e:
            logger.error(f"Error listing users: {e}")
            return []
        finally:
            conn.close()

    def update_user_role(self, user_id: str, new_role: str) -> bool:
        if new_role not in ["user", "admin"]:
            raise ValueError("Role must be 'user' or 'admin'")

        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("""
                UPDATE users SET role = ? WHERE user_id = ?
            """, (new_role, user_id))
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()

    def create_session(self, user_id: str) -> Dict[str, Any]:
        """
        Create session with sid-bound JWT tokens.
        Stores SHA-256 hashes of tokens rather than raw bearer tokens.
        """
        try:
            session_id = str(uuid.uuid4())
            tokens = AuthService.create_tokens(user_id, session_id=session_id)

            conn = self._get_connection()
            cursor = conn.cursor()

            expires_at = datetime.utcnow() + timedelta(days=self.settings.jwt_refresh_token_expire_days)
            access_hash = hashlib.sha256(tokens["access_token"].encode()).hexdigest()
            refresh_hash = hashlib.sha256(tokens["refresh_token"].encode()).hexdigest()

            cursor.execute("""
                INSERT INTO sessions (session_id, user_id, access_token_hash, refresh_token_hash, expires_at)
                VALUES (?, ?, ?, ?, ?)
            """, (
                session_id,
                user_id,
                access_hash,
                refresh_hash,
                expires_at.isoformat()
            ))
            conn.commit()
            conn.close()

            logger.debug(f"✓ Session created with hashed tokens for user: {user_id}")
            return tokens

        except Exception as e:
            logger.error(f"Error creating session: {e}")
            raise ValueError("Failed to create session")

    def rotate_refresh_session(self, refresh_token: str) -> Optional[Dict[str, Any]]:
        """
        Validate that refresh_token exists in sessions, is unrevoked, and is unexpired,
        then rotate both access and refresh tokens atomically so old tokens cannot be reused.
        """
        if not refresh_token:
            return None
        refresh_hash = hashlib.sha256(refresh_token.strip().encode()).hexdigest()
        conn = self._get_connection()
        try:
            row = conn.execute(
                "SELECT session_id, user_id, expires_at, revoked_at FROM sessions WHERE refresh_token_hash = ?",
                (refresh_hash,),
            ).fetchone()
            if not row:
                logger.warning("Refresh rejected: unknown or already-rotated refresh token")
                return None
            if row["revoked_at"] is not None:
                logger.warning("Refresh rejected: session has been revoked")
                return None
            if datetime.fromisoformat(row["expires_at"]) <= datetime.utcnow():
                logger.warning("Refresh rejected: session expired")
                return None

            session_id = row["session_id"]
            user_id = row["user_id"]
            new_tokens = AuthService.create_tokens(user_id, session_id=session_id)
            new_access_hash = hashlib.sha256(new_tokens["access_token"].encode()).hexdigest()
            new_refresh_hash = hashlib.sha256(new_tokens["refresh_token"].encode()).hexdigest()
            new_expires_at = datetime.utcnow() + timedelta(days=self.settings.jwt_refresh_token_expire_days)

            conn.execute(
                """
                UPDATE sessions
                SET access_token_hash = ?, refresh_token_hash = ?, expires_at = ?
                WHERE session_id = ? AND refresh_token_hash = ?
                """,
                (new_access_hash, new_refresh_hash, new_expires_at.isoformat(), session_id, refresh_hash),
            )
            conn.commit()
            return new_tokens
        except Exception as e:
            logger.error(f"Error rotating refresh session (fail-closed): {e}")
            return None
        finally:
            conn.close()

    def revoke_session(self, token: str, session_id: Optional[str] = None) -> bool:
        """Revoke active session by token hash or session_id on logout."""
        if not token and not session_id:
            return False
        token_hash = hashlib.sha256(token.strip().encode()).hexdigest() if token else ""
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            if session_id:
                cursor.execute("""
                    UPDATE sessions
                    SET revoked_at = ?
                    WHERE session_id = ? OR access_token_hash = ? OR refresh_token_hash = ?
                """, (datetime.utcnow().isoformat(), session_id, token_hash, token_hash))
            else:
                cursor.execute("""
                    UPDATE sessions
                    SET revoked_at = ?
                    WHERE access_token_hash = ? OR refresh_token_hash = ?
                """, (datetime.utcnow().isoformat(), token_hash, token_hash))
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()

    def is_session_revoked(self, token: str, session_id: Optional[str] = None) -> bool:
        """
        Fail-closed revocation check:
        - Returns True on ANY database error.
        - If session_id ('sid') is bound in the JWT, the session MUST exist, be unrevoked,
          be unexpired, and match the current access_token_hash (blocking post-logout or pre-rotation tokens).
        """
        if not token:
            return True
        token_hash = hashlib.sha256(token.strip().encode()).hexdigest()
        conn = None
        try:
            conn = self._get_connection()
            cursor = conn.cursor()
            if session_id:
                row = cursor.execute(
                    "SELECT access_token_hash, expires_at, revoked_at FROM sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                if not row:
                    return True  # Unknown sid -> reject (fail closed)
                if row["revoked_at"] is not None:
                    return True
                if row["access_token_hash"] != token_hash:
                    return True  # Stale pre-rotation access token -> reject
                if datetime.fromisoformat(row["expires_at"]) <= datetime.utcnow():
                    return True
                return False

            row = cursor.execute(
                """
                SELECT revoked_at FROM sessions
                WHERE access_token_hash = ? OR refresh_token_hash = ?
                """,
                (token_hash, token_hash),
            ).fetchone()
            if not row:
                return False
            return row["revoked_at"] is not None
        except Exception as e:
            logger.error(f"Error checking token revocation (failing closed): {e}")
            return True  # Fail CLOSED on DB/connection errors
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
