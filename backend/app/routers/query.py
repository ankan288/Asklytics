import csv
import io
import logging
from fastapi import APIRouter, HTTPException, Depends, status
from fastapi.responses import StreamingResponse
from app.models.request_models import QueryRequest, ExportRequest
from app.models.response_models import (
    DashboardResponse,
    ChartSpec,
    ClarificationPayload,
    VerificationResult,
    AuditMetadata,
    ConsensusData,
)
from app.services import (
    session_service,
    schema_service,
    gemini_service,
    sql_service,
    ambiguity_service,
    chart_validator,
    state_manager,
    semantic_layer,
    consensus_service,
    claim_verifier,
)
from app.services.security import sanitize_error_message
from app.database.connection import assert_datasource_access
from app.middleware.auth import get_current_user

router = APIRouter(prefix="/query", tags=["query"])
logger = logging.getLogger(__name__)


@router.post("", response_model=DashboardResponse)
def query(
    body: QueryRequest,
    user_id: str = Depends(get_current_user),
):
    # 1. Enforce strict ownership & datasource binding on session + uploaded datasource
    try:
        assert_datasource_access(body.datasource_id, user_id)
        session = session_service.get_session(body.session_id, user_id=user_id)
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))

    if session is None:
        body.session_id = session_service.create_session(body.datasource_id, user_id=user_id)
    elif session.get("datasource_id") and session["datasource_id"] != body.datasource_id:
        if body.switch_datasource:
            session_service.rebind_session_datasource(body.session_id, body.datasource_id, user_id=user_id)
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Session datasource mismatch: session '{body.session_id}' is bound to datasource "
                    f"'{session['datasource_id']}', cannot query '{body.datasource_id}' without switching sessions."
                ),
            )

    # 2. Check for underspecified / ambiguous queries (Ambiguity Chips)
    if not body.skip_disambiguation:
        ambiguity_data = ambiguity_service.check_ambiguity(body.prompt)
        if ambiguity_data:
            return DashboardResponse(
                dashboard_title="Clarification Needed",
                insight_summary=ambiguity_data["question"],
                clarification=ClarificationPayload(**ambiguity_data),
                active_filters=state_manager.get_conversation_state(body.session_id).active_filters,
                follow_up_suggestions=[opt["label"] for opt in ambiguity_data["options"]],
            )

    # 3. Get history, owner-checked schema, explicit filter intents, and semantic definitions
    history = session_service.get_history(body.session_id)
    try:
        schema = schema_service.get_compact_schema(body.datasource_id, user_id=user_id)
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except ValueError as e:
        if body.datasource_id != "default":
            return DashboardResponse(
                error="This dataset is no longer available in memory (the server may have restarted). Please re-upload your CSV file."
            )
        return DashboardResponse(error=sanitize_error_message(str(e)))

    # Handle explicit/natural-language filter clearing BEFORE planning Stage 1
    state_manager.apply_prompt_filter_intents(body.session_id, body.prompt, body.clear_filters)

    state_ctx = state_manager.build_state_prompt_context(body.session_id)
    semantic_ctx = semantic_layer.format_semantic_prompt_context()
    enriched_prompt = body.prompt
    if state_ctx or semantic_ctx:
        enriched_prompt = f"{body.prompt}\n{state_ctx}\n{semantic_ctx}"

    # 4. Stage 1 — generate SQL + chart specs with deadline & retry limits
    try:
        ai_response = gemini_service.generate_dashboard(schema, enriched_prompt, history)
    except TimeoutError:
        return DashboardResponse(
            error="The AI analytics engine exceeded its response deadline. Please try again."
        )
    except ValueError as e:
        return DashboardResponse(error=sanitize_error_message(str(e)))
    except Exception as e:
        logger.error(f"AI Generation Error: {e}")
        return DashboardResponse(
            error="The AI analytics engine was unable to generate a valid query for this question. Please try rephrasing."
        )

    if "error" in ai_response and len(ai_response) == 1:
        return DashboardResponse(error=sanitize_error_message(ai_response["error"]))

    # 5. Execute SQL with AST safety, text bounds, authorizer, owner check & exact truncation count
    sql = ai_response.get("sql", "")
    telemetry = {}
    try:
        rows, telemetry = sql_service.execute_query_with_telemetry(
            sql,
            body.datasource_id,
            user_id=user_id,
            offset=body.offset,
        )
    except (PermissionError, ValueError, TimeoutError) as e:
        return DashboardResponse(
            sql=sql,
            dashboard_title=ai_response.get("dashboard_title", ""),
            error=sanitize_error_message(str(e)),
        )

    # 6. Stage 2 — generate insight grounded in actual query results
    insight_summary = ""
    data_limitations = None
    try:
        insight = gemini_service.generate_insight(body.prompt, sql, rows)
        insight_summary = insight.get("insight_summary", "")
        data_limitations = insight.get("data_limitations")
    except Exception as e:
        logger.warning(f"Insight generation failed (non-fatal): {e}")

    total_available = telemetry.get("total_rows_available", len(rows))
    is_truncated = bool(telemetry.get("truncated"))

    # Label partial previews explicitly whenever results are capped
    if is_truncated:
        truncation_notice = (
            f"Partial preview: showing {len(rows):,} of {total_available:,} matching rows "
            f"(preview ceiling: {telemetry.get('row_limit', 1000):,} rows). Export CSV for full rows."
        )
        data_limitations = f"{truncation_notice} {data_limitations}".strip() if data_limitations else truncation_notice

    # 6b. Claim-Level Verification Engine
    verification_result = None
    try:
        raw_verification = claim_verifier.verify_insight(insight_summary, rows, sql)
        verification_result = VerificationResult(**raw_verification)
    except Exception as e:
        logger.warning(f"Claim verification failed (non-fatal): {e}")

    # 7. Cross-Model Consensus Analysis
    consensus_res = consensus_service.compare_sql_semantics(sql)
    consensus_data = ConsensusData(**consensus_res.model_dump())

    # 8. VisEval Deterministic Chart Validation (separate KPI calculation from preview ceiling on truncated sets)
    raw_charts = ai_response.get("charts", [])
    sanitized_charts_raw, chart_corrections = chart_validator.validate_and_sanitize_charts(raw_charts, rows)

    if is_truncated:
        kpi_cols = [
            c["y_keys"][0]
            for c in sanitized_charts_raw
            if c.get("type", "").lower() == "kpi" and c.get("y_keys")
        ]
        if kpi_cols:
            try:
                exact_totals = sql_service.compute_exact_kpi_totals(sql, kpi_cols, body.datasource_id, user_id=user_id)
                for c in sanitized_charts_raw:
                    if c.get("type", "").lower() == "kpi" and c.get("y_keys"):
                        k = c["y_keys"][0]
                        if k in exact_totals:
                            c["data"] = [{"value": exact_totals[k]}]
                            chart_corrections.append(
                                f"KPI Exact Total: Computed '{k}' over all {total_available:,} matching rows independently of the 1,000-row preview limit."
                            )
            except Exception as e:
                logger.warning(f"Full-dataset KPI aggregation skipped: {e}")

    charts = [
        ChartSpec(
            id=c.get("id", f"chart-{i+1}"),
            type=c.get("type", "bar"),
            title=c.get("title", ""),
            data=c.get("data", rows),
            x_key=c.get("x_key"),
            y_keys=c.get("y_keys", []),
            z_key=c.get("z_key"),
            color_palette=c.get("color_palette", []),
        )
        for i, c in enumerate(sanitized_charts_raw)
    ]

    # 9. Persist multi-turn analytical state & session history to auth.db
    updated_state = state_manager.update_state_from_turn(body.session_id, body.prompt, sql)
    session_service.append_history(
        body.session_id,
        body.prompt,
        sql,
        [c.title for c in charts],
    )

    ast_meta = telemetry.get("ast_metadata", {})
    dynamic_assumptions = []
    if ast_meta.get("has_window_function"):
        dynamic_assumptions.append("Used SQL window functions for chronological/rank computation")
    if ast_meta.get("has_with_cte"):
        dynamic_assumptions.append("Synthesized query using Common Table Expressions (CTE)")
    if is_truncated:
        dynamic_assumptions.append(f"Preview limited to {len(rows):,} of {total_available:,} total matching rows")
    else:
        dynamic_assumptions.append(f"Complete result set bounded to {len(rows)} rows")
    dynamic_assumptions.append("Kernel-level read-only driver enforced")
    for corr in chart_corrections:
        dynamic_assumptions.append(corr)

    v_rate = verification_result.verification_rate if verification_result else 1.0
    has_contradiction = bool(verification_result and getattr(verification_result, "claims_contradictions", 0) > 0)
    confidence = (0.50 * v_rate) + 0.25 + (0.15 if rows else 0.05) + (0.0 if has_contradiction else 0.10)
    dynamic_confidence = round(max(0.10, min(0.99, confidence)), 2)

    audit_data = AuditMetadata(
        sanitized_sql=telemetry.get("sanitized_sql", sql),
        execution_time_ms=telemetry.get("execution_time_ms", 0.0),
        rows_scanned=telemetry.get("rows_scanned", len(rows)),
        total_rows_available=total_available,
        truncated=is_truncated,
        row_limit=telemetry.get("row_limit", 1000),
        is_read_only=telemetry.get("is_read_only", True),
        sql_dialect=telemetry.get("sql_dialect", "SQLite"),
        confidence_score=dynamic_confidence,
        assumptions=dynamic_assumptions,
        chart_corrections=chart_corrections,
        verification=verification_result,
        consensus=consensus_data,
    )

    return DashboardResponse(
        sql=telemetry.get("sanitized_sql", sql),
        dashboard_title=ai_response.get("dashboard_title", "Dashboard"),
        charts=charts,
        insight_summary=insight_summary,
        data_limitations=data_limitations,
        active_filters=updated_state.active_filters,
        follow_up_suggestions=ai_response.get("follow_up_suggestions", []),
        audit=audit_data,
        clarification=None,
        error=None,
    )


@router.post("/export")
def export_query_csv(
    body: ExportRequest,
    user_id: str = Depends(get_current_user),
):
    """Export full filtered results (beyond the 1,000-row UI preview limit) as a safe CSV download."""
    try:
        assert_datasource_access(body.datasource_id, user_id)
        session_service.assert_session_owner(body.session_id, user_id)
        rows, _ = sql_service.execute_query_with_telemetry(
            body.sql,
            body.datasource_id,
            user_id=user_id,
            max_limit=sql_service.MAX_EXPORT_LIMIT,
        )
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except (ValueError, TimeoutError) as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=sanitize_error_message(str(e)))

    buf = io.StringIO()
    if rows:
        writer = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    buf.seek(0)

    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="asklytics_export.csv"'},
    )
