"""LLM API integration — Stage 1: query planning, Stage 2: grounded insight.
   Enforces a strict total deadline, capped retry budget, transient-only retries, and Gemini -> Groq fallback."""
import json
import logging
import re
import time
from typing import Optional
from app.config import get_settings

logger = logging.getLogger(__name__)

# ── Stage 1: SQL + chart spec generation ──────────────────────────────────────

PLANNER_PROMPT = """You are a senior data analyst assistant embedded in a business intelligence dashboard.

You will receive:
1. A compact database schema with column names, data types, value ranges, and 2 sample rows
2. A user's natural-language business question
3. (Optional) Prior conversation turns and explicit filter state for follow-up context

Your job is to respond ONLY with a single valid JSON object — no markdown, no explanation text.

The JSON must match this exact structure:
{
  "dashboard_title": "Short descriptive title for the whole dashboard",
  "sql": "A single read-only SELECT statement. Use AS aliases if generating new columns (e.g. bins or counts).",
  "charts": [
    {
      "id": "chart-1",
      "type": "line | bar | pie | area | kpi | scatter | heatmap | histogram",
      "title": "Chart title",
      "x_key": "exact column name or alias from your SQL for x-axis/label (for heatmap: x-axis category, for histogram: the bin/range name)",
      "y_keys": ["exact column name(s) or alias(es) from your SQL for values (for heatmap: y-axis category, for histogram: the frequency/count)"],
      "z_key": "column name for color intensity (ONLY required if type is heatmap)",
      "color_palette": ["#hex1", "#hex2"]
    }
  ],
  "follow_up_suggestions": ["A natural follow-up question", "Another angle to explore", "A drill-down suggestion"]
}

Chart type selection rules:
- "line"      → time-series data, trends over time
- "area"      → same as line but emphasise volume/cumulative totals
- "bar"       → comparing values across categories
- "pie"       → parts of a whole (use only if <= 7 categories)
- "kpi"       → a single aggregated scalar number (no axis needed)
- "scatter"   → showing correlation or distribution between two numerical variables
- "heatmap"   → showing intensity/density of a metric across two categorical variables
- "histogram" → showing frequency distribution of a single numerical variable (group data into bins or ranges in SQL)

You may return multiple chart objects if the question has multiple angles.
If combining a grouped chart (e.g. GROUP BY category) with an overall headline KPI card, compute the exact global headline value using a SQL window function (e.g. SUM(SUM(total_revenue)) OVER () AS overall_total_revenue) and bind the KPI chart's y_keys to that overall column.

If the question CANNOT be answered from the available schema, return ONLY:
{ "error": "Clear explanation of why the question cannot be answered from this data." }

RULES:
- NEVER fabricate data or column names that do not exist in the schema (unless generating bins or aggregates using AS).
- NEVER return INSERT, UPDATE, DELETE, DROP, or any non-SELECT SQL.
- For existing fields, use schema column names exactly as listed. For calculated fields, use the exact AS alias defined in your SQL.
- Use the COLUMN STATS section to understand valid value ranges — do not use values outside those ranges.
- Keep SQL compatible with SQLite syntax.
- For time-series, use strftime('%Y-%m', order_date) to group by month."""


# ── Stage 2: Grounded insight from actual query results ────────────────────────

INSIGHT_PROMPT = """You are a senior data analyst. You will receive a business question, the SQL used, and the ACTUAL rows returned by the database query.

Respond ONLY with a valid JSON object — no markdown, no explanation text:
{
  "insight_summary": "1-2 sentence plain-English insight. Reference specific numbers from the actual data.",
  "data_limitations": "One sentence describing what this dataset CANNOT answer for this question, or null if fully answered."
}

RULES:
- Base insight_summary ONLY on the provided data rows. Never invent numbers.
- If the result set is empty, state that no records matched the criteria.
- If only some aspects of the question are covered by the data, set data_limitations to explain what's missing.
- Keep insight_summary under 60 words.
- data_limitations must be null (JSON null) if the data fully answers the question."""


def _build_planner_message(schema: str, prompt: str, history: list[dict]) -> str:
    parts = [f"DATABASE SCHEMA:\n{schema}\n"]
    if history:
        parts.append("PRIOR CONVERSATION:")
        for i, turn in enumerate(history, 1):
            parts.append(
                f"  Turn {i}: User asked: \"{turn['user_prompt']}\"\n"
                f"  SQL used: {turn['sql']}\n"
                f"  Charts: {turn['chart_titles']}"
            )
        parts.append("")
    parts.append(f"USER QUESTION: {prompt}")
    return "\n".join(parts)


def _parse_response(text: str) -> dict:
    """Extract JSON from LLM response, stripping any markdown fences."""
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if fence:
        text = fence.group(1).strip()
    return json.loads(text)


def _is_transient_error(exc: Exception) -> bool:
    """
    Identify whether an error is temporary/transient and eligible for retry.
    Permanent client errors (400, 401, 403, invalid API key) fail immediately without burning retries.
    """
    if isinstance(exc, TimeoutError):
        return True
    msg = str(exc).lower()
    permanent_markers = ("401", "403", "unauthorized", "forbidden", "invalid api key", "api_key_invalid", "400", "bad request")
    if any(m in msg for m in permanent_markers):
        return False

    transient_markers = (
        "timeout", "timed out", "429", "rate limit", "too many requests",
        "500", "502", "503", "504", "temporarily unavailable", "service unavailable",
        "overloaded", "connection error", "connecterror", "readtimeout",
    )
    return any(m in msg for m in transient_markers)


def _call_groq(system: str, message: str, deadline: Optional[float] = None, max_attempts: Optional[int] = None) -> str:
    """Call Groq API with explicit total deadline, zero hidden SDK retries, and transient-only retry policy."""
    settings = get_settings()
    if not settings.groq_api_key:
        raise ValueError("GROQ_API_KEY is not set in .env")

    total_deadline = float(getattr(settings, "llm_timeout_seconds", 30.0) or 30.0)
    if deadline is None:
        deadline = time.monotonic() + total_deadline
    attempt_cap = int(max_attempts if max_attempts is not None else getattr(settings, "llm_max_attempts", 3) or 3)

    try:
        from groq import Groq
        try:
            client = Groq(api_key=settings.groq_api_key, max_retries=0)
        except TypeError:
            # Support test mocks like `lambda api_key: mock_client`
            client = Groq(api_key=settings.groq_api_key)
    except ImportError:
        from openai import OpenAI
        client = OpenAI(
            api_key=settings.groq_api_key,
            base_url="https://api.groq.com/openai/v1",
            max_retries=0,
        )

    last_err = None
    attempts = 0
    for model_name in ["openai/gpt-oss-120b", "qwen/qwen3.8-27b", "llama-3.3-70b-versatile"]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("AI request exceeded total deadline. Please try again.")
        if attempts >= attempt_cap:
            break

        attempts += 1
        try:
            response = client.chat.completions.create(
                model=model_name,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": message},
                ],
                temperature=0.1,
                timeout=round(remaining, 2),
            )
            return response.choices[0].message.content
        except Exception as e:
            logger.warning(f"Groq {model_name} attempt {attempts}/{attempt_cap} failed: {e}")
            last_err = e
            if not _is_transient_error(e) and "404" not in str(e).lower():
                raise
            continue

    if deadline - time.monotonic() <= 0:
        raise TimeoutError("AI request exceeded total deadline. Please try again.")
    raise last_err or RuntimeError("Groq failed within retry budget")


def _call_llm(system: str, message: str, deadline: Optional[float] = None) -> str:
    """
    Call LLM providers within a single shared total deadline and attempt cap.
    Retries only temporary/transient failures; permanent errors fail fast.
    """
    settings = get_settings()
    total_deadline = float(getattr(settings, "llm_timeout_seconds", 30.0) or 30.0)
    if deadline is None:
        deadline = time.monotonic() + total_deadline
    max_attempts = int(getattr(settings, "llm_max_attempts", 3) or 3)

    if not settings.gemini_api_key and not settings.groq_api_key:
        raise ValueError("No LLM API keys configured (GEMINI_API_KEY or GROQ_API_KEY)")

    attempts = 0
    last_err: Optional[Exception] = None

    # 1. Try Gemini models within deadline & attempt budget
    if settings.gemini_api_key:
        from google import genai
        from google.genai import types

        for model_name in ["gemini-3.5-flash-lite", "gemini-flash-latest", "gemini-2.0-flash-lite"]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("AI request exceeded total deadline. Please try again.")
            if attempts >= max_attempts:
                break

            attempts += 1
            timeout_ms = max(500, int(remaining * 1000))
            try:
                http_opts = types.HttpOptions(
                    timeout=timeout_ms,
                    retry_options=types.HttpRetryOptions(attempts=1),
                )
                client = genai.Client(api_key=settings.gemini_api_key, http_options=http_opts)
                response = client.models.generate_content(
                    model=model_name,
                    contents=message,
                    config=types.GenerateContentConfig(
                        system_instruction=system,
                        temperature=0.1,
                    ),
                )
                return response.text
            except Exception as e:
                logger.warning(f"Gemini {model_name} attempt {attempts}/{max_attempts} failed: {e}")
                last_err = e
                if not _is_transient_error(e) and "404" not in str(e).lower():
                    # Permanent error (e.g., invalid key / bad request) fails immediately unless Groq can run
                    break

    # 2. Fallback to Groq using remaining deadline & remaining attempt budget
    remaining_attempts = max(0, max_attempts - attempts)
    if settings.groq_api_key and remaining_attempts > 0:
        if deadline - time.monotonic() <= 0:
            raise TimeoutError("AI request exceeded total deadline. Please try again.")
        return _call_groq(system, message, deadline=deadline, max_attempts=remaining_attempts)

    if deadline - time.monotonic() <= 0 or isinstance(last_err, TimeoutError):
        raise TimeoutError("AI request exceeded total deadline. Please try again.")
    if last_err:
        raise last_err
    raise RuntimeError("AI request retry budget exhausted.")


def _call_gemini(system: str, message: str, deadline: Optional[float] = None) -> str:
    """Wrapper for backward compatibility - uses _call_llm with deadline and bounded retries."""
    return _call_llm(system, message, deadline=deadline)


def generate_dashboard(schema: str, prompt: str, history: list[dict]) -> dict:
    """Stage 1 — Generate SQL + chart specs within a shared total deadline."""
    settings = get_settings()
    deadline = time.monotonic() + float(getattr(settings, "llm_timeout_seconds", 30.0) or 30.0)
    message = _build_planner_message(schema, prompt, history)
    raw = _call_gemini(PLANNER_PROMPT, message, deadline=deadline)
    try:
        return _parse_response(raw)
    except json.JSONDecodeError:
        if deadline - time.monotonic() <= 1.0:
            return {"error": "AI request timed out before returning valid JSON. Please try again."}
        logger.warning("Stage 1 first parse failed, retrying once within remaining deadline...")
        retry = message + "\n\nIMPORTANT: Respond with ONLY valid JSON, no other text."
        raw2 = _call_gemini(PLANNER_PROMPT, retry, deadline=deadline)
        try:
            return _parse_response(raw2)
        except json.JSONDecodeError as e:
            logger.error(f"Stage 1 both parse attempts failed: {e}")
            return {"error": "AI returned an unparseable response. Please rephrase your question."}


def generate_insight(prompt: str, sql: str, rows: list[dict]) -> dict:
    """Stage 2 — Generate insight grounded in actual query results within total deadline."""
    settings = get_settings()
    deadline = time.monotonic() + float(getattr(settings, "llm_timeout_seconds", 30.0) or 30.0)
    sample = rows[:25] if len(rows) <= 25 else rows[:12] + rows[-12:]
    message = (
        f"BUSINESS QUESTION: {prompt}\n\n"
        f"SQL USED: {sql}\n\n"
        f"ACTUAL DATA ({len(rows)} total rows, showing up to 25):\n"
        f"{json.dumps(sample, default=str, indent=2)}"
    )
    raw = _call_gemini(INSIGHT_PROMPT, message, deadline=deadline)
    try:
        parsed = _parse_response(raw)
        return {
            "insight_summary": parsed.get("insight_summary", ""),
            "data_limitations": parsed.get("data_limitations") or None,
        }
    except json.JSONDecodeError as e:
        logger.warning(f"Stage 2 insight parse failed: {e}")
        return {"insight_summary": raw[:200], "data_limitations": None}
