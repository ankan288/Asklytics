"""CSV upload — parse, normalize currency/date types, store in Storage, register as owner-bound in-memory SQLite datasource."""
import sqlite3
import uuid
import io
import re
import logging
from typing import Optional
import pandas as pd
from app.database.connection import register_inmemory, remove_inmemory
from app.services.storage_service import upload_csv_to_storage
from app.config import get_settings

logger = logging.getLogger(__name__)
TABLE_NAME = "uploaded_data"

# Global registry to track file metadata (datasource_id -> file_info)
_file_registry: dict[str, dict] = {}

# Matches currency strings like "$1,234.56", "€99.00", "£1,200", "($450.25)", or comma-grouped numbers "1,234.56"
_CURRENCY_OR_COMMA_RE = re.compile(
    r"^[+-]?\s*(?:\(?\s*[$€£¥₹]\s*[+-]?[0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]+)?\s*\)?|"
    r"\(?\s*[$€£¥₹]\s*[+-]?[0-9]+(?:\.[0-9]+)?\s*\)?|"
    r"[+-]?[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?)$"
)
_PLAIN_NUM_RE = re.compile(r"^[+-]?[0-9]+(?:\.[0-9]+)?$")
_DATE_SEPARATOR_RE = re.compile(r"[-/]|(?:\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b)", re.IGNORECASE)


def _clean_currency_value(val: str) -> Optional[float]:
    """Convert formatted currency/comma string to float, supporting accounting parentheses."""
    s = val.strip()
    if not s:
        return None
    is_negative = s.startswith("(") and s.endswith(")")
    if is_negative:
        s = s[1:-1].strip()
    s = re.sub(r"[$€£¥₹,\s]", "", s)
    if not s:
        return None
    try:
        num = float(s)
        return -abs(num) if is_negative else num
    except ValueError:
        return None


def normalize_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    """
    Sanitize column names and normalize text-encoded currency/numeric and date columns
    so SQLite numeric aggregations (SUM/AVG) and date functions (strftime/ORDER BY) work reliably.
    """
    df = df.copy()

    # 1. Sanitize & deduplicate column names
    seen: dict[str, int] = {}
    clean_cols: list[str] = []
    for raw_col in df.columns:
        base = re.sub(r"[^a-zA-Z0-9_]", "_", str(raw_col).strip().lower())
        base = base.strip("_") or "col"
        if base[0].isdigit():
            base = f"col_{base}"
        count = seen.get(base, 0)
        seen[base] = count + 1
        col_name = base if count == 0 else f"{base}_{count + 1}"
        clean_cols.append(col_name)
    df.columns = clean_cols

    # 2. Type inference & normalization for string/object columns
    for col in df.columns:
        if not (pd.api.types.is_object_dtype(df[col]) or pd.api.types.is_string_dtype(df[col])):
            continue

        non_null = df[col].dropna().astype(str).str.strip()
        non_empty = non_null[non_null != ""]
        if non_empty.empty:
            continue

        sample = non_empty.head(200)

        # Check currency / comma-formatted numbers (at least one currency/comma token, >=80% numeric)
        currency_or_comma_hits = sample.apply(lambda v: bool(_CURRENCY_OR_COMMA_RE.match(v)))
        numeric_like_hits = sample.apply(
            lambda v: bool(_CURRENCY_OR_COMMA_RE.match(v) or _PLAIN_NUM_RE.match(v))
        )
        if currency_or_comma_hits.sum() >= 1 and (numeric_like_hits.sum() / len(sample)) >= 0.80:
            converted = df[col].apply(lambda v: _clean_currency_value(str(v)) if pd.notna(v) else None)
            if converted.notna().sum() > 0:
                df[col] = pd.to_numeric(converted, errors="coerce")
                continue

        # Check date/datetime strings (must contain date separators/month names, not pure numbers)
        has_date_hints = sample.apply(
            lambda v: bool(_DATE_SEPARATOR_RE.search(v)) and not bool(_PLAIN_NUM_RE.match(v))
        )
        if (has_date_hints.sum() / len(sample)) >= 0.80:
            parsed_dates = pd.to_datetime(df[col], errors="coerce", format="mixed")
            valid_count = parsed_dates.notna().sum()
            if valid_count / len(non_empty) >= 0.80:
                valid_times = parsed_dates.dropna()
                has_time = (
                    (valid_times.dt.hour != 0).any()
                    or (valid_times.dt.minute != 0).any()
                    or (valid_times.dt.second != 0).any()
                )
                fmt = "%Y-%m-%d %H:%M:%S" if has_time else "%Y-%m-%d"
                df[col] = parsed_dates.dt.strftime(fmt).where(parsed_dates.notna(), None)

    return df


async def process_csv(file_bytes: bytes, filename: str, user_id: str = None) -> dict:
    """
    Process CSV file: normalize types, store in storage if configured, and create
    an owner-bound in-memory SQLite datasource.
    """
    settings = get_settings()
    datasource_id = str(uuid.uuid4())

    try:
        try:
            text = file_bytes.decode("utf-8", errors="replace")
        except Exception:
            text = file_bytes.decode("latin-1", errors="replace")

        # Strip HTML web-archive wrapper if present
        if "<pre" in text[:2000]:
            m = re.search(r"<pre[^>]*>(.*?)</pre>", text, re.DOTALL | re.IGNORECASE)
            if m:
                text = m.group(1).strip()

        df = pd.read_csv(io.StringIO(text))
        if df.empty:
            raise ValueError("The uploaded CSV file is empty.")

        df = normalize_dataframe(df)

        # Create in-memory SQLite database for fast queries
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        conn.row_factory = sqlite3.Row
        df.to_sql(TABLE_NAME, conn, if_exists="replace", index=False)
        conn.commit()

        # Register in-memory database bound strictly to owner user_id
        register_inmemory(datasource_id, conn, owner_id=user_id)

        file_info = None
        if settings.environment == "production" and settings.supabase_url:
            try:
                file_info = await upload_csv_to_storage(file_bytes, filename, user_id)
                logger.info(f"✅ File stored in Supabase Storage: {file_info['storage_path']}")
            except Exception as e:
                logger.warning(f"⚠️ Supabase Storage failed, using in-memory only: {e}")
        else:
            logger.info("🔧 Development mode: using in-memory storage only")

        _file_registry[datasource_id] = {
            "original_filename": filename,
            "file_size": len(file_bytes),
            "row_count": len(df),
            "columns": list(df.columns),
            "created_at": pd.Timestamp.now().isoformat(),
            "storage_info": file_info,
            "user_id": user_id,
        }

        schema = {col: str(dtype) for col, dtype in zip(df.columns, df.dtypes)}
        logger.info(f"CSV '{filename}' → datasource {datasource_id} owner={user_id} ({len(df):,} rows)")

        return {
            "datasource_id": datasource_id,
            "table_name": TABLE_NAME,
            "schema": schema,
            "row_count": len(df),
            "file_info": _file_registry[datasource_id],
        }

    except Exception as e:
        logger.error(f"❌ CSV processing failed: {e}")
        raise ValueError(f"Failed to process CSV: {str(e)}")


def get_file_info(datasource_id: str, user_id: Optional[str] = None) -> dict:
    """Get file metadata for a datasource, enforcing owner isolation when user_id is provided."""
    info = _file_registry.get(datasource_id, {})
    if info and user_id is not None and info.get("user_id") not in (None, user_id):
        raise PermissionError("Forbidden: You do not have permission to access this uploaded file.")
    return info


def list_uploaded_files(user_id: Optional[str] = None) -> list:
    """List uploaded files accessible to user_id."""
    return [
        {"datasource_id": ds_id, **file_info}
        for ds_id, file_info in _file_registry.items()
        if user_id is None or file_info.get("user_id") == user_id
    ]


async def cleanup_datasource(datasource_id: str, user_id: Optional[str] = None) -> bool:
    """Clean up datasource after verifying ownership."""
    info = _file_registry.get(datasource_id, {})
    if info and user_id is not None and info.get("user_id") not in (None, user_id):
        raise PermissionError("Forbidden: You do not have permission to delete another user's dataset.")

    success = True
    file_info = _file_registry.pop(datasource_id, {})
    remove_inmemory(datasource_id)

    if file_info.get("storage_info") and file_info["storage_info"].get("storage_path"):
        try:
            from app.services.storage_service import delete_csv_from_storage
            await delete_csv_from_storage(file_info["storage_info"]["storage_path"])
            logger.info(f"✅ File deleted from Supabase Storage: {file_info['storage_info']['storage_path']}")
        except Exception as e:
            logger.error(f"❌ Failed to delete from storage: {e}")
            success = False

    return success
