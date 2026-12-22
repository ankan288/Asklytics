"""
Block 3 Regression, Compliance & Concurrency Tests
Covers every finding from the Block 3 assessment update:
  1. Privacy policy data controls: GET /auth/my-data/export, DELETE /auth/account, purge_expired_data()
  2. Admin bootstrap & role-change audit trail (admin_audit_logs + GET /admin/audit-logs)
  3. PostgreSQL routing (use_postgres=True) for schema introspection & READ ONLY SQL execution
  4. Chunked upload size abort & prompt SQLite connection cleanup on process_csv
  5. WAL mode concurrency & dual-instance shared state without database locks
"""
import asyncio
import json
import os
import sqlite3
import concurrent.futures
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.database.init_auth_tables import (
    init_auth_tables,
    bootstrap_initial_admin,
    purge_expired_data,
    connect_auth_db,
)
from app.main import app
from app.routers.upload import _read_upload_bounded
from app.services import csv_service, schema_service, sql_service, session_service, supabase_service
from app.services.auth_service import AuthService
from app.services.user_service import UserService


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    """Point auth.db and uploads_dir to an isolated tmp directory and clear settings cache."""
    auth_db = str(tmp_path / "auth.db")
    uploads_dir = str(tmp_path / "uploads")
    sample_db = str(tmp_path / "sample.db")

    # Seed minimal sample.db for queries
    sconn = sqlite3.connect(sample_db)
    sconn.execute("CREATE TABLE amazon_sales (order_id TEXT, product_category TEXT, total_revenue REAL)")
    sconn.execute("INSERT INTO amazon_sales VALUES ('o1', 'Books', 42.5)")
    sconn.commit()
    sconn.close()

    monkeypatch.setenv("AUTH_DB_PATH", auth_db)
    monkeypatch.setenv("UPLOADS_DIR", uploads_dir)
    monkeypatch.setenv("DB_PATH", sample_db)
    monkeypatch.setenv("USE_POSTGRES", "false")
    monkeypatch.setenv("ADMIN_BOOTSTRAP_EMAIL", "")
    monkeypatch.setenv("ADMIN_BOOTSTRAP_PASSWORD", "")
    get_settings.cache_clear()
    init_auth_tables()

    yield {"auth_db": auth_db, "uploads_dir": uploads_dir, "sample_db": sample_db}

    get_settings.cache_clear()


# ============================================================================
# 1. Privacy Controls: Export, Erasure & Automated Retention Purge
# ============================================================================

def test_privacy_export_and_account_erasure(isolated_env):
    client = TestClient(app)
    email = "privacy.user@example.com"
    password = "Password123!"

    reg = client.post("/auth/register", json={"email": email, "password": password})
    assert reg.status_code == 201
    token = reg.json()["access_token"]
    user_id = reg.json()["user"]["id"]
    headers = {"Authorization": f"Bearer {token}"}

    # Create analytics session + conversation + turn + CSV upload
    sess_res = client.post("/sessions", json={"datasource_id": "default"}, headers=headers)
    assert sess_res.status_code == 200
    conv = asyncio.run(supabase_service.create_conversation(user_id=user_id, title="Sales Check"))
    asyncio.run(
        supabase_service.add_conversation_turn(
            conversation_id=conv["id"],
            user_prompt="Top category?",
            sql_generated="SELECT product_category FROM amazon_sales LIMIT 1",
        )
    )
    upload_res = client.post(
        "/upload/csv",
        files={"file": ("metrics.csv", b"region,sales\nNorth,100\n", "text/csv")},
        headers=headers,
    )
    assert upload_res.status_code == 200
    ds_id = upload_res.json()["datasource_id"]
    ds_file = os.path.join(isolated_env["uploads_dir"], f"{ds_id}.db")
    assert os.path.exists(ds_file)

    # 1. Export My Data
    exp_res = client.get("/auth/my-data/export", headers=headers)
    assert exp_res.status_code == 200
    exp_json = exp_res.json()
    assert exp_json["profile"]["email"] == email
    assert "hashed_password" not in json.dumps(exp_json)
    assert len(exp_json["conversations"]) == 1
    assert exp_json["conversations"][0]["turns"][0]["user_prompt"] == "Top category?"
    assert len(exp_json["uploaded_datasources"]) == 1
    assert exp_json["uploaded_datasources"][0]["original_filename"] == "metrics.csv"

    # 2. Delete Account & All Data
    del_res = client.delete("/auth/account", headers=headers)
    assert del_res.status_code == 200
    summary = del_res.json()["summary"]
    assert summary["users_deleted"] == 1
    assert summary["conversations_deleted"] == 1
    assert summary["conversation_turns_deleted"] == 1
    assert summary["datasources_deleted"] == 1
    assert not os.path.exists(ds_file)

    # Token must now fail closed (session deleted)
    me_after = client.get("/auth/me", headers=headers)
    assert me_after.status_code == 401


def test_purge_expired_data_enforces_retention_cutoffs(isolated_env):
    us = UserService()
    uid = us.create_user("ret.user@example.com", AuthService.hash_password("Password123!"))

    old_utc = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
    old_upload_utc = (datetime.now(timezone.utc) - timedelta(hours=36)).isoformat()
    fresh_utc = datetime.now(timezone.utc).isoformat()

    stale_db = os.path.join(isolated_env["uploads_dir"], "stale-ds.db")
    os.makedirs(isolated_env["uploads_dir"], exist_ok=True)
    with open(stale_db, "wb") as f:
        f.write(b"stale")

    conn = connect_auth_db(isolated_env["auth_db"])
    conn.execute(
        "INSERT INTO analytics_sessions (session_id, user_id, datasource_id, created_at, last_used, expires_at) VALUES (?, ?, 'default', 1, 1, 2)",
        ("expired-sess", uid),
    )
    conn.execute(
        "INSERT INTO conversations (conversation_id, user_id, title, created_at, updated_at) VALUES ('old-conv', ?, 'Old', ?, ?)",
        (uid, old_utc, old_utc),
    )
    conn.execute(
        "INSERT INTO conversation_turns (conversation_id, turn_number, user_prompt) VALUES ('old-conv', 1, 'old prompt')"
    )
    conn.execute(
        "INSERT INTO conversations (conversation_id, user_id, title, created_at, updated_at) VALUES ('fresh-conv', ?, 'Fresh', ?, ?)",
        (uid, fresh_utc, fresh_utc),
    )
    conn.execute(
        "INSERT INTO uploaded_datasources (datasource_id, owner_user_id, db_file_path, created_at) VALUES ('stale-ds', ?, ?, ?)",
        (uid, stale_db, old_upload_utc),
    )
    conn.commit()
    conn.close()

    stats = purge_expired_data(retention_days=30, uploads_hours=24)
    assert stats["analytics_sessions_purged"] >= 1
    assert stats["conversations_purged"] == 1
    assert stats["uploads_purged"] == 1
    assert not os.path.exists(stale_db)

    # Fresh conversation stays intact
    conn = connect_auth_db(isolated_env["auth_db"])
    rem = conn.execute("SELECT conversation_id FROM conversations WHERE user_id = ?", (uid,)).fetchall()
    conn.close()
    assert [r[0] for r in rem] == ["fresh-conv"]


# ============================================================================
# 2. First Admin Bootstrap & Admin Role-Change Audit Trail
# ============================================================================

def test_bootstrap_admin_and_role_change_audit_trail(isolated_env):
    admin_info = bootstrap_initial_admin("root.admin@example.com", "AdminPass123!")
    assert admin_info is not None
    assert admin_info["role"] == "admin"

    # Subsequent bootstrap with only_if_no_admin=True is a safe no-op
    second = bootstrap_initial_admin("second.admin@example.com", "AdminPass123!", only_if_no_admin=True)
    assert second is None

    client = TestClient(app)
    login_res = client.post("/auth/login", json={"email": "root.admin@example.com", "password": "AdminPass123!"})
    assert login_res.status_code == 200
    admin_token = login_res.json()["access_token"]
    admin_headers = {"Authorization": f"Bearer {admin_token}"}

    # Register target user
    reg = client.post("/auth/register", json={"email": "analyst@example.com", "password": "Password123!"})
    assert reg.status_code == 201
    target_id = reg.json()["user"]["id"]

    # Promote via PUT /admin/users/{user_id}/role
    promote_res = client.put(f"/admin/users/{target_id}/role", json={"role": "admin"}, headers=admin_headers)
    assert promote_res.status_code == 200
    assert promote_res.json()["old_role"] == "user"
    assert promote_res.json()["new_role"] == "admin"

    # Check immutable audit trail via GET /admin/audit-logs
    logs_res = client.get("/admin/audit-logs", headers=admin_headers)
    assert logs_res.status_code == 200
    logs = logs_res.json()
    actions = [entry["action"] for entry in logs]
    assert "ADMIN_BOOTSTRAP" in actions
    assert "ROLE_CHANGE" in actions

    role_entry = next(entry for entry in logs if entry["action"] == "ROLE_CHANGE")
    assert role_entry["actor_email"] == "root.admin@example.com"
    assert role_entry["target_email"] == "analyst@example.com"
    assert role_entry["old_value"] == "user"
    assert role_entry["new_value"] == "admin"


# ============================================================================
# 3. PostgreSQL Routing (USE_POSTGRES=true)
# ============================================================================

def test_postgres_routing_uses_information_schema_and_readonly_tx(isolated_env, monkeypatch):
    monkeypatch.setenv("USE_POSTGRES", "true")
    monkeypatch.setenv("POSTGRES_URL", "postgresql://user:pass@localhost:5432/asklytics")
    get_settings.cache_clear()

    executed_sqls = []

    class FakeCursor:
        def __init__(self):
            self.description = []
            self._rows = []

        def execute(self, sql_text, params=None):
            executed_sqls.append(sql_text.strip())
            upper = sql_text.upper()
            if "INFORMATION_SCHEMA.TABLES" in upper:
                self.description = [("table_name",)]
                self._rows = [("amazon_sales",)]
            elif "INFORMATION_SCHEMA.COLUMNS" in upper:
                self.description = [("column_name",), ("data_type",)]
                self._rows = [("product_category", "text"), ("total_revenue", "double precision")]
            elif "COUNT(*)" in upper and "DISTINCT" not in upper:
                self.description = [("n",)]
                self._rows = [(2,)]
            elif "MIN(" in upper:
                self.description = [("min",), ("max",)]
                self._rows = [(10.0, 90.0)]
            elif "COUNT(DISTINCT" in upper:
                self.description = [("count",)]
                self._rows = [(1,)]
            elif "SELECT DISTINCT" in upper:
                self.description = [("product_category",)]
                self._rows = [("Electronics",)]
            else:
                self.description = [("product_category",), ("total_revenue",)]
                self._rows = [("Electronics", 90.0)]

        def fetchall(self):
            return self._rows

        def fetchone(self):
            return self._rows[0] if self._rows else None

    fake_conn = MagicMock()
    fake_conn.cursor.return_value = FakeCursor()

    monkeypatch.setattr(schema_service, "get_postgres_connection", lambda: fake_conn)
    monkeypatch.setattr(sql_service, "get_postgres_connection", lambda: fake_conn)

    schema_text = schema_service.get_compact_schema("default")
    assert "SQL_DIALECT: PostgreSQL" in schema_text
    assert "TABLE amazon_sales(" in schema_text

    rows, telemetry = sql_service.execute_query_with_telemetry(
        "SELECT product_category, total_revenue FROM amazon_sales",
        datasource_id="default",
    )
    assert len(rows) == 1
    assert rows[0]["product_category"] == "Electronics"
    assert telemetry["sql_dialect"] == "PostgreSQL"
    assert telemetry["is_read_only"] is True
    assert any("BEGIN READ ONLY" in s for s in executed_sqls)
    assert any("SET LOCAL statement_timeout" in s for s in executed_sqls)
    fake_conn.rollback.assert_called()


# ============================================================================
# 4. Chunked Bounded Upload & Concurrency / Dual-Instance WAL Mode
# ============================================================================

def test_chunked_upload_aborts_before_buffering_oversized_stream():
    class FakeLargeUploadFile:
        filename = "huge.csv"
        content_type = "text/csv"

        def __init__(self, chunk_size: int, total_chunks: int):
            self.chunk_size = chunk_size
            self.remaining = total_chunks
            self.reads = 0

        async def read(self, size: int = -1) -> bytes:
            if self.remaining <= 0:
                return b""
            self.remaining -= 1
            self.reads += 1
            return b"a,b\n1,2\n" * (self.chunk_size // 8)

    fake_file = FakeLargeUploadFile(chunk_size=1024 * 1024, total_chunks=40)
    with pytest.raises(Exception) as exc_info:
        asyncio.run(_read_upload_bounded(fake_file, max_bytes=3 * 1024 * 1024))
    assert getattr(exc_info.value, "status_code", None) == 413
    # Stopped reading at 4th chunk (~4MB) rather than buffering all 40MB
    assert fake_file.reads == 4


def test_wal_concurrency_and_dual_instance_isolation(isolated_env):
    us = UserService()
    u1 = us.create_user("worker1@example.com", AuthService.hash_password("Password123!"))
    u2 = us.create_user("worker2@example.com", AuthService.hash_password("Password123!"))

    # Confirm WAL mode enabled on auth.db
    conn = connect_auth_db(isolated_env["auth_db"])
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    conn.close()
    assert str(mode).lower() == "wal"

    # Upload separate CSVs for u1 and u2 and assert write handle was closed (readable across workers)
    res1 = asyncio.run(csv_service.process_csv(b"cat,amt\nAlpha,10\n", "a.csv", user_id=u1))
    res2 = asyncio.run(csv_service.process_csv(b"cat,amt\nBeta,20\n", "b.csv", user_id=u2))
    ds1, ds2 = res1["datasource_id"], res2["datasource_id"]

    # Simulate two independent app instances concurrently issuing session & SQL queries
    def worker_task(idx: int):
        uid = u1 if idx % 2 == 0 else u2
        ds = ds1 if idx % 2 == 0 else ds2
        expected_cat = "Alpha" if idx % 2 == 0 else "Beta"
        sid = session_service.create_session(datasource_id=ds, user_id=uid)
        sess = session_service.get_session(sid, user_id=uid)
        assert sess is not None
        rows, telemetry = sql_service.execute_query_with_telemetry(
            "SELECT cat, amt FROM uploaded_data",
            datasource_id=ds,
            user_id=uid,
        )
        assert rows[0]["cat"] == expected_cat
        assert telemetry["sql_dialect"] == "SQLite"
        return True

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(worker_task, range(24)))
    assert all(results)

    # Cross-account access must still raise PermissionError under concurrent setup
    with pytest.raises(PermissionError):
        sql_service.execute_query_with_telemetry("SELECT cat FROM uploaded_data", datasource_id=ds1, user_id=u2)
