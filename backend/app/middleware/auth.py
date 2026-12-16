"""
Authentication middleware - Validates JWT access tokens and enforces fail-closed revocation on protected routes.
"""
import logging
from fastapi import Request, HTTPException, status
from starlette.middleware.base import BaseHTTPMiddleware
from fastapi.responses import JSONResponse
from app.services.auth_service import AuthService
from app.services.user_service import UserService

logger = logging.getLogger(__name__)

# Strictly public routes that do not require authentication
PUBLIC_ROUTES = {
    "/",
    "/auth/register",
    "/auth/login",
    "/auth/refresh",
    "/auth/logout",
    "/health",
    "/docs",
    "/openapi.json",
    "/redoc",
}


class AuthMiddleware(BaseHTTPMiddleware):
    """
    JWT token validation middleware.
    Validates Authorization header, checks fail-closed session revocation, and injects user_id into request state.
    """

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        for public_route in PUBLIC_ROUTES:
            if path == public_route or (public_route != "/" and path.startswith(public_route + "/")) or path.startswith(public_route + "?"):
                return await call_next(request)

        if request.method == "OPTIONS":
            return await call_next(request)

        auth_header = request.headers.get("Authorization", "")
        if not auth_header or not auth_header.startswith("Bearer "):
            logger.warning(f"Missing or invalid auth header for {request.url.path}")
            return JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={"detail": "Authentication required. Please log in to continue."},
                headers={"WWW-Authenticate": "Bearer"},
            )

        token = auth_header[7:].strip()

        try:
            payload = AuthService.verify_token_payload(token, token_type="access")
            if not payload:
                return JSONResponse(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    content={"detail": "Invalid or expired access token. Please log in again."},
                    headers={"WWW-Authenticate": "Bearer"},
                )

            user_id = payload["sub"]
            session_id = payload.get("sid")

            # Fail-closed session revocation & active session check
            user_service = UserService()
            if user_service.is_session_revoked(token, session_id=session_id):
                logger.warning(f"Revoked or invalid session token presented for {request.url.path}")
                return JSONResponse(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    content={"detail": "Session has been revoked or expired. Please log in again."},
                    headers={"WWW-Authenticate": "Bearer"},
                )

            request.state.user_id = user_id
            request.state.session_id = session_id

        except Exception as e:
            logger.error(f"Unexpected auth error: {e}")
            return JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={"detail": "Authentication failed. Please log in again."},
                headers={"WWW-Authenticate": "Bearer"},
            )

        return await call_next(request)


def get_current_user(request: Request) -> str:
    """Get current user_id from request state."""
    user_id = getattr(request.state, "user_id", None)
    if not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not authenticated")
    return user_id
