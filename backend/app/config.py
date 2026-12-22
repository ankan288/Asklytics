from functools import lru_cache
from typing import Optional
from pydantic_settings import BaseSettings

_INSECURE_DEFAULT_SECRETS = {
    "",
    "asklytics-dev-jwt-secret-key-32chars-min",
    "your-jwt-secret-here",
    "your-supabase-jwt-secret",
    "changeme",
    "secret",
}


class Settings(BaseSettings):
    # LLM
    gemini_api_key: str = ""
    groq_api_key: str = ""  # Free fallback when Gemini fails
    llm_timeout_seconds: float = 30.0  # Total deadline for AI provider calls
    llm_max_attempts: int = 3  # Maximum retry/fallback attempts per stage call

    # CORS - Updated for deployment
    cors_origin: str = "http://localhost:3000"
    trusted_proxies: str = ""  # Comma-separated IPs of trusted reverse proxies
    use_shared_rate_limit: bool = True  # Shared SQLite rate limiter across workers

    # Analytics Database (Holds ONLY analytics data e.g. amazon_sales, never auth credentials)
    db_path: str = "./sample.db"
    sample_csv_path: str = ""
    uploads_dir: str = "./uploads"  # Persistent SQLite dataset store shared across workers
    postgres_url: Optional[str] = None

    # Authentication & Identity Database (Physically separated from analytics queries)
    auth_db_path: str = "./auth.db"

    # Production database flag
    use_postgres: bool = False

    # Supabase Authentication (optional external identity provider)
    supabase_url: str = ""
    supabase_key: str = ""
    supabase_jwt_secret: str = ""

    # Supabase Storage for file uploads
    supabase_storage_bucket: str = "csv-uploads"

    # Application JWT Signing Secret (strictly required and non-default in production/staging)
    jwt_secret: str = "asklytics-dev-jwt-secret-key-32chars-min"
    jwt_algorithm: str = "HS256"
    jwt_access_token_expire_minutes: int = 60
    jwt_refresh_token_expire_days: int = 7

    # Deployment settings
    port: int = 8000
    environment: str = "development"  # development, staging, production

    # Initial Admin Bootstrap & Retention Controls
    admin_bootstrap_email: str = ""
    admin_bootstrap_password: str = ""
    data_retention_days: int = 30
    uploads_retention_hours: int = 24

    model_config = {"env_file": ".env", "extra": "ignore"}


def validate_security_config(settings: Optional[Settings] = None) -> None:
    """Fail startup loudly if staging/production uses a missing, short, or default signing secret."""
    cfg = settings or get_settings()
    env = (cfg.environment or "development").lower().strip()
    if env in ("production", "staging"):
        secret = (cfg.jwt_secret or "").strip()
        if secret in _INSECURE_DEFAULT_SECRETS or len(secret) < 32:
            raise RuntimeError(
                "SECURITY CONFIG ERROR: JWT_SECRET must be set to a unique random secret (>= 32 characters) in staging/production."
            )
        if cfg.use_postgres and not cfg.postgres_url:
            raise RuntimeError(
                "DATABASE CONFIG ERROR: POSTGRES_URL must be set when USE_POSTGRES=true."
            )


@lru_cache
def get_settings() -> Settings:
    return Settings()
