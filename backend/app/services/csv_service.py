"""CSV upload — parse, normalize currency/date types with locale & override support, warn on invalid/ambiguous cells, and register owner-bound SQLite datasource."""
import sqlite3
import uuid
import io
import re
import json
import logging
from typing import Optional, Dict, List, Tuple, Any
import pandas as pd
from app.database.connection import register_inmemory, remove_inmemory
from app.services.storage_service import upload_csv_to_storage
from app.config import get_settings

logger = logging.getLogger(__name__)
TABLE_NAME = "uploaded_data"

_file_registry: dict[str, dict] = {}

_CURRENCY_OR_COMMA_RE = re.compile(
    r"^[+-]?\s*(?:\(?\s*[$€£¥₹]\s*[+-]?[0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]+)?\s*\)?|"
    r"\(?\s*[$€£¥₹]\s*[+-]?[0-9]+(?:\.[0-9]+)?\s*\)?|"
    r"[+-]?[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?)$"
)
# European format: "1.234,56 €", "€ 1.234,56", "99,50"
_EU_CURRENCY_RE = re.compile(
    r"^[+-]?\s*(?:\(?\s*[$€£¥₹]?\s*[+-]?[0-9]{1,3}(?:\.[0-9]{3})*(?:,[0-9]+)\s*[$€£¥₹]?\s*\)?|"
    r"[$€£¥₹]\s*[0-9]+(?:,[0-9]+)?)$"
)
_PLAIN_NUM_RE = re.compile(r"^[+-]?[0-9]+(?:\.[0-9]+)?$")
_DATE_SEPARATOR_RE = re.compile(r"[-/]|(?:\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b)", re.IGNORECASE)
_SLASH_DATE_RE = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{2,4})$")


def _clean_currency_value(val: str, locale: str = "auto") -> Optional[float]:
    """Convert formatted currency/comma string to float, supporting US, EU (1.234,56), and accounting parens."""
    s = val.strip()
    if not s:
        return None
    is_negative = s.startswith("(") and s.endswith(")")
    if is_negative:
        s = s[1:-1].strip()
    s = re.sub(r"[$€£¥₹\s]", "", s)
    if not s:
        return None

    if locale.upper() == "EU" or ("," in s and "." in s and s.rfind(",") > s.rfind(".")):
        # European format: '.' is thousands separator, ',' is decimal point
        s = s.replace(".", "").replace(",", ".")
    elif locale.upper() == "EU" or (re.match(r"^[+-]?\d+,\d{1,2}$", s) and "." not in s):
        s = s.replace(",", ".")
    else:
        s = s.replace(",", "")

    try:
        num = float(s)
        return -abs(num) if is_negative else num
    except ValueError:
        return None


def _detect_ambiguous_slash_dates(values: pd.Series) -> bool:
    """Return True if slash dates all have both parts <= 12 (e.g., 03/04/2023 could be Mar 4 or Apr 3)."""
    slash_vals = [str(v).strip() for v in values if _SLASH_DATE_RE.match(str(v).strip())]
    if not slash_vals:
        return False
    has_unambiguous_first_gt_12 = False
    has_unambiguous_second_gt_12 = False
    for v in slash_vals:
        m = _SLASH_DATE_RE.match(v)
        if m:
            p1, p2 = int(m.group(1)), int(m.group(2))
            if p1 > 12:
                has_unambiguous_first_gt_12 = True
            if p2 > 12:
                has_unambiguous_second_gt_12 = True
    return not has_unambiguous_first_gt_12 and not has_unambiguous_second_gt_12


def normalize_dataframe(
    df: pd.DataFrame,
    locale: str = "auto",
    type_overrides: Optional[Dict[str, str]] = None,
    return_diagnostics: bool = False,
) -> Any:
    """
    Sanitize column names and normalize currency/numeric and date columns with locale support.
    Flag ambiguous dates and invalid coerced entries for review.
    """
    df = df.copy()
    warnings: List[str] = []
    overrides = {k.lower().strip(): v.lower().strip() for k, v in (type_overrides or {}).items()}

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

    loc = (locale or "auto").upper()
    dayfirst = loc in ("EU", "IN")

    # 2. Type inference & normalization
    for col in df.columns:
        forced_type = overrides.get(col)
        if forced_type == "text":
            df[col] = df[col].where(df[col].notna(), None).astype(object)
            continue

        if not (pd.api.types.is_object_dtype(df[col]) or pd.api.types.is_string_dtype(df[col])):
            if forced_type == "date":
                parsed_dates = pd.to_datetime(df[col], errors="coerce")
                df[col] = parsed_dates.dt.strftime("%Y-%m-%d").where(parsed_dates.notna(), None)
            continue

        non_null = df[col].dropna().astype(str).str.strip()
        non_empty = non_null[non_null != ""]
        if non_empty.empty:
            continue

        sample = non_empty.head(200)

        # Currency / numeric check (either forced or inferred)
        is_eu_match = sample.apply(lambda v: bool(_EU_CURRENCY_RE.match(v)))
        is_us_match = sample.apply(lambda v: bool(_CURRENCY_OR_COMMA_RE.match(v)))
        numeric_like_hits = sample.apply(
            lambda v: bool(_CURRENCY_OR_COMMA_RE.match(v) or _EU_CURRENCY_RE.match(v) or _PLAIN_NUM_RE.match(v))
        )

        currency_hits = int(is_us_match.sum() + is_eu_match.sum())
        should_parse_numeric = (forced_type == "numeric") or (
            forced_type is None
            and currency_hits >= 1
            and (numeric_like_hits.sum() / len(sample)) >= 0.60
        )

        if should_parse_numeric:
            col_locale = "EU" if (loc == "EU" or (loc == "AUTO" and is_eu_match.sum() > is_us_match.sum())) else "US"
            converted = df[col].apply(
                lambda v: _clean_currency_value(str(v), locale=col_locale) if pd.notna(v) and str(v).strip() != "" else None
            )
            coerced_invalid = int((df[col].notna() & (df[col].astype(str).str.strip() != "") & converted.isna()).sum())
            if coerced_invalid > 0:
                warnings.append(
                    f"Column '{col}': {coerced_invalid} invalid numeric/currency entry(ies) could not be parsed and were treated as NULL."
                )
            if converted.notna().sum() > 0 or forced_type == "numeric":
                df[col] = pd.to_numeric(converted, errors="coerce")
                continue

        # Date / datetime check
        has_date_hints = sample.apply(
            lambda v: bool(_DATE_SEPARATOR_RE.search(v)) and not bool(_PLAIN_NUM_RE.match(v))
        )
        should_parse_date = (forced_type == "date") or (
            forced_type is None and (has_date_hints.sum() / len(sample)) >= 0.60
        )

        if should_parse_date:
            if loc == "AUTO" and _detect_ambiguous_slash_dates(sample):
                warnings.append(
                    f"Column '{col}': contains ambiguous DD/MM vs MM/DD slash dates (defaulting to month-first US order). Specify locale='EU' if DD/MM/YYYY was intended."
                )

            non_empty_mask = df[col].notna() & (df[col].astype(str).str.strip() != "")
            parsed_dates = pd.to_datetime(df[col], errors="coerce", format="mixed", dayfirst=dayfirst)
            valid_count = int(parsed_dates.notna().sum())
            invalid_date_count = int((non_empty_mask & parsed_dates.isna()).sum())

            if valid_count > 0 and (forced_type == "date" or valid_count / len(non_empty) >= 0.60):
                if invalid_date_count > 0:
                    warnings.append(
                        f"Column '{col}': {invalid_date_count} invalid date entry(ies) could not be parsed and were treated as NULL."
                    )
                valid_times = parsed_dates.dropna()
                has_time = (
                    (valid_times.dt.hour != 0).any()
                    or (valid_times.dt.minute != 0).any()
                    or (valid_times.dt.second != 0).any()
                )
                fmt = "%Y-%m-%d %H:%M:%S" if has_time else "%Y-%m-%d"
                df[col] = parsed_dates.dt.strftime(fmt).where(parsed_dates.notna(), None)

    if return_diagnostics:
        return df, warnings
    return df


def preview_csv(
    file_bytes: bytes,
    locale: str = "auto",
    type_overrides: Optional[Dict[str, str]] = None,
) -> dict:
    """Parse and inspect CSV column types, locale behavior, warnings, and top 5 preview rows without persisting."""
    try:
        text = file_bytes.decode("utf-8", errors="replace")
    except Exception:
        text = file_bytes.decode("latin-1", errors="replace")

    if "<pre" in text[:2000]:
        m = re.search(r"<pre[^>]*>(.*?)</pre>", text, re.DOTALL | re.IGNORECASE)
        if m:
            text = m.group(1).strip()

    df = pd.read_csv(io.StringIO(text))
    if df.empty:
        raise ValueError("The uploaded CSV file is empty.")

    df, warnings = normalize_dataframe(df, locale=locale, type_overrides=type_overrides, return_diagnostics=True)
    schema = {col: str(dtype) for col, dtype in zip(df.columns, df.dtypes)}
    preview_rows = json.loads(df.head(5).to_json(orient="records", date_format="iso"))
    return {
        "schema": schema,
        "row_count": len(df),
        "warnings": warnings,
        "preview_rows": preview_rows,
    }


async def process_csv(
    file_bytes: bytes,
    filename: str,
    user_id: str = None,
    locale: str = "auto",
    type_overrides: Optional[Dict[str, str]] = None,
) -> dict:
    """
    Process CSV file: normalize types, flag ambiguous/invalid entries, store in Storage if configured,
    and register an owner-bound in-memory SQLite datasource.
    """
    settings = get_settings()
    datasource_id = str(uuid.uuid4())

    try:
        try:
            text = file_bytes.decode("utf-8", errors="replace")
        except Exception:
            text = file_bytes.decode("latin-1", errors="replace")

        if "<pre" in text[:2000]:
            m = re.search(r"<pre[^>]*>(.*?)</pre>", text, re.DOTALL | re.IGNORECASE)
            if m:
                text = m.group(1).strip()

        df = pd.read_csv(io.StringIO(text))
        if df.empty:
            raise ValueError("The uploaded CSV file is empty.")

        df, warnings = normalize_dataframe(df, locale=locale, type_overrides=type_overrides, return_diagnostics=True)

        conn = sqlite3.connect(":memory:", check_same_thread=False)
        conn.row_factory = sqlite3.Row
        df.to_sql(TABLE_NAME, conn, if_exists="replace", index=False)
        conn.commit()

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
            "locale": locale,
            "warnings": warnings,
        }

        schema = {col: str(dtype) for col, dtype in zip(df.columns, df.dtypes)}
        preview_rows = json.loads(df.head(5).to_json(orient="records", date_format="iso"))
        logger.info(f"CSV '{filename}' → datasource {datasource_id} owner={user_id} ({len(df):,} rows)")

        return {
            "datasource_id": datasource_id,
            "table_name": TABLE_NAME,
            "schema": schema,
            "row_count": len(df),
            "warnings": warnings,
            "preview_rows": preview_rows,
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
        except Exception as e:
            logger.error(f"❌ Failed to delete from storage: {e}")
            success = False

    return success
