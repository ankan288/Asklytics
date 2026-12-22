"""
Asklytics API Rate Limiting Middleware.
- Only trusts X-Forwarded-For / X-Real-IP when peer IP is an explicit trusted proxy.
- Supports shared multi-worker sliding-window persistence via auth.db.
"""
import os
import time
import sqlite3
import logging
from collections import defaultdict
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from app.config import get_settings
from app.database.init_auth_tables import connect_auth_db

logger = logging.getLogger(__name__)

ROUTE_LIMITS = {
    "/query": (20, 60),            # 20 requests per minute
    "/upload": (10, 60),           # 10 CSV uploads per minute
    "/auth/login": (10, 60),       # 10 login attempts per minute
    "/auth/register": (10, 60),    # 10 registrations per minute
    "/admin": (30, 60),            # 30 admin actions per minute
}
DEFAULT_LIMIT = (120, 60)          # 120 requests per minute


class RateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app):
        super().__init__(app)
        self.history = defaultdict(lambda: defaultdict(list))

    def _get_client_ip(self, request: Request) -> str:
        """
        Extract client IP securely.
        Only honors X-Forwarded-For / X-Real-IP when the direct peer is in TRUSTED_PROXIES.
        """
        peer_ip = request.client.host if request.client else "127.0.0.1"
        settings = get_settings()
        trusted_raw = getattr(settings, "trusted_proxies", "") or ""
        trusted_set = {ip.strip() for ip in trusted_raw.split(",") if ip.strip()}

        if peer_ip in trusted_set:
            forwarded = request.headers.get("X-Forwarded-For")
            if forwarded:
                return forwarded.split(",")[0].strip()
            real_ip = request.headers.get("X-Real-IP")
            if real_ip:
                return real_ip.strip()

        return peer_ip

    def _check_and_record_shared(self, client_ip: str, route_key: str, max_requests: int, window_secs: int, now: float):
        """Atomic SQLite sliding-window check shared across workers."""
        settings = get_settings()
        auth_db = getattr(settings, "auth_db_path", "./auth.db") or "./auth.db"
        if not getattr(settings, "use_shared_rate_limit", True) or not os.path.exists(auth_db):
            return None

        window_start = now - window_secs
        try:
            conn = connect_auth_db(auth_db)
            cur = conn.cursor()
            cur.execute("""
                CREATE TABLE IF NOT EXISTS rate_limits (
                    client_key TEXT NOT NULL,
                    route_key TEXT NOT NULL,
                    timestamp REAL NOT NULL
                )
            """)
            cur.execute(
                "DELETE FROM rate_limits WHERE client_key = ? AND route_key = ? AND timestamp <= ?",
                (client_ip, route_key, window_start),
            )
            rows = cur.execute(
                "SELECT timestamp FROM rate_limits WHERE client_key = ? AND route_key = ? ORDER BY timestamp ASC",
                (client_ip, route_key),
            ).fetchall()
            current_count = len(rows)
            if current_count >= max_requests:
                oldest = rows[0][0]
                retry_after = max(1, int(window_secs - (now - oldest)) + 1)
                conn.commit()
                conn.close()
                return False, retry_after, current_count

            cur.execute(
                "INSERT INTO rate_limits (client_key, route_key, timestamp) VALUES (?, ?, ?)",
                (client_ip, route_key, now),
            )
            conn.commit()
            conn.close()
            return True, max(0, max_requests - (current_count + 1)), current_count + 1
        except Exception as e:
            logger.debug(f"Shared rate limiter fallback to memory: {e}")
            return None

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if request.method == "OPTIONS" or path in ["/health", "/docs", "/openapi.json", "/redoc"]:
            return await call_next(request)

        client_ip = self._get_client_ip(request)
        now = time.time()

        max_requests, window_secs = DEFAULT_LIMIT
        matched_prefix = "default"
        for route_prefix, limit in ROUTE_LIMITS.items():
            if path.startswith(route_prefix):
                max_requests, window_secs = limit
                matched_prefix = route_prefix
                break

        shared_res = self._check_and_record_shared(client_ip, matched_prefix, max_requests, window_secs, now)
        if shared_res is not None:
            allowed, val, _ = shared_res
            if not allowed:
                retry_after = val
                logger.warning(f"Rate limit exceeded for {client_ip} on {path}")
                return JSONResponse(
                    status_code=429,
                    content={
                        "detail": f"Rate limit exceeded. Maximum {max_requests} requests per {window_secs} seconds allowed for this endpoint.",
                        "retry_after_seconds": retry_after,
                    },
                    headers={
                        "Retry-After": str(retry_after),
                        "X-RateLimit-Limit": str(max_requests),
                        "X-RateLimit-Remaining": "0",
                    },
                )
            remaining = val
        else:
            window_start = now - window_secs
            timestamps = self.history[client_ip][matched_prefix]
            self.history[client_ip][matched_prefix] = [t for t in timestamps if t > window_start]
            current_count = len(self.history[client_ip][matched_prefix])

            if current_count >= max_requests:
                retry_after = max(1, int(window_secs - (now - self.history[client_ip][matched_prefix][0])) + 1)
                return JSONResponse(
                    status_code=429,
                    content={
                        "detail": f"Rate limit exceeded. Maximum {max_requests} requests per {window_secs} seconds allowed for this endpoint.",
                        "retry_after_seconds": retry_after,
                    },
                    headers={
                        "Retry-After": str(retry_after),
                        "X-RateLimit-Limit": str(max_requests),
                        "X-RateLimit-Remaining": "0",
                    },
                )
            self.history[client_ip][matched_prefix].append(now)
            remaining = max(0, max_requests - (current_count + 1))

        response = await call_next(request)
        response.headers["X-RateLimit-Limit"] = str(max_requests)
        response.headers["X-RateLimit-Remaining"] = str(remaining)
        return response
