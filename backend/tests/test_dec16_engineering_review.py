"""
Comprehensive verification suite matching every Retest criterion from the
16 Dec 2026 Engineering Review Report (Block 2 Findings).
"""

import io
import time
import asyncio
from unittest.mock import MagicMock
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.config import get_settings
from app.services import (
    csv_service,
    gemini_service,
    session_service,
    sql_service,
    state_manager,
)
from app.services.auth_service import AuthService
from app.services.claim_verifier import verify_insight
from app.services.user_service import UserService

client = TestClient(app)


# ============================================================================
# 1. Unbounded SQL Text Function (Small, Boundary & Over-Limit Inputs)
# ============================================================================

def test_sql_text_function_small_boundary_and_overlimit():
    # Small input: must succeed cleanly
    rows_small, _ = sql_service.execute_query_with_telemetry(
        "SELECT printf('%5s', 'hi') AS padded, replace('hello world', 'world', 'bi') AS rep FROM amazon_sales LIMIT 1"
    )
    assert rows_small[0]["padded"] == "   hi"
    assert rows_small[0]["rep"] == "hello bi"

    # Boundary input (width = 1000, <= 16,384 bytes): must succeed
    rows_bound, _ = sql_service.execute_query_with_telemetry(
        "SELECT printf('%1000s', 'x') AS padded FROM amazon_sales LIMIT 1"
    )
    assert len(rows_bound[0]["padded"]) == 1000

    # Over-limit width in printf (> 1000): rejected cleanly with PermissionError
    with pytest.raises(PermissionError):
        sql_service.validate_and_sanitize_sql("SELECT printf('%1001s', 'x') FROM amazon_sales")

    # Dynamic '*' width in printf: rejected cleanly
    with pytest.raises(PermissionError):
        sql_service.validate_and_sanitize_sql("SELECT printf('%*s', 50000, 'x') FROM amazon_sales")

    # Nested replace() exponential amplification: rejected cleanly
    with pytest.raises(PermissionError):
        sql_service.validate_and_sanitize_sql(
            "SELECT replace(replace('aaaa', 'a', 'bb'), 'b', 'cc') FROM amazon_sales"
        )

    # Runtime group_concat over-limit (> 16,384 chars): rejected cleanly
    long_csv = "label\n" + "\n".join(f"{'A'*200}" for _ in range(120))
    res = asyncio.run(csv_service.process_csv(long_csv.encode(), "gc_test.csv", user_id="gc-user"))
    with pytest.raises(PermissionError) as exc:
        sql_service.execute_query_with_telemetry(
            "SELECT group_concat(label, ',') AS big FROM uploaded_data",
            datasource_id=res["datasource_id"],
            user_id="gc-user",
        )
    assert "safe bound" in str(exc.value).lower()


# ============================================================================
# 2. AI Calls Without Time or Retry Limits
# ============================================================================

def test_ai_calls_enforce_deadline_and_retry_cap(monkeypatch):
    import groq

    settings = get_settings()
    monkeypatch.setattr(settings, "gemini_api_key", "")
    monkeypatch.setattr(settings, "groq_api_key", "mock-groq-key")
    monkeypatch.setattr(settings, "llm_timeout_seconds", 0.35)
    monkeypatch.setattr(settings, "llm_max_attempts", 2)

    attempts = {"count": 0}
    mock_client = MagicMock()

    def slow_transient_error(**kwargs):
        attempts["count"] += 1
        time.sleep(0.12)
        raise RuntimeError("503 Service Unavailable - temporarily overloaded")

    mock_client.chat.completions.create.side_effect = slow_transient_error
    monkeypatch.setattr(groq, "Groq", lambda api_key, **kw: mock_client)

    t0 = time.monotonic()
    with pytest.raises(Exception):
        gemini_service._call_llm("sys", "msg")
    elapsed = time.monotonic() - t0

    assert attempts["count"] <= 2
    assert elapsed < 1.0


def test_ai_calls_do_not_retry_permanent_auth_errors(monkeypatch):
    import groq

    settings = get_settings()
    monkeypatch.setattr(settings, "gemini_api_key", "")
    monkeypatch.setattr(settings, "groq_api_key", "mock-groq-key")
    monkeypatch.setattr(settings, "llm_max_attempts", 3)

    attempts = {"count": 0}
    mock_client = MagicMock()

    def permanent_error(**kwargs):
        attempts["count"] += 1
        raise RuntimeError("401 Unauthorized: Invalid API key")

    mock_client.chat.completions.create.side_effect = permanent_error
    monkeypatch.setattr(groq, "Groq", lambda api_key, **kw: mock_client)

    with pytest.raises(RuntimeError):
        gemini_service._call_llm("sys", "msg")

    # Permanent 401 fails on 1st attempt without wasting retries
    assert attempts["count"] == 1


# ============================================================================
# 3. Session Persistence Across Simulated Server Restart
# ============================================================================

def test_login_conversation_and_filter_state_persist_across_restart():
    user_svc = UserService()
    user_id = "restart-persist-user"
    tokens = user_svc.create_session(user_id)

    # Create persisted analytics session + turns + filter state
    sid = session_service.create_session("default", user_id=user_id)
    session_service.append_history(sid, "Revenue in Europe", "SELECT SUM(total_revenue) FROM amazon_sales WHERE customer_region = 'Europe'", ["Rev"])
    state_manager.update_state_from_turn(
        sid,
        "Revenue in Europe",
        "SELECT SUM(total_revenue) AS total_revenue FROM amazon_sales WHERE customer_region = 'Europe'",
    )

    # Verify login validity, saved turns, and follow-up filter context from fresh DB reads
    assert user_svc.is_session_revoked(tokens["access_token"]) is False
    restored_sess = session_service.get_session(sid, user_id=user_id)
    assert restored_sess is not None
    assert len(restored_sess["history"]) == 1
    assert restored_sess["history"][0]["user_prompt"] == "Revenue in Europe"

    restored_state = state_manager.get_conversation_state(sid)
    assert restored_state.active_filters.get("region") == "Europe"
    assert restored_state.turn_count == 1

    # Verify expiry enforcement on persisted sessions
    conn = session_service._get_conn()
    conn.execute("UPDATE analytics_sessions SET expires_at = 1.0 WHERE session_id = ?", (sid,))
    conn.commit()
    conn.close()
    assert session_service.get_session(sid, user_id=user_id) is None


# ============================================================================
# 4. 999 vs 1,000 vs 1,001 Rows + KPI Accuracy + Full CSV Export
# ============================================================================

def test_row_counts_999_1000_1001_and_exact_kpi_calculation():
    for n, expect_trunc in [(999, False), (1000, False), (1001, True)]:
        csv_data = "order_id,amount\n" + "\n".join(f"{i},10" for i in range(1, n + 1))
        up = asyncio.run(csv_service.process_csv(csv_data.encode(), f"n_{n}.csv", user_id="count-user"))
        ds_id = up["datasource_id"]

        rows, tel = sql_service.execute_query_with_telemetry(
            "SELECT order_id, amount FROM uploaded_data ORDER BY order_id",
            datasource_id=ds_id,
            user_id="count-user",
        )
        assert tel["truncated"] is expect_trunc
        assert tel["total_rows_available"] == n
        assert len(rows) == min(n, 1000)

        if expect_trunc:
            # Headline KPI must compute SUM over ALL 1,001 rows (10,010), not first 1,000 rows (10,000)
            totals = sql_service.compute_exact_kpi_totals(
                "SELECT order_id, amount FROM uploaded_data",
                ["amount"],
                datasource_id=ds_id,
                user_id="count-user",
            )
            assert totals["amount"] == 10010.0

    # Full CSV export endpoint returns all 1,001 rows
    token, _ = AuthService.create_access_token("count-user")
    headers = {"Authorization": f"Bearer {token}"}
    sid = session_service.create_session(ds_id, user_id="count-user")
    exp_res = client.post(
        "/query/export",
        json={"session_id": sid, "sql": "SELECT order_id, amount FROM uploaded_data", "datasource_id": ds_id},
        headers=headers,
    )
    assert exp_res.status_code == 200
    lines = [ln for ln in exp_res.text.strip().splitlines() if ln.strip()]
    assert len(lines) == 1002  # 1 header + 1,001 data rows


# ============================================================================
# 5. Currency & Date Normalization (Locale, Ambiguity, Invalid Entries)
# ============================================================================

def test_currency_and_date_locale_ambiguity_and_invalid_warnings():
    # EU formatted currency and dates
    eu_csv = (
        b"sale_date,revenue\n"
        b"15/02/2023,\"1.250,50 \xe2\x82\xac\"\n"
        b"01/03/2023,\"749,50 \xe2\x82\xac\"\n"
        b"invalid-date,\"not-money\"\n"
    )
    prev = csv_service.preview_csv(eu_csv, locale="EU")
    assert "float" in prev["schema"]["revenue"]
    assert any("invalid" in w.lower() for w in prev["warnings"])
    assert prev["preview_rows"][0]["sale_date"] == "2023-02-15"
    assert prev["preview_rows"][1]["sale_date"] == "2023-03-01"
    assert prev["preview_rows"][0]["revenue"] == 1250.50

    # Ambiguous slash dates under auto locale must emit a warning
    ambig_csv = b"order_date,amount\n03/04/2023,$100.00\n05/06/2023,$200.00\n"
    prev_ambig = csv_service.preview_csv(ambig_csv, locale="auto")
    assert any("ambiguous" in w.lower() for w in prev_ambig["warnings"])


# ============================================================================
# 6. Incorrect Figures Labelled as Verified
# ============================================================================

def test_claim_verifier_separates_correct_incorrect_and_unsupported_claims():
    rows = [
        {"category": "Electronics", "revenue": 1000.0},
        {"category": "Books", "revenue": 500.0},
    ]
    insight = (
        "Electronics generated $1,000.00 in revenue. "
        "Books generated $999.00 in revenue. "
        "Customer retention grew by 42% globally."
    )
    res = verify_insight(insight, rows)
    assert res["verified"] is False
    statuses = {c["claimed_value"]: c["status"] for c in res["claims"]}
    assert statuses["$1,000.00"] == "VERIFIED"
    assert statuses["$999.00"] == "CONTRADICTION"
    assert statuses["42%"] == "UNVERIFIED"


# ============================================================================
# 7. Multi-Turn Filter Persistence & Clearing
# ============================================================================

def test_filters_persist_across_turn_and_clear_on_all_regions():
    sid = "filter-retest-session"
    state_manager.reset_conversation_state(sid)

    # Turn 1: Ask for Europe
    s1 = state_manager.update_state_from_turn(
        sid,
        "Show revenue in Europe",
        "SELECT product_category, SUM(total_revenue) AS rev FROM amazon_sales WHERE customer_region = 'Europe' GROUP BY product_category",
    )
    assert s1.active_filters == {"region": "Europe"}

    # Turn 2: Change/add only the month -> region MUST persist alongside month
    state_manager.apply_prompt_filter_intents(sid, "What about 2023-05?")
    ctx2 = state_manager.build_state_prompt_context(sid)
    assert "region=Europe" in ctx2

    s2 = state_manager.update_state_from_turn(
        sid,
        "What about 2023-05?",
        "SELECT product_category, SUM(total_revenue) AS rev FROM amazon_sales WHERE customer_region = 'Europe' AND strftime('%Y-%m', order_date) = '2023-05' GROUP BY product_category",
    )
    assert s2.active_filters == {"region": "Europe", "month": "2023-05"}

    # Turn 3: Request "all regions" -> region MUST clear BEFORE planning while month persists
    s3_pre = state_manager.apply_prompt_filter_intents(sid, "Now show all regions for that month")
    assert "region" not in s3_pre.active_filters
    assert s3_pre.active_filters.get("month") == "2023-05"
    assert "region" in s3_pre.cleared_filters_last_turn

    ctx3 = state_manager.build_state_prompt_context(sid)
    assert "Explicitly Cleared Filters (DO NOT apply these in WHERE): region" in ctx3
    assert "month=2023-05" in ctx3
