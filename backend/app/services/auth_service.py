"""
Asklytics: Authentication service — bcrypt password hashing, JWT token generation/validation,
strict signing-key separation, and refresh token rotation.
"""
import uuid
import jwt
import bcrypt
import hashlib
import logging
from datetime import datetime, timedelta, timezone
from typing import Dict, Tuple, Optional, Any
from app.config import get_settings, validate_security_config

logger = logging.getLogger(__name__)


class AuthService:
    """Handles JWT tokens and bcrypt password hashing."""

    @staticmethod
    def _get_signing_secret() -> str:
        settings = get_settings()
        validate_security_config(settings)
        return settings.jwt_secret

    # ─── Password Hashing (bcrypt with legacy SHA-256 verification & rehash) ──

    @staticmethod
    def hash_password(password: str) -> str:
        """Hash a password using adaptive bcrypt (cost factor 12)."""
        hashed = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12))
        return hashed.decode("utf-8")

    @staticmethod
    def needs_rehash(hashed_password: str) -> bool:
        """Return True if stored hash uses legacy SHA-256 format instead of bcrypt."""
        return not (hashed_password or "").startswith("$2")

    @staticmethod
    def verify_password(password: str, hashed_password: str) -> bool:
        """Verify password against bcrypt hash or legacy salted SHA-256 hash."""
        if not password or not hashed_password:
            return False
        if hashed_password.startswith("$2"):
            try:
                return bcrypt.checkpw(password.encode("utf-8"), hashed_password.encode("utf-8"))
            except (ValueError, TypeError):
                return False
        # Legacy salt:sha256hex verification
        try:
            salt, stored_hash = hashed_password.split(":", 1)
            hash_obj = hashlib.sha256((salt + password).encode())
            return hash_obj.hexdigest() == stored_hash
        except (ValueError, AttributeError):
            return False

    # ─── JWT Token Generation ──────────────────────────────────────────────

    @staticmethod
    def create_access_token(user_id: str, session_id: Optional[str] = None) -> Tuple[str, dict]:
        """Create short-lived JWT access token signed with application JWT secret."""
        settings = get_settings()
        secret = AuthService._get_signing_secret()
        now = datetime.now(timezone.utc)
        expire = now + timedelta(minutes=settings.jwt_access_token_expire_minutes)

        payload: Dict[str, Any] = {
            "sub": user_id,
            "type": "access",
            "jti": str(uuid.uuid4()),
            "iat": int(now.timestamp()),
            "exp": int(expire.timestamp()),
        }
        if session_id:
            payload["sid"] = session_id

        token = jwt.encode(payload, secret, algorithm=settings.jwt_algorithm)
        return token, {
            "access_token": token,
            "token_type": "bearer",
            "expires_in": settings.jwt_access_token_expire_minutes * 60,
        }

    @staticmethod
    def create_refresh_token(user_id: str, session_id: Optional[str] = None) -> Tuple[str, dict]:
        """Create long-lived JWT refresh token signed with application JWT secret."""
        settings = get_settings()
        secret = AuthService._get_signing_secret()
        now = datetime.now(timezone.utc)
        expire = now + timedelta(days=settings.jwt_refresh_token_expire_days)

        payload: Dict[str, Any] = {
            "sub": user_id,
            "type": "refresh",
            "jti": str(uuid.uuid4()),
            "iat": int(now.timestamp()),
            "exp": int(expire.timestamp()),
        }
        if session_id:
            payload["sid"] = session_id

        token = jwt.encode(payload, secret, algorithm=settings.jwt_algorithm)
        return token, {
            "refresh_token": token,
            "expires_in": settings.jwt_refresh_token_expire_days * 86400,
        }

    @staticmethod
    def create_tokens(user_id: str, session_id: Optional[str] = None) -> Dict[str, Any]:
        """Generate paired JWT access token and refresh token."""
        settings = get_settings()
        access_token, _ = AuthService.create_access_token(user_id, session_id=session_id)
        refresh_token, _ = AuthService.create_refresh_token(user_id, session_id=session_id)

        return {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "token_type": "bearer",
            "expires_in": settings.jwt_access_token_expire_minutes * 60,
        }

    # ─── Token Verification ────────────────────────────────────────────────

    @staticmethod
    def verify_token_payload(token: str, token_type: str = "access") -> Optional[Dict[str, Any]]:
        """Verify JWT signature, expiry, and strict token type; return decoded payload or None."""
        settings = get_settings()
        secret = AuthService._get_signing_secret()
        try:
            payload = jwt.decode(token, secret, algorithms=[settings.jwt_algorithm])

            token_type_from_payload = payload.get("type")
            if token_type and token_type_from_payload != token_type:
                logger.warning(f"Invalid token type: expected '{token_type}', got '{token_type_from_payload}'")
                return None

            if not payload.get("sub"):
                return None

            return payload
        except (jwt.ExpiredSignatureError, jwt.InvalidTokenError):
            return None
        except Exception as e:
            logger.error(f"Token verification error: {e}")
            return None

    @staticmethod
    def verify_token(token: str, token_type: str = "access") -> Optional[str]:
        """Verify JWT token and return user_id."""
        payload = AuthService.verify_token_payload(token, token_type=token_type)
        return payload.get("sub") if payload else None

    @staticmethod
    def verify_access_token(token: str) -> Optional[str]:
        return AuthService.verify_token(token, token_type="access")

    @staticmethod
    def verify_refresh_token(token: str) -> Optional[str]:
        return AuthService.verify_token(token, token_type="refresh")

    @staticmethod
    def decode_token(token: str) -> Dict:
        try:
            return jwt.decode(token, options={"verify_signature": False})
        except Exception:
            return {}

    @staticmethod
    def refresh_access_token(refresh_token: str) -> Optional[Dict[str, Any]]:
        """Generate a rotated token pair matching TokenResponse from a valid refresh token."""
        payload = AuthService.verify_token_payload(refresh_token, token_type="refresh")
        if not payload:
            return None
        return AuthService.create_tokens(payload["sub"], session_id=payload.get("sid"))

    @staticmethod
    def validate_password_strength(password: str) -> Tuple[bool, str]:
        if len(password) < 8:
            return False, "Password must be at least 8 characters"
        if not any(c.isupper() for c in password):
            return False, "Password must contain at least one uppercase letter"
        if not any(c.islower() for c in password):
            return False, "Password must contain at least one lowercase letter"
        if not any(c.isdigit() for c in password):
            return False, "Password must contain at least one number"
        return True, ""

    @staticmethod
    def extract_token_from_header(auth_header: str) -> Optional[str]:
        if not auth_header:
            return None
        parts = auth_header.split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return None
        return parts[1]

    @staticmethod
    def get_token_expiry_info(token: str) -> Optional[dict]:
        try:
            unverified = jwt.decode(token, options={"verify_signature": False})
            exp_timestamp = unverified.get("exp")
            if not exp_timestamp:
                return None
            exp_datetime = datetime.fromtimestamp(exp_timestamp, tz=timezone.utc)
            now = datetime.now(timezone.utc)
            return {
                "expires_at": exp_datetime.isoformat(),
                "expires_in_seconds": int((exp_datetime - now).total_seconds()),
                "is_expired": now > exp_datetime,
            }
        except Exception:
            return None

    @staticmethod
    def should_refresh_token(token: str) -> bool:
        try:
            unverified = jwt.decode(token, options={"verify_signature": False})
            exp_timestamp = unverified.get("exp")
            if not exp_timestamp:
                return True
            exp_datetime = datetime.fromtimestamp(exp_timestamp, tz=timezone.utc)
            now = datetime.now(timezone.utc)
            return (exp_datetime - now) < timedelta(minutes=5)
        except Exception:
            return True
