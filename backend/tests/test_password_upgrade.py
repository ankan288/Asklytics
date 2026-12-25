import hashlib
from app.services.auth_service import AuthService


def test_password_transition():
    salt = "a" * 32
    legacy = salt + ":" + hashlib.sha256((salt + "example").encode()).hexdigest()
    assert AuthService.verify_password("example", legacy)
    assert AuthService.needs_rehash(legacy)
    current = AuthService.hash_password("example")
    assert current.startswith("$argon2id$")
    assert not AuthService.needs_rehash(current)
    assert AuthService.verify_password("example", current)
    for encoded in (legacy, current, "$argon2id$broken", ""):
        assert not AuthService.verify_password("incorrect", encoded)


def test_session_rotation_across_month_end(tmp_path, monkeypatch):
    from datetime import datetime, timedelta
    from app.config import get_settings
    from app.database.init_auth_tables import init_auth_tables
    from app.services import auth_service, user_service
    import sqlite3

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 31, 23, 59, 59, tzinfo=tz)

        @classmethod
        def utcnow(cls):
            return cls.now()

    settings = get_settings()
    db = str(tmp_path / "auth.db")
    monkeypatch.setattr(settings, "auth_db_path", db)
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "data.db"))
    monkeypatch.setattr(settings, "jwt_refresh_token_expire_days", 5)
    monkeypatch.setattr(auth_service, "datetime", Frozen)
    monkeypatch.setattr(user_service, "datetime", Frozen)
    init_auth_tables()
    service = user_service.UserService()
    user = service.create_user("tester@example.com", AuthService.hash_password("fixture"))
    first = service.create_session(user)
    second = service.create_session(user)
    for key in ("access_token", "refresh_token"):
        assert first[key] != second[key]
    with sqlite3.connect(db) as conn:
        rows = conn.execute("SELECT expires_at FROM sessions").fetchall()
    assert len(rows) == 2
    for (expiry,) in rows:
        assert datetime.fromisoformat(expiry) == Frozen.utcnow() + timedelta(days=5)
