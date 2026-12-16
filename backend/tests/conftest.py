import os
import sqlite3
import pytest
from app.config import get_settings


@pytest.fixture(scope="module", autouse=True)
def clear_persisted_rate_limits():
    """Reset persisted rate_limits between test modules so consecutive pytest runs stay deterministic."""
    auth_db = getattr(get_settings(), "auth_db_path", "./auth.db") or "./auth.db"
    if os.path.exists(auth_db):
        try:
            conn = sqlite3.connect(auth_db)
            conn.execute("DELETE FROM rate_limits WHERE client_key = 'testclient'")
            conn.commit()
            conn.close()
        except Exception:
            pass
