"""SQL execution and security engine — AST-parsed, whitelisted, text-bounded, read-only connection, authorizer & timeout guarded."""

import os
import re
import time
import sqlite3
import logging
from typing import Any, Dict, List, Tuple, Set, Optional
import sqlglot
from sqlglot import exp
from app.database.connection import (
    get_file_connection,
    get_inmemory,
    open_datasource_connection,
    assert_datasource_access,
    get_postgres_connection,
)
from app.config import get_settings

logger = logging.getLogger(__name__)

# Maximum allowable rows returned from a single conversational preview query
MAX_ROW_LIMIT = 1000
MAX_EXPORT_LIMIT = 50000

# Execution timeout in seconds
MAX_EXECUTION_TIMEOUT_SECONDS = 5.0

# Strict safety ceilings for SQL text functions to prevent memory/CPU exhaustion
MAX_SQL_TEXT_OUTPUT_BYTES = 16_384
MAX_PRINTF_WIDTH = 1_000
MAX_REPLACE_NESTING = 1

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

# Prohibited SQLite functions (DoS vectors, code execution, unbounded text/blob generators)
_FORBIDDEN_FUNCTIONS = {
    "load_extension",
    "randomblob",
    "zeroblob",
    "edit",
    "fts3_tokenizer",
    "eval",
    "char",
    "pg_sleep",
    "pg_read_file",
    "pg_read_binary_file",
    "pg_ls_dir",
    "pg_stat_file",
    "dblink",
    "lo_import",
    "lo_export",
}

# Strict allow-list for default analytics datasource
DEFAULT_ANALYTICS_TABLES: Set[str] = {"amazon_sales"}

# Explicit deny-list of sensitive system, identity, and application tables
DENIED_TABLES: Set[str] = {
    "users",
    "sessions",
    "analytics_sessions",
    "admin_audit_logs",
    "uploaded_datasources",
    "rate_limits",
    "conversations",
    "conversation_turns",
    "sqlite_sequence",
    "sqlite_stat1",
}

_PRINTF_SPEC_RE = re.compile(r"%[-+ #0]*(\d+|\*)?(?:\.(\d+|\*))?[a-zA-Z]")


def _is_postgres_default(datasource_id: str) -> bool:
    """Return True when queries against the default datasource must route to PostgreSQL."""
    return datasource_id == "default" and bool(get_settings().use_postgres)


def get_schema_metadata(datasource_id: str = "default", user_id: Optional[str] = None) -> Tuple[List[str], Dict[str, Set[str]]]:
    """
    Retrieves allowed tables and their respective column names (PostgreSQL or SQLite).
    Enforces datasource ownership when user_id is supplied.
    """
    allowed_tables = []
    columns_by_table: Dict[str, Set[str]] = {}

    if _is_postgres_default(datasource_id):
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
                """
            )
            raw_tables = [r[0] for r in cur.fetchall()]
            tables = [
                t for t in raw_tables
                if t.lower() in DEFAULT_ANALYTICS_TABLES and t.lower() not in DENIED_TABLES
            ]
            allowed_tables = [t.lower() for t in tables]
            for t in tables:
                cur.execute(
                    """
                    SELECT column_name
                    FROM information_schema.columns
                    WHERE table_schema = 'public' AND table_name = %s
                    """,
                    (t,),
                )
                columns_by_table[t.lower()] = {r[0].lower() for r in cur.fetchall()}
            return allowed_tables, columns_by_table
        finally:
            conn.close()

    if datasource_id == "default":
        db_path = get_settings().db_path
        if not os.path.exists(db_path):
            return ["amazon_sales"], {"amazon_sales": set()}
        conn = sqlite3.connect(db_path)
        should_close = True
    else:
        conn, should_close = open_datasource_connection(datasource_id, user_id=user_id)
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
        if should_close:
            conn.close()

    return allowed_tables, columns_by_table


def get_allowed_tables(datasource_id: str = "default", user_id: Optional[str] = None) -> List[str]:
    """Retrieves whitelisted tables for the active datasource."""
    tables, _ = get_schema_metadata(datasource_id, user_id=user_id)
    return tables


def _get_func_name(func: exp.Expression) -> str:
    if isinstance(func, exp.Anonymous):
        return (func.name or func.key or "").lower()
    if hasattr(func, "sql_name"):
        try:
            sn = func.sql_name()
            if sn:
                return sn.lower()
        except Exception:
            pass
    return (func.key or "").lower()


def _validate_text_function_bounds(parsed: exp.Expression) -> None:
    """Reject unbounded SQL text functions (printf/format widths > 1000, dynamic '*', nested replace bombs)."""
    for func in parsed.find_all((exp.Func, exp.Anonymous)):
        fname = _get_func_name(func)

        if fname in _FORBIDDEN_FUNCTIONS:
            raise PermissionError(f"Security Alert: Execution of function '{fname}' is forbidden.")

        # Validate printf / format specifiers
        if fname in ("printf", "format"):
            args = list(func.args.get("expressions") or [])
            if not args and hasattr(func, "this") and func.this is not None:
                args = [func.this]
            if not args:
                raise PermissionError(f"Security Alert: Bounded format literal required for '{fname}'.")
            fmt_arg = args[0]
            if not isinstance(fmt_arg, exp.Literal) or not fmt_arg.is_string:
                raise PermissionError(f"Security Alert: '{fname}' requires a static string format literal.")
            fmt_str = fmt_arg.name
            for match in _PRINTF_SPEC_RE.finditer(fmt_str):
                width_s, prec_s = match.group(1), match.group(2)
                if width_s == "*" or prec_s == "*":
                    raise PermissionError(f"Security Alert: Unbounded dynamic width '*' in '{fname}' is forbidden.")
                if width_s and int(width_s) > MAX_PRINTF_WIDTH:
                    raise PermissionError(
                        f"Security Alert: '{fname}' width ({width_s}) exceeds safe bound ({MAX_PRINTF_WIDTH})."
                    )
                if prec_s and int(prec_s) > MAX_PRINTF_WIDTH:
                    raise PermissionError(
                        f"Security Alert: '{fname}' precision ({prec_s}) exceeds safe bound ({MAX_PRINTF_WIDTH})."
                    )

        # Prevent exponential string expansion from nested replace() or replace(group_concat(...))
        if fname == "replace":
            nested_replaces = [
                n for n in func.find_all((exp.Func, exp.Anonymous))
                if n is not func and _get_func_name(n) in ("replace", "group_concat", "groupconcat")
            ]
            if len(nested_replaces) >= MAX_REPLACE_NESTING:
                raise PermissionError(
                    "Security Alert: Nested 'replace' or 'replace(group_concat(...))' is forbidden to prevent unbounded text amplification."
                )


def validate_and_sanitize_sql(
    sql: str,
    datasource_id: str = "default",
    user_id: Optional[str] = None,
    max_limit: int = MAX_ROW_LIMIT,
    offset: int = 0,
) -> Tuple[str, Dict[str, Any]]:
    """
    Parses and sanitizes SQL query using AST parsing via sqlglot.
    Enforces:
    1. SELECT queries only (rejects INSERT, UPDATE, DELETE, DROP, PRAGMA, ATTACH, etc.)
    2. Allows Common Table Expressions (WITH queries)
    3. Whitelists referenced tables and columns against introspected schema
    4. Blocks dangerous and unbounded SQLite text/blob functions
    5. Mandatory LIMIT <= max_limit (1000 for dashboard previews) and optional OFFSET
    """
    sql = sql.strip().rstrip(";")
    if not sql:
        raise ValueError("Empty SQL query provided.")

    dialect = "postgres" if _is_postgres_default(datasource_id) else "sqlite"
    try:
        parsed = sqlglot.parse_one(sql, read=dialect)
    except Exception as e:
        raise ValueError(f"SQL syntax error during AST parsing: {e}")

    if isinstance(parsed, _FORBIDDEN_AST_NODES):
        raise PermissionError(f"Security Alert: Execution of {parsed.key.upper()} statements is forbidden.")

    is_select = isinstance(parsed, exp.Select) or (
        isinstance(parsed, exp.Union) and all(isinstance(s, exp.Select) for s in parsed.find_all(exp.Select))
    )
    if not is_select:
        raise PermissionError("Security Alert: Only SELECT statements are permitted.")

    for forbidden_type in _FORBIDDEN_AST_NODES:
        if list(parsed.find_all(forbidden_type)):
            raise PermissionError(f"Security Alert: Nested {forbidden_type.__name__} detected.")

    _validate_text_function_bounds(parsed)

    # Get allowed schema metadata (owner-checked)
    allowed_tables, columns_by_table = get_schema_metadata(datasource_id, user_id=user_id)

    cte_names = {cte.alias.lower() for cte in parsed.find_all(exp.CTE) if cte.alias}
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

    all_allowed_columns: Set[str] = set()
    for t in (db_tables_accessed or allowed_tables):
        all_allowed_columns.update(columns_by_table.get(t, set()))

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

    limit_node = parsed.args.get("limit")
    limit_was_clamped = False
    effective_limit = max_limit
    if limit_node is None:
        parsed = parsed.limit(max_limit)
        limit_was_clamped = True
    else:
        try:
            current_limit = int(limit_node.expression.this)
            if current_limit > max_limit or current_limit < 1:
                parsed = parsed.limit(max_limit)
                limit_was_clamped = True
            else:
                effective_limit = current_limit
        except Exception:
            parsed = parsed.limit(max_limit)
            limit_was_clamped = True

    if offset and offset > 0:
        parsed = parsed.offset(int(offset))

    dialect = "postgres" if _is_postgres_default(datasource_id) else "sqlite"
    sanitized_sql = parsed.sql(dialect=dialect)

    ast_metadata = {
        "tables": referenced_tables,
        "sql_dialect": "PostgreSQL" if dialect == "postgres" else "SQLite",
        "is_aggregate": bool(list(parsed.find_all(exp.AggFunc))),
        "has_group_by": bool(parsed.args.get("group")),
        "has_order_by": bool(parsed.args.get("order")),
        "has_with_cte": bool(cte_names),
        "limit_applied": effective_limit,
        "limit_was_clamped": limit_was_clamped,
        "offset_applied": int(offset) if offset and offset > 0 else 0,
    }

    return sanitized_sql, ast_metadata


def _install_bounded_text_functions(conn: sqlite3.Connection, error_holder: Dict[str, Optional[str]]) -> None:
    """Install C-runtime SQLite UDF bounds for text-generating functions so oversized outputs abort immediately."""

    def _check_len(s: str, fn_name: str) -> str:
        if len(s) > MAX_SQL_TEXT_OUTPUT_BYTES:
            msg = f"Security Alert: '{fn_name}' output exceeded maximum safe bound ({MAX_SQL_TEXT_OUTPUT_BYTES:,} characters)."
            error_holder["msg"] = msg
            raise ValueError(msg)
        return s

    def _safe_replace(src: Any, old: Any, new: Any) -> Optional[str]:
        if src is None:
            return None
        s_src, s_old, s_new = str(src), str(old or ""), str(new or "")
        if s_old:
            occurrences = s_src.count(s_old)
            est_len = len(s_src) + occurrences * (len(s_new) - len(s_old))
            if est_len > MAX_SQL_TEXT_OUTPUT_BYTES:
                msg = f"Security Alert: 'replace' output would exceed safe bound ({MAX_SQL_TEXT_OUTPUT_BYTES:,} characters)."
                error_holder["msg"] = msg
                raise ValueError(msg)
        return _check_len(s_src.replace(s_old, s_new), "replace")

    class _SafeGroupConcat:
        def __init__(self):
            self.parts: List[str] = []
            self.total_len = 0
            self.sep = ","

        def step(self, val: Any, *extra: Any) -> None:
            if extra and extra[0] is not None:
                self.sep = str(extra[0])
            if val is None:
                return
            s = str(val)
            add_len = len(s) + (len(self.sep) if self.parts else 0)
            if self.total_len + add_len > MAX_SQL_TEXT_OUTPUT_BYTES:
                msg = f"Security Alert: 'group_concat' output exceeded safe bound ({MAX_SQL_TEXT_OUTPUT_BYTES:,} characters)."
                error_holder["msg"] = msg
                raise ValueError(msg)
            self.parts.append(s)
            self.total_len += add_len

        def finalize(self) -> Optional[str]:
            if not self.parts:
                return None
            return self.sep.join(self.parts)

    def _safe_printf(fmt: Any, *args: Any) -> Optional[str]:
        if fmt is None:
            return None
        fmt_str = str(fmt)
        for match in _PRINTF_SPEC_RE.finditer(fmt_str):
            w, p = match.group(1), match.group(2)
            if (w and (w == "*" or int(w) > MAX_PRINTF_WIDTH)) or (p and (p == "*" or int(p) > MAX_PRINTF_WIDTH)):
                msg = f"Security Alert: 'printf' width/precision exceeds safe bound ({MAX_PRINTF_WIDTH})."
                error_holder["msg"] = msg
                raise ValueError(msg)
        # Convert %s/%d/%f formatting conservatively
        arg_idx = 0
        out_parts: List[str] = []
        pos = 0
        for m in re.finditer(r"%%|%[-+ #0]*(\d+)?(?:\.(\d+))?([a-zA-Z])", fmt_str):
            out_parts.append(fmt_str[pos:m.start()])
            pos = m.end()
            token = m.group(0)
            if token == "%%":
                out_parts.append("%")
                continue
            val = args[arg_idx] if arg_idx < len(args) else ""
            arg_idx += 1
            width = int(m.group(1)) if m.group(1) else None
            prec = int(m.group(2)) if m.group(2) else None
            conv = m.group(3)
            if conv in ("d", "i", "u"):
                formatted = str(int(val or 0))
                if width:
                    formatted = formatted.rjust(width, "0" if "0" in token[:3] else " ")
            elif conv in ("f", "F"):
                p_digits = prec if prec is not None else 6
                formatted = f"{float(val or 0):.{p_digits}f}"
                if width:
                    formatted = formatted.rjust(width, " ")
            else:
                s_val = "" if val is None else str(val)
                if prec is not None:
                    s_val = s_val[:prec]
                formatted = s_val.rjust(width, " ") if width else s_val
            out_parts.append(formatted)
        out_parts.append(fmt_str[pos:])
        return _check_len("".join(out_parts), "printf")

    conn.create_function("replace", 3, _safe_replace)
    conn.create_function("printf", -1, _safe_printf)
    conn.create_function("format", -1, _safe_printf)
    conn.create_aggregate("group_concat", -1, _SafeGroupConcat)


def _open_analytics_conn(datasource_id: str, user_id: Optional[str]) -> Tuple[sqlite3.Connection, bool]:
    if datasource_id == "default":
        db_path = os.path.abspath(get_settings().db_path)
        if not os.path.exists(db_path):
            return get_file_connection(db_path), True
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, check_same_thread=False)
            return conn, True
        except Exception as e:
            logger.warning(f"Failed to open URI read-only connection ({e}), using standard connection.")
            return get_file_connection(db_path), True
    conn, should_close = open_datasource_connection(datasource_id, user_id=user_id)
    if conn is None:
        raise ValueError(f"Unknown datasource: {datasource_id}")
    return conn, should_close


def _execute_protected_sql(
    conn: sqlite3.Connection,
    sql_stmt: str,
    datasource_id: str,
    user_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Centralized protected SQLite execution used by ALL query paths (preview, KPI totals, COUNT, export).
    Enforces:
      - Engine-level SQLite Authorizer (SQLITE_DENY on unauthorized/auth tables)
      - 5.0-second execution progress timeout handler
      - Bounded SQL text UDFs (printf/format/replace/group_concat capped at 16KB)
      - Per-cell text byte ceiling check
      - Deterministic cleanup of authorizer and progress handler
    """
    exec_start = time.time()

    def _progress_timeout():
        if time.time() - exec_start > MAX_EXECUTION_TIMEOUT_SECONDS:
            return 1
        return 0

    allowed_tables, _ = get_schema_metadata(datasource_id, user_id=user_id)
    allowed_set = {t.lower() for t in allowed_tables}

    def _authorizer_callback(action, arg1, arg2, dbname, source):
        if action == sqlite3.SQLITE_READ:
            table_name = (arg1 or "").lower()
            if table_name and (table_name not in allowed_set or table_name in DENIED_TABLES):
                logger.error(f"SQLITE_DENY triggered on unauthorized table access: {table_name}")
                return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    udf_error: Dict[str, Optional[str]] = {"msg": None}
    try:
        _install_bounded_text_functions(conn, udf_error)
        conn.set_authorizer(_authorizer_callback)
        conn.set_progress_handler(_progress_timeout, 1000)
        conn.row_factory = sqlite3.Row

        cur = conn.execute(sql_stmt)
        rows = [dict(r) for r in cur.fetchall()]

        for row in rows:
            for val in row.values():
                if isinstance(val, str) and len(val) > MAX_SQL_TEXT_OUTPUT_BYTES:
                    raise PermissionError(
                        f"Security Alert: Query cell text length ({len(val):,}) exceeded safe bound ({MAX_SQL_TEXT_OUTPUT_BYTES:,})."
                    )
        return rows
    except PermissionError:
        raise
    except sqlite3.OperationalError as e:
        if udf_error.get("msg"):
            raise PermissionError(udf_error["msg"])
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


def execute_query(
    sql: str,
    datasource_id: str = "default",
    user_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Legacy wrapper for backwards-compatibility returning only row dictionaries."""
    rows, _ = execute_query_with_telemetry(sql, datasource_id, user_id=user_id)
    return rows


def _execute_postgres_protected_sql(sql_stmt: str) -> List[Dict[str, Any]]:
    """
    Execute validated SQL against PostgreSQL inside a strictly read-only transaction
    with a 5-second statement_timeout and deterministic ROLLBACK cleanup.
    """
    conn = get_postgres_connection()
    try:
        conn.autocommit = False
        cur = conn.cursor()
        cur.execute("BEGIN READ ONLY")
        cur.execute(f"SET LOCAL statement_timeout = '{int(MAX_EXECUTION_TIMEOUT_SECONDS * 1000)}ms'")
        cur.execute(sql_stmt)
        colnames = [d[0] for d in (cur.description or [])]
        rows = [dict(zip(colnames, r)) for r in cur.fetchall()]
        for row in rows:
            for val in row.values():
                if isinstance(val, str) and len(val) > MAX_SQL_TEXT_OUTPUT_BYTES:
                    raise PermissionError(
                        f"Security Alert: Query cell text length ({len(val):,}) exceeded safe bound ({MAX_SQL_TEXT_OUTPUT_BYTES:,})."
                    )
        return rows
    except PermissionError:
        raise
    except Exception as e:
        msg = str(e)
        if "statement timeout" in msg.lower():
            raise TimeoutError(f"Query execution timed out (exceeded {MAX_EXECUTION_TIMEOUT_SECONDS}s limit).")
        raise ValueError(f"PostgreSQL execution error: {msg}")
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()


def execute_query_with_telemetry(
    sql: str,
    datasource_id: str = "default",
    user_id: Optional[str] = None,
    max_limit: int = MAX_ROW_LIMIT,
    offset: int = 0,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    Validates SQL via AST + text bounds, checks datasource ownership, executes on PostgreSQL (when
    USE_POSTGRES=true) or a read-only SQLite connection, and computes exact counts on truncation.
    """
    if user_id is not None:
        assert_datasource_access(datasource_id, user_id)

    is_pg = _is_postgres_default(datasource_id)
    dialect = "postgres" if is_pg else "sqlite"

    sanitized_sql, ast_metadata = validate_and_sanitize_sql(
        sql, datasource_id, user_id=user_id, max_limit=max_limit, offset=offset
    )

    effective_limit = ast_metadata.get("limit_applied", max_limit)
    parsed_for_probe = sqlglot.parse_one(sanitized_sql, read=dialect)
    if effective_limit == max_limit and offset == 0:
        exec_sql = parsed_for_probe.copy().limit(max_limit + 1).sql(dialect=dialect)
    else:
        exec_sql = sanitized_sql

    start_time = time.perf_counter()
    if is_pg:
        raw_rows = _execute_postgres_protected_sql(exec_sql)
        truncated = (offset == 0 and len(raw_rows) > max_limit) or offset > 0
        rows = raw_rows[:max_limit] if len(raw_rows) > max_limit else raw_rows
        total_rows_available = len(rows)
        if truncated:
            base_no_limit = sqlglot.parse_one(sanitized_sql, read=dialect)
            base_no_limit.set("limit", None)
            base_no_limit.set("offset", None)
            count_sql = f"SELECT COUNT(*) AS cnt FROM ({base_no_limit.sql(dialect=dialect)}) AS _cnt_sub"
            cnt_rows = _execute_postgres_protected_sql(count_sql)
            total_rows_available = int(cnt_rows[0]["cnt"]) if cnt_rows else len(rows)
            truncated = total_rows_available > (offset + len(rows)) or offset > 0
        elapsed_ms = round((time.perf_counter() - start_time) * 1000, 2)
        return rows, {
            "sanitized_sql": sanitized_sql,
            "execution_time_ms": elapsed_ms,
            "rows_scanned": len(rows),
            "total_rows_available": total_rows_available,
            "truncated": truncated,
            "row_limit": max_limit,
            "offset": offset,
            "is_read_only": True,
            "sql_dialect": "PostgreSQL",
            "ast_metadata": ast_metadata,
        }

    conn, should_close = _open_analytics_conn(datasource_id, user_id)

    try:
        raw_rows = _execute_protected_sql(conn, exec_sql, datasource_id, user_id=user_id)
        truncated = (offset == 0 and len(raw_rows) > max_limit) or offset > 0
        rows = raw_rows[:max_limit] if len(raw_rows) > max_limit else raw_rows

        total_rows_available = len(rows)
        if truncated:
            base_no_limit = sqlglot.parse_one(sanitized_sql, read="sqlite")
            base_no_limit.set("limit", None)
            base_no_limit.set("offset", None)
            count_sql = f"SELECT COUNT(*) AS cnt FROM ({base_no_limit.sql(dialect='sqlite')}) AS _cnt_sub"
            cnt_rows = _execute_protected_sql(conn, count_sql, datasource_id, user_id=user_id)
            total_rows_available = int(cnt_rows[0]["cnt"]) if cnt_rows else len(rows)
            truncated = total_rows_available > (offset + len(rows)) or offset > 0

        elapsed_ms = round((time.perf_counter() - start_time) * 1000, 2)

        telemetry = {
            "sanitized_sql": sanitized_sql,
            "execution_time_ms": elapsed_ms,
            "rows_scanned": len(rows),
            "total_rows_available": total_rows_available,
            "truncated": truncated,
            "row_limit": max_limit,
            "offset": offset,
            "is_read_only": True,
            "sql_dialect": "SQLite",
            "ast_metadata": ast_metadata,
        }
        return rows, telemetry
    finally:
        if should_close:
            conn.close()


def compute_exact_kpi_totals(
    sql: str,
    kpi_columns: List[str],
    datasource_id: str = "default",
    user_id: Optional[str] = None,
) -> Dict[str, float]:
    """
    Separate preview limits from headline KPI calculations using the exact same
    protected SQLite executor (authorizer, 5.0s progress timeout, bounded text functions).
    """
    if not kpi_columns:
        return {}
    if user_id is not None:
        assert_datasource_access(datasource_id, user_id)

    is_pg = _is_postgres_default(datasource_id)
    dialect = "postgres" if is_pg else "sqlite"

    sanitized_sql, _ = validate_and_sanitize_sql(sql, datasource_id, user_id=user_id)
    base_no_limit = sqlglot.parse_one(sanitized_sql, read=dialect)
    base_no_limit.set("limit", None)
    base_no_limit.set("offset", None)

    safe_cols = [c for c in kpi_columns if re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", c)]
    if not safe_cols:
        return {}

    agg_exprs = ", ".join(f'SUM("{c}") AS "{c}"' for c in safe_cols)
    agg_sql = f"SELECT {agg_exprs} FROM ({base_no_limit.sql(dialect=dialect)}) AS _kpi_sub"

    if is_pg:
        rows = _execute_postgres_protected_sql(agg_sql)
        if not rows:
            return {}
        row = rows[0]
        return {c: round(float(row[c]), 2) for c in safe_cols if row.get(c) is not None}

    conn, should_close = _open_analytics_conn(datasource_id, user_id)
    try:
        rows = _execute_protected_sql(conn, agg_sql, datasource_id, user_id=user_id)
        if not rows:
            return {}
        row = rows[0]
        return {c: round(float(row[c]), 2) for c in safe_cols if row.get(c) is not None}
    finally:
        if should_close:
            conn.close()
