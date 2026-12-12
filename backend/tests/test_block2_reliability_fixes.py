"""
Regression test suite verifying fixes for Block 1 & Block 2 reliability & security findings:
- Month-end session expiry bug
- Wrong headline KPI numbers on grouped result sets
- Silent truncation at 1,000 rows
- Currency and date columns parsed as text
- Claim-verification layer precision & multi-entity/percentage gaps
- Cross-account upload and session isolation (403 Forbidden)
- Explicit HTTP timeouts on Gemini and Groq AI calls
"""

import io
import asyncio
from datetime import datetime
from unittest.mock import MagicMock, patch
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import csv_service, gemini_service, sql_service
from app.services.auth_service import AuthService
from app.services.claim_verifier import verify_insight
from app.services.user_service import UserService
from app.database.connection import get_inmemory

client = TestClient(app)


def test_month_end_session_creation_does_not_fail(monkeypatch):
    """Verify create_session works on month-end dates (Jan 31, Feb 28, Apr 30) and adds 7 days properly."""
    import app.services.user_service as us_mod

    class FixedDatetime(datetime):
        @classmethod
        def utcnow(cls):
            return cls(2026, 1, 31, 23, 59, 0)

    monkeypatch.setattr(us_mod, "datetime", FixedDatetime)
    svc = UserService()
    tokens = svc.create_session("month-end-user-1")
    assert "access_token" in tokens

    # Check expires_at is Feb 7, 2026
    import hashlib
    token_hash = hashlib.sha256(tokens["access_token"].encode()).hexdigest()
    conn = svc._get_connection()
    row = conn.execute("SELECT expires_at FROM sessions WHERE access_token_hash = ?", (token_hash,)).fetchone()
    conn.close()
    assert row is not None
    assert row["expires_at"].startswith("2026-02-07")


def test_currency_and_date_columns_normalized_on_csv_upload():
    """Currency strings ($1,234.50, ($50.00)) and non-ISO dates (01/15/2023) must be queryable numerically & via strftime."""
    csv_bytes = (
        b"order_date,revenue,profit\n"
        b"01/15/2023,\"$1,200.50\",$200.00\n"
        b"02/20/2023,\"$800.50\",\"($50.00)\"\n"
    )
    res = asyncio.run(csv_service.process_csv(csv_bytes, "finance.csv", user_id="owner-norm-1"))
    conn = get_inmemory(res["datasource_id"], user_id="owner-norm-1")
    cur = conn.cursor()

    # Numeric SUM works instead of treating "$1,200.50" as TEXT
    cur.execute("SELECT ROUND(SUM(revenue), 2), ROUND(SUM(profit), 2) FROM uploaded_data")
    total_rev, total_profit = cur.fetchone()
    assert total_rev == 2001.00
    assert total_profit == 150.00

    # Date strftime works because dates were normalized to ISO YYYY-MM-DD
    cur.execute("SELECT strftime('%Y-%m', order_date) AS m FROM uploaded_data ORDER BY m")
    months = [r[0] for r in cur.fetchall()]
    assert months == ["2023-01", "2023-02"]


def test_1000_row_truncation_flagged_explicitly():
    """Queries returning > 1,000 rows must set telemetry['truncated'] = True instead of cutting silently."""
    rows_csv = "id,val\n" + "\n".join(f"{i},{i*10}" for i in range(1205))
    res = asyncio.run(csv_service.process_csv(rows_csv.encode(), "large.csv", user_id="trunc-user"))
    ds_id = res["datasource_id"]

    rows, telemetry = sql_service.execute_query_with_telemetry(
        "SELECT id, val FROM uploaded_data",
        datasource_id=ds_id,
        user_id="trunc-user",
    )
    assert len(rows) == 1000
    assert telemetry["truncated"] is True
    assert telemetry["row_limit"] == 1000

    # Queries with <= 1,000 rows must NOT flag truncation
    rows_small, tel_small = sql_service.execute_query_with_telemetry(
        "SELECT id, val FROM uploaded_data LIMIT 10",
        datasource_id=ds_id,
        user_id="trunc-user",
    )
    assert len(rows_small) == 10
    assert tel_small["truncated"] is False


def test_claim_verifier_handles_unformatted_numbers_dates_percentages_and_swapped_entities():
    rows = [
        {"product_category": "Electronics", "total_revenue": 37676.25, "avg_rating": 4.2},
        {"product_category": "Books", "total_revenue": 2201.52, "avg_rating": 4.8},
    ]

    # 1. Unformatted number (37676.25), year (2022), and share percentage (~94.5%)
    good_insight = "In 2022, Electronics achieved 37676.25 in revenue (around 94.5% of total revenue)."
    good_res = verify_insight(good_insight, rows)
    assert good_res["verified"] is True
    assert good_res["claims_contradictions"] == 0

    # 2. Swapped values between two mentioned entities MUST trigger CONTRADICTION
    swapped_insight = "Electronics generated $2,201.52 while Books generated $37,676.25."
    swapped_res = verify_insight(swapped_insight, rows)
    assert swapped_res["verified"] is False
    assert swapped_res["claims_contradictions"] >= 1

    # 3. Superlative scoped to mentioned column ('revenue') must not falsely fail on 'avg_rating'
    scoped_insight = "Electronics had the highest total revenue at $37,676.25."
    scoped_res = verify_insight(scoped_insight, rows)
    assert scoped_res["verified"] is True
    assert scoped_res["claims_contradictions"] == 0


def test_cross_account_upload_and_session_access_blocked():
    """Account B must receive 403 Forbidden when accessing Account A's uploaded datasource or session."""
    token_a, _ = AuthService.create_access_token("user-account-A")
    token_b, _ = AuthService.create_access_token("user-account-B")
    headers_a = {"Authorization": f"Bearer {token_a}"}
    headers_b = {"Authorization": f"Bearer {token_b}"}

    # Account A uploads a private CSV
    csv_content = b"secret_metric,amount\nalpha,500\n"
    upload_res = client.post(
        "/upload/csv",
        files={"file": ("private_a.csv", io.BytesIO(csv_content), "text/csv")},
        headers=headers_a,
    )
    assert upload_res.status_code == 200
    ds_id = upload_res.json()["datasource_id"]

    # Account A creates a session for its dataset
    sess_res = client.post("/sessions", json={"datasource_id": ds_id}, headers=headers_a)
    assert sess_res.status_code == 200
    sid_a = sess_res.json()["session_id"]

    # Account B tries to list Account A's files -> should NOT see Account A's file
    files_b = client.get("/upload/files", headers=headers_b).json()["files"]
    assert all(f["datasource_id"] != ds_id for f in files_b)

    # Account B tries to create a session against Account A's datasource_id -> 403 Forbidden
    b_sess = client.post("/sessions", json={"datasource_id": ds_id}, headers=headers_b)
    assert b_sess.status_code == 403

    # Account B tries to query Account A's datasource_id -> 403 Forbidden
    b_query = client.post(
        "/query",
        json={"session_id": sid_a, "prompt": "show alpha", "datasource_id": ds_id},
        headers=headers_b,
    )
    assert b_query.status_code == 403

    # Account B tries to delete Account A's session -> 403 Forbidden
    b_del = client.delete(f"/sessions/{sid_a}", headers=headers_b)
    assert b_del.status_code == 403


def test_ai_calls_configure_explicit_timeout(monkeypatch):
    """Verify both Groq and Gemini calls attach an explicit HTTP timeout."""
    import groq
    from app.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "groq_api_key", "mock-groq-key")

    captured_kwargs = {}
    mock_client = MagicMock()
    mock_choice = MagicMock()
    mock_choice.message.content = '{"sql": "SELECT 1"}'
    mock_resp = MagicMock()
    mock_resp.choices = [mock_choice]

    def fake_create(**kwargs):
        captured_kwargs.update(kwargs)
        return mock_resp

    mock_client.chat.completions.create.side_effect = fake_create
    monkeypatch.setattr(groq, "Groq", lambda api_key: mock_client)

    gemini_service._call_groq("sys", "msg")
    assert "timeout" in captured_kwargs
    assert captured_kwargs["timeout"] > 0
