from functools import lru_cache
from typing import Optional
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # LLM
    gemini_api_key: str = ""
    groq_api_key: str = ""  # Free fallback when Gemini fails
    llm_timeout_seconds: float = 30.0  # Total deadline for AI provider calls
    llm_max_attempts: int = 3  # Maximum retry/fallback attempts per stage call

    # CORS - Updated for Render deployment
    cors_origin: str = "http://localhost:3000"  # Will be overridden in production

    # Analytics Database (Holds ONLY analytics data e.g. amazon_sales, never auth credentials)
    db_path: str = "./sample.db"
    sample_csv_path: str = ""
    postgres_url: Optional[str] = None  # Required for production: postgresql://user:pass@host:5432/dbname

    # Authentication & Identity Database (Physically separated from analytics queries)
    auth_db_path: str = "./auth.db"

    # Production database flag
    use_postgres: bool = False  # Set to True in production

    # Supabase Authentication (optional external identity provider)
    supabase_url: str = ""
    supabase_key: str = ""  # Service role key for backend
    supabase_jwt_secret: str = "asklytics-dev-jwt-secret-key-32chars-min"

    # Supabase Storage for file uploads
    supabase_storage_bucket: str = "csv-uploads"

    # JWT (for token generation/validation)
    jwt_secret: str = "asklytics-dev-jwt-secret-key-32chars-min"
    jwt_algorithm: str = "HS256"
    jwt_access_token_expire_minutes: int = 60
    jwt_refresh_token_expire_days: int = 7

    # Render deployment settings
    port: int = 8000
    environment: str = "development"  # development, production

    model_config = {"env_file": ".env", "extra": "ignore"}


@lru_cache
def get_settings() -> Settings:
    return Settings()
