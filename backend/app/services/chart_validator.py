"""Chart Validity & Grammar-of-Graphics Heuristic Checker (VisEval).
Deterministically audits and sanitizes chart recommendations:
- Transforms pie charts with >7 categories into horizontal bar charts.
- Converts line charts with non-temporal / discrete categorical x-axes into bar charts.
- Enforces accurate headline scalar values for KPI cards (avoiding row[0] bias on grouped data).
- Provides accessible color palettes and clean data bindings."""

import re
from typing import List, Dict, Any, Tuple, Optional


# Regex pattern to identify dates, months, timestamps, or years in x-axis values
TEMPORAL_PATTERN = re.compile(
    r"^(\d{4}[-/]\d{1,2}([-/]\d{1,2})?|\d{4}|(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*|q[1-4]|w\d{1,2})$",
    re.IGNORECASE,
)

DEFAULT_PALETTE = ["#2563EB", "#7C3AED", "#059669", "#D97706", "#DC2626", "#0891B2"]

_ID_COL_RE = re.compile(r"(?:^id$|_id$)", re.IGNORECASE)


def _to_number(val: Any) -> Optional[float]:
    """Safely convert numeric or currency-formatted string to float."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        cleaned = re.sub(r"[$€£¥₹,\s%]", "", val.strip())
        if not cleaned:
            return None
        try:
            return float(cleaned)
        except ValueError:
            return None
    return None


def _is_temporal_sequence(values: List[Any]) -> bool:
    """Heuristic to check if a sequence of values represents a temporal/sequential axis."""
    if not values:
        return False
    sample = [str(v).strip() for v in values[:10] if v is not None]
    if not sample:
        return False
    match_count = sum(1 for v in sample if TEMPORAL_PATTERN.search(v))
    return match_count / len(sample) >= 0.5


def _resolve_kpi_key(rows: List[Dict[str, Any]], y_keys: List[str], title: str) -> str:
    """Resolve the best numeric metric column for a KPI card."""
    first_row = rows[0]
    if y_keys and y_keys[0] in first_row:
        return y_keys[0]

    # Case-insensitive match for requested y_key
    if y_keys:
        req = y_keys[0].lower()
        for k in first_row.keys():
            if k.lower() == req:
                return k

    # Find numeric columns, deprioritizing ID columns
    num_keys = [k for k, v in first_row.items() if _to_number(v) is not None]
    metric_keys = [k for k in num_keys if not _ID_COL_RE.search(k)] or num_keys

    if metric_keys:
        title_tokens = set(re.findall(r"[a-z0-9]+", title.lower()))
        best_key = max(
            metric_keys,
            key=lambda k: len(title_tokens & set(k.lower().split("_"))),
        )
        return best_key

    return list(first_row.keys())[0]


def _compute_kpi_scalar(
    rows: List[Dict[str, Any]],
    primary_key: str,
    title: str,
) -> Tuple[Any, Optional[str]]:
    """
    Compute the accurate scalar KPI value from result rows.
    If rows contain a single row or constant window aggregate, use it directly.
    If rows contain multiple distinct grouped rows, aggregate cleanly instead of taking rows[0].
    """
    if len(rows) == 1:
        raw_val = rows[0].get(primary_key)
        num_val = _to_number(raw_val)
        return (num_val if num_val is not None else raw_val), None

    vals = [_to_number(r.get(primary_key)) for r in rows]
    numeric_vals = [v for v in vals if v is not None]

    if not numeric_vals:
        return rows[0].get(primary_key, 0), None

    # If every row has the same value (e.g. SQL window aggregate OVER ()), return exact scalar
    if max(numeric_vals) - min(numeric_vals) <= 1e-9:
        return numeric_vals[0], None

    label = f"{title} {primary_key}".lower()

    if any(w in label for w in ("min", "minimum", "lowest", "bottom", "smallest")):
        agg = min(numeric_vals)
        return round(agg, 2), f"KPI Safeguard: Derived minimum '{primary_key}' across {len(rows)} rows."

    if any(w in label for w in ("max", "maximum", "highest", "top", "peak", "largest")):
        agg = max(numeric_vals)
        return round(agg, 2), f"KPI Safeguard: Derived maximum '{primary_key}' across {len(rows)} rows."

    if any(w in label for w in ("avg", "average", "mean", "rating", "rate", "pct", "percent", "ratio")):
        # Use weighted average if a count/quantity weight column exists
        weight_key = next(
            (k for k in rows[0].keys() if any(w in k.lower() for w in ("count", "orders", "quantity", "units")) and k != primary_key),
            None,
        )
        if weight_key:
            pairs = [(_to_number(r.get(primary_key)), _to_number(r.get(weight_key))) for r in rows]
            valid_pairs = [(v, w) for v, w in pairs if v is not None and w is not None and w > 0]
            if valid_pairs and sum(w for _, w in valid_pairs) > 0:
                weighted = sum(v * w for v, w in valid_pairs) / sum(w for _, w in valid_pairs)
                return round(weighted, 2), f"KPI Safeguard: Computed weighted average '{primary_key}' across {len(rows)} rows."
        avg_val = sum(numeric_vals) / len(numeric_vals)
        return round(avg_val, 2), f"KPI Safeguard: Computed mean '{primary_key}' across {len(rows)} rows."

    # Default for totals, revenue, sales, counts, quantities: sum across rows
    total_val = sum(numeric_vals)
    return round(total_val, 2), f"KPI Safeguard: Summed '{primary_key}' across {len(rows)} grouped rows instead of returning only the first row."


def validate_and_sanitize_charts(
    raw_charts: List[Dict[str, Any]],
    rows: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """
    Validates chart specifications against VisEval visual ergonomics rules.
    Returns:
        (sanitized_charts, audit_corrections)
    """
    sanitized: List[Dict[str, Any]] = []
    corrections: List[str] = []

    for i, chart in enumerate(raw_charts):
        c = dict(chart)
        c_type = c.get("type", "bar").lower()
        title = c.get("title", f"Chart {i+1}")
        x_key = c.get("x_key")
        y_keys = c.get("y_keys", [])
        if not c.get("color_palette"):
            c["color_palette"] = DEFAULT_PALETTE

        # Rule 1: Pie chart slice ceiling (Cleveland & McGill visual perception hierarchy)
        if c_type == "pie":
            num_categories = len(rows)
            if num_categories > 7:
                c["type"] = "bar"
                c_type = "bar"
                corrections.append(
                    f"VisEval Rule: Auto-converted pie chart '{title}' with {num_categories} slices to horizontal bar chart (pie slices > 7 degrade visual perception)."
                )

        # Rule 2: Line chart continuity requirement
        if c_type == "line" and x_key and rows:
            x_values = [r.get(x_key) for r in rows if r.get(x_key) is not None]
            if not _is_temporal_sequence(x_values):
                c["type"] = "bar"
                c_type = "bar"
                corrections.append(
                    f"VisEval Rule: Auto-converted line chart '{title}' to bar chart because '{x_key}' is discrete categorical data rather than a continuous temporal sequence."
                )

        # Rule 3: KPI scalar consistency across single or grouped result sets
        if c_type == "kpi":
            if rows:
                primary_key = _resolve_kpi_key(rows, y_keys, title)
                c["y_keys"] = [primary_key]
                scalar_val, kpi_note = _compute_kpi_scalar(rows, primary_key, title)
                c["data"] = [{"value": scalar_val}]
                if kpi_note:
                    corrections.append(kpi_note)
            else:
                c["data"] = [{"value": 0}]
        else:
            c["data"] = rows

        sanitized.append(c)

    return sanitized, corrections
