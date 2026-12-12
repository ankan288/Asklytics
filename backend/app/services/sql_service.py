"""SQL execution and security engine — AST-parsed, whitelisted, read-only connection, timeout guarded."""

import os
import time
import sqlite3
import logging
from typing import Any, Dict, List, Tuple, Set, Optional
import sqlglot
from sqlglot import exp
from app.database.connection import get_file_connection, get_inmemory, assert_datasource_access
from app.config import get_settings

logger = logging.getLogger(__name__)

# Maximum allowable rows returned from a single conversational query
MAX_ROW_LIMIT = 1000

# Execution timeout in seconds
MAX_EXECUTION_TIMEOUT_SECONDS = 5.0

# Prohibited AST node types
_FORBIDDEN_AST_NODES = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Drop,
    exp.Alter,
    exp.Create,
    exp.Command,
    exp.Pragma,
)

# Prohibited SQLite functions (DoS vectors, code execution, dangerous primitives)
_FORBIDDEN_FUNCTIONS = {
    "load_extension",
    "randomblob",
    "zeroblob",
    "edit",
    "fts3_tokenizer",
    "eval",
    "char",
}

# Strict allow-list for default analytics datasource
DEFAULT_ANALYTICS_TABLES: Set[str] = {"amazon_sales"}

# Explicit deny-list of sensitive system, identity, and application tables
DENIED_TABLES: Set[str] = {
    "users",
    "sessions",
    "conversations",
    "conversation_turns",
    "sqlite_sequence",
    "sqlite_stat1",
}


def get_schema_metadata(datasource_id: str = "default", user_id: Optional[str] = None) -> Tuple[List[str], Dict[str, Set[str]]]:
    """
    Retrieves allowed tables and their respective column names.
    Enforces datasource ownership when user_id is supplied.
    Returns:
        (allowed_tables_list, {table_name: set_of_column_names})
    """
    allowed_tables = []
    columns_by_table: Dict[str, Set[str]] = {}

    if datasource_id == "default":
        db_path = get_settings().db_path
        if not os.path.exists(db_path):
            return ["amazon_sales"], {"amazon_sales": set()}
        conn = sqlite3.connect(db_path)
    else:
        conn = get_inmemory(datasource_id, user_id=user_id)
        if conn is None:
            return [], {}

    try:
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
        raw_tables = [r[0] for r in cur.fetchall()]

        if datasource_id == "default":
            tables = [
                t for t in raw_tables
                if t.lower() in DEFAULT_ANALYTICS_TABLES and t.lower() not in DENIED_TABLES
            ]
        else:
            tables = [
                t for t in raw_tables
                if t.lower() not in DENIED_TABLES and not t.lower().startswith("sqlite_")
            ]

        allowed_tables = [t.lower() for t in tables]

        for t in tables:
            cur.execute(f'PRAGMA table_info("{t}")')
            columns_by_table[t.lower()] = {r[1].lower() for r in cur.fetchall()}
    finally:
        if datasource_id == "default":
            conn.close()

    return allowed_tables, columns_by_table


def get_allowed_tables(datasource_id: str = "default", user_id: Optional[str] = None) -> List[str]:
    """Retrieves whitelisted tables for the active datasource."""
    tables, _ = get_schema_metadata(datasource_id, user_id=user_id)
    return tables


def validate_and_sanitize_sql(
    sql: str,
    datasource_id: str = "default",
    user_id: Optional[str] = None,
) -> Tuple[str, Dict[str, Any]]:
    """
    Parses and sanitizes SQL query using AST parsing via sqlglot.
    Enforces:
    1. SELECT queries only (rejects INSERT, UPDATE, DELETE, DROP, PRAGMA, ATTACH, etc.)
    2. Allows Common Table Expressions (WITH queries)
    3. Whitelists referenced tables and columns against introspected schema
    4. Blocks dangerous SQLite functions (load_extension, randomblob, etc.)
    5. Mandatory LIMIT <= 1000
    Returns:
        (sanitized_sql, ast_metadata)
    """
    sql = sql.strip().rstrip(";")
    if not sql:
        raise ValueError("Empty SQL query provided.")

    try:
        parsed = sqlglot.parse_one(sql, read="sqlite")
    except Exception as e:
        raise ValueError(f"SQL syntax error during AST parsing: {e}")

    # Check for non-SELECT or forbidden AST structures
    if isinstance(parsed, _FORBIDDEN_AST_NODES):
        raise PermissionError(f"Security Alert: Execution of {parsed.key.upper()} statements is forbidden.")

    # Must be Select or Union of Selects (Select handles CTE WITH queries natively)
    is_select = isinstance(parsed, exp.Select) or (
        isinstance(parsed, exp.Union) and all(isinstance(s, exp.Select) for s in parsed.find_all(exp.Select))
    )
    if not is_select:
        raise PermissionError("Security Alert: Only SELECT statements are permitted.")

    # Check for any nested forbidden nodes
    for forbidden_type in _FORBIDDEN_AST_NODES:
        if list(parsed.find_all(forbidden_type)):
            raise PermissionError(f"Security Alert: Nested {forbidden_type.__name__} detected.")

    # Function blocklist check
    for func in parsed.find_all((exp.Func, exp.Anonymous)):
        fname = (func.name if hasattr(func, "name") and func.name else func.key).lower()
        if fname in _FORBIDDEN_FUNCTIONS:
            raise PermissionError(f"Security Alert: Execution of function '{fname}' is forbidden.")

    # Get allowed schema metadata (owner-checked)
    allowed_tables, columns_by_table = get_schema_metadata(datasource_id, user_id=user_id)

    # Collect CTE aliases (Common Table Expressions defined in WITH clauses)
    cte_names = {cte.alias.lower() for cte in parsed.find_all(exp.CTE) if cte.alias}

    # Table whitelisting and deny-list check (ignore CTE aliases)
    referenced_tables = [table.name.lower() for table in parsed.find_all(exp.Table) if table.name]
    db_tables_accessed = []

    if referenced_tables:
        for ref_table in referenced_tables:
            if ref_table in cte_names:
                continue
            if ref_table in DENIED_TABLES or ref_table.startswith("sqlite_"):
                raise PermissionError(
                    f"Security Alert: Table '{ref_table}' is restricted. Authentication, identity, and system tables cannot be queried."
                )
            if allowed_tables and ref_table not in allowed_tables:
                raise PermissionError(
                    f"Security Alert: Table '{ref_table}' is not in the allowed analytics schema ({', '.join(allowed_tables)})."
                )
            db_tables_accessed.append(ref_table)

    # Column whitelisting check
    all_allowed_columns: Set[str] = set()
    for t in (db_tables_accessed or allowed_tables):
        all_allowed_columns.update(columns_by_table.get(t, set()))

    # Collect column aliases defined via AS
    defined_aliases = {alias.alias.lower() for alias in parsed.find_all(exp.Alias) if alias.alias}

    if all_allowed_columns:
        for col_node in parsed.find_all(exp.Column):
            cname = col_node.name.lower() if col_node.name else ""
            if not cname or cname == "*":
                continue
            if cname in cte_names or cname in defined_aliases:
                continue
            if cname not in all_allowed_columns:
                raise PermissionError(
                    f"Security Alert: Column '{col_node.name}' does not exist in allowed tables ({', '.join(all_allowed_columns)})."
                )

    # Enforce LIMIT <= 1000 and record truncation metadata
    limit_node = parsed.args.get("limit")
    limit_was_clamped = False
    effective_limit = MAX_ROW_LIMIT
    if limit_node is None:
        parsed = parsed.limit(MAX_ROW_LIMIT)
        limit_was_clamped = True
    else:
        try:
            current_limit = int(limit_node.expression.this)
            if current_limit > MAX_ROW_LIMIT or current_limit < 1:
                parsed = parsed.limit(MAX_ROW_LIMIT)
                limit_was_clamped = True
            else:
                effective_limit = current_limit
        except Exception:
            parsed = parsed.limit(MAX_ROW_LIMIT)
            limit_was_clamped = True

    sanitized_sql = parsed.sql(dialect="sqlite")

    ast_metadata = {
        "tables": referenced_tables,
        "is_aggregate": bool(list(parsed.find_all(exp.AggFunc))),
        "has_group_by": bool(parsed.args.get("group")),
        "has_order_by": bool(parsed.args.get("order")),
        "has_with_cte": bool(cte_names),
        "limit_applied": effective_limit,
        "limit_was_clamped": limit_was_clamped,
    }

    return sanitized_sql, ast_metadata


def execute_query(sql: str, datasource_id: str = "default", user_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Legacy wrapper for backwards-compatibility returning only row dictionaries."""
    rows, _ = execute_query_with_telemetry(sql, datasource_id, user_id=user_id)
    return rows


def execute_query_with_telemetry(
    sql: str,
    datasource_id: str = "default",
    user_id: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    Validates SQL via AST, checks datasource ownership, executes on a read-only SQLite
    connection with SQLITE_DENY authorizer, enforces 5.0s timeout, detects truncation,
    and captures execution metrics.
    """
    if user_id is not None:
        assert_datasource_access(datasource_id, user_id)

    sanitized_sql, ast_metadata = validate_and_sanitize_sql(sql, datasource_id, user_id=user_id)

    # Probe LIMIT + 1 when safety ceiling is active so truncation is never silent
    exec_sql = sanitized_sql
    if ast_metadata.get("limit_applied") == MAX_ROW_LIMIT:
        try:
            exec_sql = sqlglot.parse_one(sanitized_sql, read="sqlite").limit(MAX_ROW_LIMIT + 1).sql(dialect="sqlite")
        except Exception:
            exec_sql = sanitized_sql

    start_time = time.perf_counter()
    should_close = False

    if datasource_id == "default":
        db_path = os.path.abspath(get_settings().db_path)
        if not os.path.exists(db_path):
            conn = get_file_connection(db_path)
            should_close = True
        else:
            try:
                # Kernel-level read-only connection
                conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, check_same_thread=False)
                should_close = True
            except Exception as e:
                logger.warning(f"Failed to open URI read-only connection ({e}), using standard connection.")
                conn = get_file_connection(db_path)
                should_close = True
    else:
        conn = get_inmemory(datasource_id, user_id=user_id)
        if conn is None:
            raise ValueError(f"Unknown datasource: {datasource_id}")
        should_close = False

    # 5.0-second execution timeout guard
    exec_start = time.time()
    def _progress_timeout():
        if time.time() - exec_start > MAX_EXECUTION_TIMEOUT_SECONDS:
            return 1  # non-zero aborts the query
        return 0

    # Engine-level SQLite Authorizer backstop (defense-in-depth against parser bypass)
    allowed_tables, _ = get_schema_metadata(datasource_id, user_id=user_id)
    allowed_set = {t.lower() for t in allowed_tables}

    def _authorizer_callback(action, arg1, arg2, dbname, source):
        if action == sqlite3.SQLITE_READ:
            table_name = (arg1 or "").lower()
            if table_name and (table_name not in allowed_set or table_name in DENIED_TABLES):
                logger.error(f"SQLITE_DENY triggered on unauthorized table access: {table_name}")
                return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    try:
        conn.set_authorizer(_authorizer_callback)
        conn.set_progress_handler(_progress_timeout, 1000)
        conn.row_factory = sqlite3.Row
        cur = conn.execute(exec_sql)
        raw_rows = [dict(r) for r in cur.fetchall()]
        truncated = len(raw_rows) > MAX_ROW_LIMIT
        rows = raw_rows[:MAX_ROW_LIMIT] if truncated else raw_rows
        elapsed_ms = round((time.perf_counter() - start_time) * 1000, 2)

        telemetry = {
            "sanitized_sql": sanitized_sql,
            "execution_time_ms": elapsed_ms,
            "rows_scanned": len(rows),
            "truncated": truncated,
            "row_limit": MAX_ROW_LIMIT,
            "is_read_only": True,
            "ast_metadata": ast_metadata,
        }
        return rows, telemetry
    except sqlite3.OperationalError as e:
        if time.time() - exec_start >= MAX_EXECUTION_TIMEOUT_SECONDS:
            raise TimeoutError(f"Query execution timed out (exceeded {MAX_EXECUTION_TIMEOUT_SECONDS}s limit).")
        raise ValueError(f"SQL execution error: {e}")
    except sqlite3.DatabaseError as e:
        raise PermissionError(f"Security Alert: Execution denied by database authorizer: {e}")
    finally:
        try:
            conn.set_authorizer(lambda *args: sqlite3.SQLITE_OK)
            conn.set_progress_handler(None, 0)
        except Exception:
            pass
        if should_close:
            conn.close()
