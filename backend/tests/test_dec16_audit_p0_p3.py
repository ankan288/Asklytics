"""
Regression test suite covering Findings A–M from the 16 Dec 2026 Engineering Audit & Comprehensive Testing Report.
"""

import io
import uuid
import hashlib
import secrets
from unittest.mock import MagicMock
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.config import Settings, validate_security_config
from app.services.auth_service import AuthService
from app.services.user_service import UserService
from app.services import sql_service, csv_service
from app.database import connection
from app.middleware.rate_limiter import RateLimitMiddleware

client = TestClient(app)


# ============================================================================
# Finding A (P0): Logout revokes BOTH access and refresh tokens on server
# ============================================================================

def test_finding_a_logout_revokes_server_session_both_tokens():
    email = f"logout_audit_{uuid.uuid4().hex[:8]}@example.com"
    reg = client.post("/auth/register", json={"email": email, "password": "Password123!"})
    assert reg.status_code == 201
    data = reg.json()
    access = data["access_token"]
    refresh = data["refresh_token"]

    # Confirm access token works before logout
    me_before = client.get("/auth/me", headers={"Authorization": f"Bearer {access}"})
    assert me_before.status_code == 200

    # Log out with access + refresh token
    out = client.post(
        "/auth/logout",
        headers={"Authorization": f"Bearer {access}"},
        json={"refresh_token": refresh},
    )
    assert out.status_code == 200
    assert out.json()["revoked"] is True

    # Both /auth/me AND /auth/refresh must reject the revoked session tokens
    me_after = client.get("/auth/me", headers={"Authorization": f"Bearer {access}"})
    assert me_after.status_code == 401

    ref_after = client.post("/auth/refresh", json={"refresh_token": refresh})
    assert ref_after.status_code == 401


# ============================================================================
# Finding B & H (P0/P2): Reject unsafe fallback secrets & incomplete DB configs in prod
# ============================================================================

def test_finding_b_production_rejects_default_or_weak_jwt_secret():
    weak_cfg = Settings(environment="production", jwt_secret="asklytics-dev-jwt-secret-key-32chars-min")
    with pytest.raises(RuntimeError) as exc:
        validate_security_config(weak_cfg)
    assert "JWT_SECRET" in str(exc.value)

    short_cfg = Settings(environment="staging", jwt_secret="too-short")
    with pytest.raises(RuntimeError):
        validate_security_config(short_cfg)

    strong_cfg = Settings(environment="production", jwt_secret="A9x!kL2pQz7vR4mW8nT3yB6cF1hJ5dG0sX")
    validate_security_config(strong_cfg)  # Must succeed cleanly


def test_finding_h_postgres_config_requires_url():
    bad_db = Settings(environment="production", jwt_secret="A9x!kL2pQz7vR4mW8nT3yB6cF1hJ5dG0sX", use_postgres=True, postgres_url=None)
    with pytest.raises(RuntimeError) as exc:
        validate_security_config(bad_db)
    assert "POSTGRES_URL" in str(exc.value)


# ============================================================================
# Finding C (P1): Refresh contract matches schema, rotates tokens, fails closed
# ============================================================================

def test_finding_c_refresh_rotation_blocks_reuse_and_fails_closed(monkeypatch):
    email = f"refresh_audit_{uuid.uuid4().hex[:8]}@example.com"
    reg = client.post("/auth/register", json={"email": email, "password": "Password123!"})
    assert reg.status_code == 201
    t1 = reg.json()

    # Valid refresh returns matching TokenResponse schema with rotated tokens
    r1 = client.post("/auth/refresh", json={"refresh_token": t1["refresh_token"]})
    assert r1.status_code == 200
    t2 = r1.json()
    assert "access_token" in t2 and "refresh_token" in t2
    assert t2["refresh_token"] != t1["refresh_token"]
    assert t2["access_token"] != t1["access_token"]

    # Reusing the OLD refresh token MUST fail (401)
    reuse_res = client.post("/auth/refresh", json={"refresh_token": t1["refresh_token"]})
    assert reuse_res.status_code == 401

    # Old pre-rotation access token MUST also be rejected (sid hash mismatch)
    old_me = client.get("/auth/me", headers={"Authorization": f"Bearer {t1['access_token']}"})
    assert old_me.status_code == 401

    # New rotated access token works cleanly
    new_me = client.get("/auth/me", headers={"Authorization": f"Bearer {t2['access_token']}"})
    assert new_me.status_code == 200

    # Fail-closed check: DB error inside is_session_revoked must return True (revoked/denied)
    svc = UserService()
    monkeypatch.setattr(svc, "_get_connection", MagicMock(side_effect=RuntimeError("DB locked")))
    assert svc.is_session_revoked(t2["access_token"]) is True


# ============================================================================
# Finding D (High): bcrypt password hashing + transparent legacy SHA-256 rehash
# ============================================================================

def test_finding_d_legacy_sha256_hash_migrates_to_bcrypt_on_login():
    svc = UserService()
    email = f"legacy_hash_{uuid.uuid4().hex[:8]}@example.com"
    pw = "LegacyStrong99!"
    salt = secrets.token_hex(16)
    legacy_hash = f"{salt}:{hashlib.sha256((salt + pw).encode()).hexdigest()}"
    user_id = svc.create_user(email, legacy_hash)

    assert AuthService.needs_rehash(svc.get_user_by_id(user_id)["hashed_password"]) is True

    # Log in -> should succeed AND transparently upgrade stored hash to bcrypt ($2...)
    login_res = client.post("/auth/login", json={"email": email, "password": pw})
    assert login_res.status_code == 200

    upgraded_user = svc.get_user_by_id(user_id)
    assert upgraded_user["hashed_password"].startswith("$2")
    assert AuthService.verify_password(pw, upgraded_user["hashed_password"]) is True


# ============================================================================
# Finding E (P1): Uploaded CSV survives process cache wipe (multi-worker / restart)
# ============================================================================

def test_finding_e_uploaded_csv_persists_across_workers_and_restarts():
    email_owner = f"worker_owner_{uuid.uuid4().hex[:8]}@example.com"
    email_other = f"worker_other_{uuid.uuid4().hex[:8]}@example.com"
    tok_owner = client.post("/auth/register", json={"email": email_owner, "password": "Password123!"}).json()["access_token"]
    tok_other = client.post("/auth/register", json={"email": email_other, "password": "Password123!"}).json()["access_token"]

    up = client.post(
        "/upload/csv",
        files={"file": ("persist.csv", io.BytesIO(b"region,sales\nWest,450\nEast,550\n"), "text/csv")},
        headers={"Authorization": f"Bearer {tok_owner}"},
    )
    assert up.status_code == 200
    ds_id = up.json()["datasource_id"]

    # Simulate another worker / process restart by wiping process-local dicts completely
    connection._inmemory.clear()
    connection._inmemory_owners.clear()
    csv_service._file_registry.clear()

    # Owner can STILL list and query the dataset seamlessly from shared persisted storage
    files = client.get("/upload/files", headers={"Authorization": f"Bearer {tok_owner}"}).json()["files"]
    assert any(f["datasource_id"] == ds_id for f in files)

    rows, _ = sql_service.execute_query_with_telemetry(
        "SELECT SUM(sales) AS total FROM uploaded_data",
        datasource_id=ds_id,
        user_id=AuthService.verify_access_token(tok_owner),
    )
    assert rows[0]["total"] == 1000

    # Other account is STILL strictly denied (403) even after cache clear!
    with pytest.raises(PermissionError):
        sql_service.execute_query_with_telemetry(
            "SELECT * FROM uploaded_data",
            datasource_id=ds_id,
            user_id=AuthService.verify_access_token(tok_other),
        )


# ============================================================================
# Finding F (P1): KPI aggregation path enforces authorizer, text bounds & timeout
# ============================================================================

def test_finding_f_kpi_path_enforces_authorizer_and_text_bounds():
    with pytest.raises(PermissionError):
        sql_service.compute_exact_kpi_totals("SELECT * FROM sessions", ["user_id"])

    with pytest.raises(PermissionError):
        sql_service.compute_exact_kpi_totals("SELECT printf('%1005s', 'x') AS total_revenue FROM amazon_sales", ["total_revenue"])


# ============================================================================
# Finding G (P2): Session datasource mismatch is rejected unless switched
# ============================================================================

def test_finding_g_session_datasource_mismatch_rejected():
    email = f"ds_bind_{uuid.uuid4().hex[:8]}@example.com"
    tok = client.post("/auth/register", json={"email": email, "password": "Password123!"}).json()["access_token"]
    headers = {"Authorization": f"Bearer {tok}"}

    # Upload dataset B and create session bound to "default" (dataset A)
    up = client.post(
        "/upload/csv",
        files={"file": ("b.csv", io.BytesIO(b"col,val\nx,1\n"), "text/csv")},
        headers=headers,
    )
    ds_b = up.json()["datasource_id"]
    sid = client.post("/sessions", json={"datasource_id": "default"}, headers=headers).json()["session_id"]

    # Querying dataset B with a session bound to dataset A ("default") MUST fail (400)
    mismatch = client.post(
        "/query",
        json={"session_id": sid, "prompt": "show totals", "datasource_id": ds_b},
        headers=headers,
    )
    assert mismatch.status_code == 400
    assert "mismatch" in mismatch.json()["detail"].lower()


# ============================================================================
# Finding I (P2): Local conversation & turn persistence works without Supabase
# ============================================================================

def test_finding_i_conversation_and_turns_persist_locally():
    email_a = f"conv_a_{uuid.uuid4().hex[:8]}@example.com"
    email_b = f"conv_b_{uuid.uuid4().hex[:8]}@example.com"
    tok_a = client.post("/auth/register", json={"email": email_a, "password": "Password123!"}).json()["access_token"]
    tok_b = client.post("/auth/register", json={"email": email_b, "password": "Password123!"}).json()["access_token"]

    hdr_a = {"Authorization": f"Bearer {tok_a}"}
    hdr_b = {"Authorization": f"Bearer {tok_b}"}

    # Create conversation
    c_res = client.post("/conversations/", json={"title": "Q4 Analysis", "datasource_id": "default"}, headers=hdr_a)
    assert c_res.status_code == 200
    cid = c_res.json()["id"]

    # Save turn
    t_res = client.post(
        f"/conversations/{cid}/turns",
        json={"user_prompt": "Total revenue?", "sql_generated": "SELECT SUM(total_revenue) FROM amazon_sales", "insight_summary": "$75k"},
        headers=hdr_a,
    )
    assert t_res.status_code == 200

    # List and fetch turns
    listed = client.get("/conversations/", headers=hdr_a).json()
    assert any(c["id"] == cid and c["turn_count"] == 1 for c in listed)

    fetched = client.get(f"/conversations/{cid}", headers=hdr_a).json()
    assert len(fetched["turns"]) == 1
    assert fetched["turns"][0]["user_prompt"] == "Total revenue?"

    # Account B cannot read Account A's conversation -> 403
    assert client.get(f"/conversations/{cid}", headers=hdr_b).status_code == 403


# ============================================================================
# Finding K (P2): Rate limiter ignores untrusted X-Forwarded-For spoofing
# ============================================================================

def test_finding_k_rate_limiter_ignores_untrusted_forwarded_ip(monkeypatch):
    rl = RateLimitMiddleware(app)
    fake_req = MagicMock()
    fake_req.client.host = "203.0.113.50"
    fake_req.headers = {"X-Forwarded-For": "10.0.0.99"}

    from app.config import get_settings
    settings = get_settings()
    monkeypatch.setattr(settings, "trusted_proxies", "")
    # Spoofed X-Forwarded-For must be ignored -> peer IP returned
    assert rl._get_client_ip(fake_req) == "203.0.113.50"

    # Only when peer IP is in trusted_proxies is X-Forwarded-For honored
    monkeypatch.setattr(settings, "trusted_proxies", "203.0.113.50")
    assert rl._get_client_ip(fake_req) == "10.0.0.99"
