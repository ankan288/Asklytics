"""
Automated regression tests proving remediation of Critical Findings FC-3, FC-10, and FC-6
from the Vektrascale Solutions Product Reliability Assessment Report.
"""
import pytest
import sqlite3
import hashlib
from app.config import get_settings
from app.database.init_auth_tables import init_auth_tables
from app.services.schema_service import get_compact_schema
from app.services.sql_service import validate_and_sanitize_sql, execute_query_with_telemetry
from app.services.auth_service import AuthService
from app.services.user_service import UserService


@pytest.fixture(scope="module", autouse=True)
def setup_databases():
    """Ensure databases and tables are initialized and separated."""
    init_auth_tables()


# ============================================================================
# 1. FC-3: Credential Leaks in Planner Schema Context
# ============================================================================

def test_fc3_schema_excludes_authentication_tables():
    """
    FC-3 Regression Test:
    Verify that get_compact_schema() ONLY contains approved analytics tables ('amazon_sales')
    and strictly excludes users, sessions, passwords, tokens, and hashes.
    """
    schema = get_compact_schema("default")

    # Positive check: Analytics table must be present
    assert "TABLE amazon_sales(" in schema
    assert "product_category" in schema

    # Negative check: Authentication, session, and credential data must NEVER appear
    assert "TABLE users(" not in schema
    assert "TABLE sessions(" not in schema
    assert "TABLE conversations(" not in schema
    assert "TABLE conversation_turns(" not in schema
    assert "hashed_password" not in schema
    assert "access_token" not in schema
    assert "refresh_token" not in schema
    assert "@example.com" not in schema


# ============================================================================
# 2. FC-10: SQL Guard and Engine-Level Table Access Control
# ============================================================================

def test_fc10_sql_guard_rejects_sessions_query():
    """
    FC-10 Regression Test:
    Verify that validate_and_sanitize_sql strictly rejects queries targeting the sessions table.
    """
    with pytest.raises(PermissionError) as exc_info:
        validate_and_sanitize_sql("SELECT * FROM sessions", datasource_id="default")
    assert "restricted" in str(exc_info.value).lower() or "not in the allowed" in str(exc_info.value).lower()


def test_fc10_sql_guard_rejects_users_query():
    """
    FC-10 Regression Test:
    Verify that validate_and_sanitize_sql strictly rejects queries targeting the users table.
    """
    with pytest.raises(PermissionError) as exc_info:
        validate_and_sanitize_sql("SELECT email, hashed_password FROM users", datasource_id="default")
    assert "restricted" in str(exc_info.value).lower() or "not in the allowed" in str(exc_info.value).lower()


def test_fc10_authorizer_backstop_blocks_unauthorized_reads():
    """
    FC-10 Engine-Level Defense-in-Depth:
    Even if raw SQL bypassed AST checks, the SQLite authorizer on the execution connection
    must return SQLITE_DENY and abort execution.
    """
    with pytest.raises(PermissionError):
        execute_query_with_telemetry("SELECT * FROM sessions", datasource_id="default")


def test_fc10_analytics_queries_succeed():
    """
    Control Test:
    Legitimate analytics queries on 'amazon_sales' must execute cleanly without restriction.
    """
    sql = "SELECT product_category, SUM(total_revenue) AS rev FROM amazon_sales GROUP BY product_category"
    sanitized, meta = validate_and_sanitize_sql(sql, datasource_id="default")
    assert "amazon_sales" in sanitized
    assert "LIMIT" in sanitized

    rows, telemetry = execute_query_with_telemetry(sql, datasource_id="default")
    assert len(rows) > 0
    assert "rev" in rows[0]
    assert telemetry["is_read_only"] is True


# ============================================================================
# 3. FC-6: Token Type Enforcement, Hashed Storage, and Revocation
# ============================================================================

def test_fc6_refresh_token_rejected_as_access_token():
    """
    FC-6 Regression Test:
    Verify that a refresh token CANNOT be presented or validated as an access token.
    """
    user_id = "test-user-id-fc6"
    tokens = AuthService.create_tokens(user_id)

    # Validating access token as access token must succeed
    assert AuthService.verify_token(tokens["access_token"], token_type="access") == user_id

    # Validating refresh token as access token MUST FAIL (return None)
    assert AuthService.verify_token(tokens["refresh_token"], token_type="access") is None


def test_fc6_sessions_store_token_hashes_not_raw_tokens():
    """
    FC-6 Storage Defense:
    Verify that sessions table in auth.db stores only SHA-256 hashes, not plaintext tokens.
    """
    import uuid
    user_service = UserService()
    user_id = f"test-hash-storage-{uuid.uuid4()}"
    tokens = user_service.create_session(user_id)

    raw_access = tokens["access_token"]
    expected_hash = hashlib.sha256(raw_access.encode()).hexdigest()

    conn = user_service._get_connection()
    cur = conn.cursor()
    cur.execute("SELECT access_token_hash FROM sessions WHERE user_id = ? ORDER BY created_at DESC LIMIT 1", (user_id,))
    row = cur.fetchone()
    conn.close()

    assert row is not None
    # Stored value must match the SHA-256 hash
    assert row["access_token_hash"] == expected_hash
    # Stored value must NOT be the raw bearer token
    assert row["access_token_hash"] != raw_access


def test_fc6_logout_revokes_token():
    """
    FC-6 Revocation Test:
    Verify that revoking a session on logout immediately invalidates the token.
    """
    user_service = UserService()
    user_id = "test-revocation-user"
    tokens = user_service.create_session(user_id)
    access_token = tokens["access_token"]

    # Before logout: session is active
    assert user_service.is_session_revoked(access_token) is False

    # Perform logout revocation
    revoked = user_service.revoke_session(access_token)
    assert revoked is True

    # After logout: session is marked revoked
    assert user_service.is_session_revoked(access_token) is True


# ============================================================================
# 4. Physical Database Separation Test
# ============================================================================

def test_physical_database_separation():
    """
    Defense-in-depth:
    Verify that analytics database (sample.db) does NOT contain users or sessions tables,
    and that auth database (auth.db) does.
    """
    settings = get_settings()

    # Check sample.db
    sample_conn = sqlite3.connect(settings.db_path)
    s_cur = sample_conn.cursor()
    s_cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
    sample_tables = {r[0].lower() for r in s_cur.fetchall()}
    sample_conn.close()

    assert "amazon_sales" in sample_tables
    assert "users" not in sample_tables
    assert "sessions" not in sample_tables

    # Check auth.db
    auth_conn = sqlite3.connect(settings.auth_db_path)
    a_cur = auth_conn.cursor()
    a_cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
    auth_tables = {r[0].lower() for r in a_cur.fetchall()}
    auth_conn.close()

    assert "users" in auth_tables
    assert "sessions" in auth_tables
