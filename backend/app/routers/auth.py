"""
Authentication router - Login, signup, refresh rotation, server revocation logout, and /me.
"""
import logging
from typing import Optional
from fastapi import APIRouter, HTTPException, status, Request, Body
from pydantic import BaseModel
from app.models.auth_models import (
    SignUpRequest, LoginRequest, RefreshTokenRequest,
    TokenResponse, UserProfile, AuthResponse
)
from app.services.auth_service import AuthService
from app.services.user_service import UserService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])


class LogoutRequest(BaseModel):
    refresh_token: Optional[str] = None


@router.post("/register", response_model=AuthResponse, status_code=status.HTTP_201_CREATED)
async def register(request: SignUpRequest):
    """Register new user account using bcrypt password hashing."""
    user_service = UserService()

    existing_user = user_service.get_user_by_email(request.email)
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email already registered"
        )

    try:
        hashed_password = AuthService.hash_password(request.password)
        user_id = user_service.create_user(request.email, hashed_password)
        tokens = user_service.create_session(user_id)
        user = user_service.get_user_by_id(user_id)

        return AuthResponse(
            user=UserProfile(
                id=user["user_id"],
                email=user["email"],
                role=user.get("role", "user"),
                created_at=user["created_at"],
                last_login=user["last_login"]
            ),
            access_token=tokens["access_token"],
            refresh_token=tokens["refresh_token"],
            token_type="bearer",
            expires_in=tokens["expires_in"]
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(f"Signup error: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to create account")


@router.post("/login", response_model=AuthResponse)
async def login(request: LoginRequest):
    """Login with email and password; automatically upgrades legacy SHA-256 hashes to bcrypt."""
    user_service = UserService()

    try:
        user = user_service.get_user_by_email(request.email)

        if not user or not AuthService.verify_password(request.password, user["hashed_password"]):
            logger.warning(f"Failed login attempt for: {request.email}")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid email or password"
            )

        if not user.get("is_active", True):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account is inactive")

        # Upgrade legacy SHA-256 password hash transparently to bcrypt
        if AuthService.needs_rehash(user["hashed_password"]):
            new_hash = AuthService.hash_password(request.password)
            user_service.update_password_hash(user["user_id"], new_hash)
            logger.info(f"Migrated legacy password hash to bcrypt for user {user['user_id']}")

        user_service.update_last_login(user["user_id"])
        tokens = user_service.create_session(user["user_id"])

        return AuthResponse(
            user=UserProfile(
                id=user["user_id"],
                email=user["email"],
                role=user.get("role", "user"),
                created_at=user["created_at"],
                last_login=user["last_login"]
            ),
            access_token=tokens["access_token"],
            refresh_token=tokens["refresh_token"],
            token_type="bearer",
            expires_in=tokens["expires_in"]
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Login error: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Login failed")


@router.post("/refresh", response_model=TokenResponse)
async def refresh(request: RefreshTokenRequest):
    """
    Validate refresh token signature, expiry, and session revocation/rotation state;
    issue a rotated access + refresh token pair matching TokenResponse.
    """
    payload = AuthService.verify_token_payload(request.refresh_token, token_type="refresh")
    if not payload:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired refresh token"
        )

    user_service = UserService()
    rotated = user_service.rotate_refresh_session(request.refresh_token)
    if not rotated:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token revoked, reused, or expired"
        )

    return TokenResponse(
        access_token=rotated["access_token"],
        refresh_token=rotated["refresh_token"],
        token_type=rotated["token_type"],
        expires_in=rotated["expires_in"],
    )


@router.post("/logout")
async def logout(
    request: Request,
    body: Optional[LogoutRequest] = Body(default=None),
):
    """
    Logout user and revoke active session (both access and refresh tokens) in backend database.
    """
    user_service = UserService()
    auth_header = request.headers.get("Authorization", "")
    token = AuthService.extract_token_from_header(auth_header)

    revoked_any = False
    if token:
        payload = AuthService.verify_token_payload(token, token_type="access")
        sid = payload.get("sid") if payload else None
        if user_service.revoke_session(token, session_id=sid):
            revoked_any = True

    if body and body.refresh_token:
        r_payload = AuthService.verify_token_payload(body.refresh_token, token_type="refresh")
        r_sid = r_payload.get("sid") if r_payload else None
        if user_service.revoke_session(body.refresh_token, session_id=r_sid):
            revoked_any = True

    logger.info(f"Logout processed (session revoked={revoked_any})")
    return {"status": "logged out", "revoked": revoked_any, "message": "Session revoked successfully"}


def _resolve_authenticated_user_id(request: Request, user_service: UserService) -> str:
    user_id = getattr(request.state, "user_id", None)
    if not user_id:
        auth_header = request.headers.get("Authorization", "")
        token = AuthService.extract_token_from_header(auth_header)
        if token:
            payload = AuthService.verify_token_payload(token, token_type="access")
            if payload and not user_service.is_session_revoked(token, session_id=payload.get("sid")):
                user_id = payload.get("sub")
    if not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    return user_id


@router.get("/me", response_model=UserProfile)
async def get_current_user(request: Request):
    """Get current user info (requires valid, unrevoked access token)."""
    user_service = UserService()
    user_id = _resolve_authenticated_user_id(request, user_service)

    user = user_service.get_user_by_id(user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    return UserProfile(
        id=user["user_id"],
        email=user["email"],
        role=user.get("role", "user"),
        created_at=user["created_at"],
        last_login=user["last_login"]
    )


@router.get("/my-data/export")
async def export_my_data(request: Request):
    """Export the authenticated user's profile, conversations, sessions, and upload metadata."""
    user_service = UserService()
    user_id = _resolve_authenticated_user_id(request, user_service)
    try:
        return user_service.export_user_data(user_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")


@router.delete("/account")
async def delete_my_account(request: Request):
    """Erase the authenticated user's account and all associated sessions, chats, and uploads."""
    user_service = UserService()
    user_id = _resolve_authenticated_user_id(request, user_service)
    try:
        summary = user_service.delete_user_account_and_data(user_id)
        logger.info(f"User {user_id} completed self-service account erasure: {summary}")
        return {"status": "deleted", "summary": summary}
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
