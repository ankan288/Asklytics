"""Claim-Level Insight Verification Engine (ConDABench & InsightLens).
Extracts entity-metric-value triplets, superlatives, percentages, and numerical claims from LLM prose,
evaluates each against the raw query result set, and categorizes them as:
  - VERIFIED: Assertions mathematically confirmed by the data
  - CONTRADICTION: Assertions directly refuted by the data (wrong entity superlative or wrong entity number)
  - UNVERIFIED: Figures not found in the dataset, aggregates, shares, or column stats
"""

import re
import logging
from typing import Any, Optional, Dict, List, Tuple

logger = logging.getLogger(__name__)

# Matches whole/decimal numbers (with or without commas), negative signs, currency prefixes, and scale/pct suffixes.
# Lookarounds prevent matching fragments inside ISO dates (2023-01-15) or slash dates (01/15/2023).
_NUMBER_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_/-])(-?\s*(?:\$|€|£)?\s*(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?|-?\s*\.[0-9]+)\s*(k|m|b|thousand|million|billion|%)?(?![0-9/:-])",
    re.IGNORECASE,
)

_TEMPORAL_CONTEXT_RE = re.compile(
    r"\b(?:in|during|for|from|since|until|through|year|q[1-4]|before|after|throughout)\s+$",
    re.IGNORECASE,
)

_SUPERLATIVES = {
    "max": re.compile(r"\b(highest|maximum|top|peak|largest|greatest|best)\b", re.IGNORECASE),
    "min": re.compile(r"\b(lowest|minimum|bottom|least|smallest|worst)\b", re.IGNORECASE),
}


def _to_float(val: Any) -> Optional[float]:
    """Safely convert numeric or formatted currency/percentage value to float."""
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


def _parse_numeric_value(raw_val: str, unit: Optional[str]) -> float:
    """Converts extracted text (e.g. '145.2k', '-$1,200', '37676.25') to float."""
    clean = re.sub(r"[$€£¥₹,\s]", "", raw_val)
    try:
        val = float(clean)
    except ValueError:
        return 0.0

    if unit:
        u = unit.lower()
        if u in ("k", "thousand"):
            val *= 1_000
        elif u in ("m", "million"):
            val *= 1_000_000
        elif u in ("b", "billion"):
            val *= 1_000_000_000
    return val


def _extract_column_types(rows: List[Dict[str, Any]]) -> Tuple[List[str], List[str]]:
    """Separates columns into categorical (string/entity) and numerical (metric)."""
    if not rows:
        return [], []

    categorical_cols = []
    numerical_cols = []

    for col in rows[0].keys():
        sample_vals = [r.get(col) for r in rows[:25] if r.get(col) is not None]
        if not sample_vals:
            continue
        numeric_hits = sum(1 for v in sample_vals if _to_float(v) is not None)
        if numeric_hits / len(sample_vals) >= 0.8:
            numerical_cols.append(col)
        else:
            categorical_cols.append(col)

    return categorical_cols, numerical_cols


def _find_mentioned_entities(
    sentence: str,
    rows: List[Dict[str, Any]],
    cat_cols: List[str],
) -> List[Tuple[str, str, Dict[str, Any]]]:
    """Finds entities in rows that are explicitly mentioned in the sentence."""
    found = []
    sentence_lower = sentence.lower()

    for r in rows:
        for c in cat_cols:
            val = r.get(c)
            if val is not None and not isinstance(val, (int, float, bool)):
                val_str = str(val).strip()
                if not val_str:
                    continue
                patterns = [
                    r"\b" + re.escape(val_str.lower()) + r"\b",
                    r"\b" + re.escape(c.lower()) + r"\s+" + re.escape(val_str.lower()) + r"\b",
                ]
                if any(re.search(p, sentence_lower) for p in patterns):
                    found.append((val_str, c, r))

    unique_found = {}
    for ent, col, r in found:
        if ent not in unique_found:
            unique_found[ent] = (ent, col, r)
    return list(unique_found.values())


def _find_superlative_target_entity(
    sentence: str,
    superlative_match: re.Match,
    mentioned_entities: List[Tuple[str, str, Dict[str, Any]]],
) -> Optional[Tuple[str, str, Dict[str, Any]]]:
    """Finds the specific entity syntactically bound to the superlative term."""
    sup_start = superlative_match.start()
    sentence_lower = sentence.lower()
    candidates = []
    for ent_val, ent_col, ent_row in mentioned_entities:
        ent_pos = sentence_lower.find(ent_val.lower())
        if ent_pos != -1:
            preceding_window = sentence_lower[max(0, ent_pos - 15):ent_pos]
            if any(marker in preceding_window for marker in ["followed by", "after", "second to", "next to", "compared to"]):
                continue
            distance = abs(ent_pos - sup_start)
            candidates.append((distance, (ent_val, ent_col, ent_row)))
    if candidates:
        candidates.sort(key=lambda x: x[0])
        return candidates[0][1]
    return None


def _find_bound_entity_for_number(
    sentence: str,
    num_start: int,
    mentioned_entities: List[Tuple[str, str, Dict[str, Any]]],
) -> Optional[Tuple[str, str, Dict[str, Any]]]:
    """Find the entity most directly preceding or closest to a numeric mention in the same clause."""
    if not mentioned_entities:
        return None
    if len(mentioned_entities) == 1:
        return mentioned_entities[0]

    sentence_lower = sentence.lower()
    # If the clause uses a multi-entity range expression ("ranging from X to Y", "between X and Y"),
    # do not bind range endpoints solely to the last entity in a list.
    window_before = sentence_lower[max(0, num_start - 40):num_start]
    if len(mentioned_entities) > 1 and re.search(
        r"\b(?:ranging\s+from|range\s+from|down\s+to|up\s+to|between)\b",
        window_before,
        re.IGNORECASE,
    ):
        return None

    preceding_candidates = []
    for ent_val, ent_col, ent_row in mentioned_entities:
        for m in re.finditer(r"\b" + re.escape(ent_val.lower()) + r"\b", sentence_lower):
            if m.end() <= num_start:
                gap = sentence_lower[m.end():num_start]
                # Stop crossing sentence/clause boundaries like "while", "whereas", ";"
                if not any(sep in gap for sep in [";", " whereas ", " while ", " compared to "]):
                    preceding_candidates.append((num_start - m.end(), (ent_val, ent_col, ent_row)))

    if preceding_candidates:
        preceding_candidates.sort(key=lambda x: x[0])
        # Only bind tightly if reasonably close in the same clause (<= 60 chars)
        if preceding_candidates[0][0] <= 60:
            return preceding_candidates[0][1]
    return None


def _select_relevant_num_cols(sentence: str, num_cols: List[str]) -> List[str]:
    """Scope superlative checks to numeric columns referenced by name in the sentence, if clear."""
    if len(num_cols) <= 1:
        return num_cols
    sentence_tokens = set(re.findall(r"[a-z0-9]+", sentence.lower()))
    matched = [
        nc for nc in num_cols
        if set(re.findall(r"[a-z0-9]+", nc.lower())) & sentence_tokens
    ]
    return matched if matched else num_cols


def verify_insight(
    insight_text: str,
    rows: List[Dict[str, Any]],
    sql: str = "",
) -> Dict[str, Any]:
    """
    Verifies factual consistency of insight text against returned database rows.
    """
    if not insight_text or not insight_text.strip():
        return {
            "verified": True,
            "verification_rate": 1.0,
            "claims_total": 0,
            "claims_verified": 0,
            "claims_contradictions": 0,
            "claims_unverified": 0,
            "claims": [],
            "verified_summary": "",
            "badge": "No Claims to Verify",
        }

    if not rows:
        return {
            "verified": True,
            "verification_rate": 1.0,
            "claims_total": 1,
            "claims_verified": 1,
            "claims_contradictions": 0,
            "claims_unverified": 0,
            "claims": [
                {
                    "claim_text": insight_text,
                    "claimed_value": "0 rows",
                    "matched_value": 0,
                    "status": "VERIFIED",
                    "explanation": "Result set is empty; query returned zero rows.",
                }
            ],
            "verified_summary": insight_text,
            "badge": "Verified (Empty Result Set)",
        }

    cat_cols, num_cols = _extract_column_types(rows)

    # Collect all temporal strings so year mentions are not misclassified as fabricated numbers
    temporal_values = " ".join(
        str(r.get(c, "")) for r in rows for c in cat_cols if r.get(c) is not None
    )

    # Precompute column min, max, sum, avg, and share/growth percentages
    col_stats: Dict[str, Dict[str, Any]] = {}
    for nc in num_cols:
        col_values = []
        row_pairs = []
        for r in rows:
            num_v = _to_float(r.get(nc))
            if num_v is not None:
                col_values.append(num_v)
                row_pairs.append((num_v, r))

        if col_values:
            max_pair = max(row_pairs, key=lambda x: x[0])
            min_pair = min(row_pairs, key=lambda x: x[0])
            col_stats[nc] = {
                "values": col_values,
                "max_val": max_pair[0],
                "max_row": max_pair[1],
                "min_val": min_pair[0],
                "min_row": min_pair[1],
                "sum": sum(col_values),
                "avg": sum(col_values) / len(col_values),
            }

    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", insight_text) if s.strip()]
    claims: List[Dict[str, Any]] = []

    for sentence in sentences:
        mentioned_entities = _find_mentioned_entities(sentence, rows, cat_cols)
        max_match = _SUPERLATIVES["max"].search(sentence)
        min_match = _SUPERLATIVES["min"].search(sentence)
        relevant_num_cols = _select_relevant_num_cols(sentence, num_cols)

        # Extract numeric mentions in sentence
        number_matches = list(_NUMBER_PATTERN.finditer(sentence))
        extracted_numbers = []
        for m in number_matches:
            raw_text = m.group(0).strip()
            num_val = _parse_numeric_value(m.group(1), m.group(2))
            is_pct = (m.group(2) or "").lower() == "%"

            # Filter trivial ordinal/count words unless explicitly currency/percent/unit
            if num_val in (1.0, 2.0) and not m.group(2) and not any(sym in raw_text for sym in ("$", "€", "£")):
                continue

            # Filter calendar years (e.g. "in 2022") when they are not currency and appear in temporal context or data
            if (
                not m.group(2)
                and not any(sym in raw_text for sym in ("$", "€", "£"))
                and "." not in raw_text
                and 1900 <= num_val <= 2100
            ):
                prefix = sentence[max(0, m.start() - 20):m.start()]
                if _TEMPORAL_CONTEXT_RE.search(prefix) or str(int(num_val)) in temporal_values:
                    continue

            extracted_numbers.append((raw_text, num_val, is_pct, m.start()))

        # ── 1. Check Superlative Claims ────────────────────────────────────────────
        if max_match and mentioned_entities and relevant_num_cols:
            target = _find_superlative_target_entity(sentence, max_match, mentioned_entities)
            if target:
                ent_val, ent_col, ent_row = target
                for nc in relevant_num_cols:
                    if nc not in col_stats:
                        continue
                    actual_entity_val = _to_float(ent_row.get(nc))
                    if actual_entity_val is None:
                        continue
                    stats = col_stats[nc]
                    max_val = stats["max_val"]
                    max_ent_val = stats["max_row"].get(ent_col, "another entity")

                    if abs(actual_entity_val - max_val) > 0.01:
                        claims.append({
                            "claim_text": sentence,
                            "claimed_value": f"{ent_val} is highest",
                            "matched_value": actual_entity_val,
                            "status": "CONTRADICTION",
                            "explanation": (
                                f"Contradiction: '{ent_val}' has {nc} of {actual_entity_val:,.2f}, "
                                f"but the actual highest is '{max_ent_val}' with {max_val:,.2f}."
                            ),
                        })
                    else:
                        claims.append({
                            "claim_text": sentence,
                            "claimed_value": f"{ent_val} is highest",
                            "matched_value": actual_entity_val,
                            "status": "VERIFIED",
                            "explanation": f"Verified: '{ent_val}' holds the maximum {nc} ({actual_entity_val:,.2f}).",
                        })

        if min_match and mentioned_entities and relevant_num_cols:
            target = _find_superlative_target_entity(sentence, min_match, mentioned_entities)
            if target:
                ent_val, ent_col, ent_row = target
                for nc in relevant_num_cols:
                    if nc not in col_stats:
                        continue
                    actual_entity_val = _to_float(ent_row.get(nc))
                    if actual_entity_val is None:
                        continue
                    stats = col_stats[nc]
                    min_val = stats["min_val"]
                    min_ent_val = stats["min_row"].get(ent_col, "another entity")

                    if abs(actual_entity_val - min_val) > 0.01:
                        claims.append({
                            "claim_text": sentence,
                            "claimed_value": f"{ent_val} is lowest",
                            "matched_value": actual_entity_val,
                            "status": "CONTRADICTION",
                            "explanation": (
                                f"Contradiction: '{ent_val}' has {nc} of {actual_entity_val:,.2f}, "
                                f"but the actual lowest is '{min_ent_val}' with {min_val:,.2f}."
                            ),
                        })
                    else:
                        claims.append({
                            "claim_text": sentence,
                            "claimed_value": f"{ent_val} is lowest",
                            "matched_value": actual_entity_val,
                            "status": "VERIFIED",
                            "explanation": f"Verified: '{ent_val}' holds the minimum {nc} ({actual_entity_val:,.2f}).",
                        })

        # ── 2. Check Explicit Numbers & Percentages ────────────────────────────────
        is_approx_sentence = bool(re.search(r"\b(about|approx|approximately|around|nearly|roughly|~)\b", sentence, re.I))

        for raw_text, val, is_pct, num_start in extracted_numbers:
            has_explicit_cents = "." in raw_text and re.search(r"\.\d{2}\b", raw_text) is not None
            is_approx_number = is_approx_sentence or bool(re.search(r"[kmb%]|thousand|million|billion", raw_text, re.I))

            bound_entity = _find_bound_entity_for_number(sentence, num_start, mentioned_entities)

            # Build candidates list: (value, description, is_entity, ent_name)
            candidates: List[Tuple[float, str, bool, Optional[str]]] = []

            if bound_entity is not None:
                ent_val, _, ent_row = bound_entity
                for nc in num_cols:
                    ev = _to_float(ent_row.get(nc))
                    if ev is not None:
                        is_pct_col = any(w in nc.lower() for w in ("pct", "percent", "rate", "share", "ratio", "discount"))
                        if not is_pct or is_pct_col:
                            candidates.append((ev, f"'{ent_val}' {nc}", True, ent_val))
                        if is_pct and nc in col_stats and col_stats[nc]["sum"] != 0:
                            share_pct = (ev / col_stats[nc]["sum"]) * 100.0
                            candidates.append((share_pct, f"'{ent_val}' share of {nc}", True, ent_val))
            else:
                for ent_val, _, ent_row in mentioned_entities:
                    for nc in num_cols:
                        ev = _to_float(ent_row.get(nc))
                        if ev is not None:
                            is_pct_col = any(w in nc.lower() for w in ("pct", "percent", "rate", "share", "ratio", "discount"))
                            if not is_pct or is_pct_col:
                                candidates.append((ev, f"'{ent_val}' {nc}", True, ent_val))
                            if is_pct and nc in col_stats and col_stats[nc]["sum"] != 0:
                                share_pct = (ev / col_stats[nc]["sum"]) * 100.0
                                candidates.append((share_pct, f"'{ent_val}' share of {nc}", True, ent_val))

                for nc, stats in col_stats.items():
                    is_pct_col = any(w in nc.lower() for w in ("pct", "percent", "rate", "share", "ratio", "discount"))
                    if not is_pct or is_pct_col:
                        for v in stats["values"]:
                            candidates.append((v, f"column '{nc}'", False, None))
                        if stats["sum"] != 0:
                            candidates.append((stats["sum"], f"total SUM of '{nc}'", False, None))
                        candidates.append((stats["avg"], f"average of '{nc}'", False, None))

            # Percentage comparisons across columns/rows (e.g., "47% higher" or "33% share")
            if is_pct:
                for nc, stats in col_stats.items():
                    total = stats["sum"]
                    vals = stats["values"]
                    if total != 0:
                        for v in vals:
                            candidates.append(((v / total) * 100.0, f"share percentage of '{nc}'", False, None))
                    if len(vals) <= 25:
                        for i in range(len(vals)):
                            for j in range(len(vals)):
                                if i != j and vals[j] != 0:
                                    diff_pct = ((vals[i] - vals[j]) / abs(vals[j])) * 100.0
                                    candidates.append((diff_pct, f"percentage difference in '{nc}'", False, None))

            # Include global sum/avg even when bound_entity is set if sentence explicitly says "overall"/"total across"
            if bound_entity is not None and re.search(r"\b(total|overall|all|across|combined)\b", sentence, re.I):
                for nc, stats in col_stats.items():
                    candidates.append((stats["sum"], f"total SUM of '{nc}'", False, None))
                    candidates.append((stats["avg"], f"average of '{nc}'", False, None))

            exact_matches = []
            close_matches = []
            for cv, cdesc, is_ent, ent_name in candidates:
                abs_diff = abs(cv - val)
                rel_diff = abs_diff / abs(cv) if cv != 0 else (0.0 if abs_diff == 0 else 1.0)
                if abs_diff <= 0.01:
                    exact_matches.append((abs_diff, cv, cdesc, ent_name))
                elif not has_explicit_cents and is_approx_number and rel_diff <= 0.025:
                    close_matches.append((rel_diff, cv, cdesc, ent_name))

            if exact_matches:
                exact_matches.sort(key=lambda x: (0 if x[3] else 1, x[0]))
                best = exact_matches[0]
                claims.append({
                    "claim_text": sentence,
                    "claimed_value": raw_text,
                    "matched_value": best[1],
                    "status": "VERIFIED",
                    "explanation": f"Matches {best[2]} ({best[1]:,.2f}) exactly.",
                })
            elif close_matches:
                close_matches.sort(key=lambda x: (0 if x[3] else 1, x[0]))
                best = close_matches[0]
                claims.append({
                    "claim_text": sentence,
                    "claimed_value": raw_text,
                    "matched_value": best[1],
                    "status": "VERIFIED",
                    "explanation": f"Matches {best[2]} ({best[1]:,.2f}) within rounding tolerance ({best[0]*100:.1f}%).",
                })
            else:
                found_contradiction = False
                target_entities = [bound_entity] if bound_entity else (mentioned_entities if len(mentioned_entities) == 1 else [])
                for ent_val, _, ent_row in target_entities:
                    for nc in relevant_num_cols:
                        ev = _to_float(ent_row.get(nc))
                        if ev is not None and abs(ev - val) > 0.05 * (abs(ev) if ev != 0 else 1.0):
                            claims.append({
                                "claim_text": sentence,
                                "claimed_value": raw_text,
                                "matched_value": None,
                                "status": "CONTRADICTION",
                                "explanation": f"Contradiction: '{ent_val}' {nc} is actually {ev:,.2f}, not {raw_text}.",
                            })
                            found_contradiction = True
                            break
                    if found_contradiction:
                        break

                if not found_contradiction:
                    claims.append({
                        "claim_text": sentence,
                        "claimed_value": raw_text,
                        "matched_value": None,
                        "status": "UNVERIFIED",
                        "explanation": f"Figure '{raw_text}' not found in query results or column statistics.",
                    })

    # Summary calculations
    total_claims = len(claims)
    verified_count = sum(1 for c in claims if c["status"] == "VERIFIED")
    contradiction_count = sum(1 for c in claims if c["status"] == "CONTRADICTION")
    unverified_count = sum(1 for c in claims if c["status"] == "UNVERIFIED")

    if total_claims == 0:
        verified_rate = 1.0
        is_verified = True
        badge = "100% Grounded"
    elif contradiction_count > 0:
        verified_rate = round(verified_count / total_claims, 2)
        is_verified = False
        badge = f"Contradiction Detected ({contradiction_count} conflict{'s' if contradiction_count > 1 else ''})"
    elif unverified_count > 0:
        verified_rate = round(verified_count / total_claims, 2)
        is_verified = False
        badge = f"{int(verified_rate * 100)}% Verified ({unverified_count} unsupported)"
    else:
        verified_rate = 1.0
        is_verified = True
        badge = "100% Verified Ground Truth"

    return {
        "verified": is_verified,
        "verification_rate": verified_rate,
        "claims_total": total_claims,
        "claims_verified": verified_count,
        "claims_contradictions": contradiction_count,
        "claims_unverified": unverified_count,
        "claims": claims,
        "verified_summary": insight_text,
        "badge": badge,
    }
