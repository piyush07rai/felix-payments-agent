"""FastAPI application entrypoint for Payments Decline Analyst Agent."""

import asyncio
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Optional
from fastapi import FastAPI, File, UploadFile, Query, HTTPException, status
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from app.config import settings, save_settings_to_env
from app.audit_logging import get_recent_lifecycle_logs, clear_lifecycle_logs, log_lifecycle_event
from app.agent import analyst_agent
from app.investigation import investigation_manager
from app.database import (
    check_database_status,
    get_connection,
    get_gate_transaction_count,
    get_transaction_count,
    load_csv_data,
    clear_transactions,
    init_database,
    EXPECTED_COLUMNS,
)
from app.transit.ingest import load_smrc_workbook
from app.monitor import (
    build_anomaly_evidence_pack,
    detect_anomalies,
    firmware_health,
    gate_health,
    hourly_trend,
)
from app.security.approval import approval_store
from app.card_diagnosis import build_station_guidance, diagnose_card
from app.commuter_assistant import classify_station_problem, handle_assistant_message
from app.complaint_router import classify_complaints, list_complaints
from app.issuer_scorecard import get_issuer_declines_feed, get_issuer_scorecard
from app.transit.scorecard import build_scorecard, render_scorecard_html
from app.tools import (
    AVAILABLE_TOOLS,
    get_tool_execution_logs,
    SUPPORTED_METRICS,
    SUPPORTED_DIMENSIONS,
    RESPONSE_CODES_SPEC,
    VALID_CAUSE_CATEGORIES,
)
from app.evaluation import evaluator
from app.privacy import (
    get_global_privacy_status,
    GLOBAL_PRIVACY_AUDIT,
    PrivacyVault,
)
from app.integration import (
    CommonMessageRequest,
    CommonMessageResponse,
    common_message_processor,
    session_manager,
    integrations_router,
)
from app.slack import slack_router
from app.teams import teams_router
from app.security import security_router

# Configure logging
logging.basicConfig(
    level=getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("payments-decline-analyst")

app = FastAPI(
    title=settings.APP_NAME,
    description="Product Manager Portfolio: AI Agent for Payment Decline Investigation",
    version="1.0.0"
)

# Paths
BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"

# Mount static assets
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# Mount Slack Integration Router
app.include_router(slack_router)

# Mount Microsoft Teams Integration Router
app.include_router(teams_router)

# Mount Enterprise Integrations Dashboard Router (Phase 5)
app.include_router(integrations_router)

# Mount Enterprise Security, Governance & Human Approval Router (Phase 6)
app.include_router(security_router)


@app.on_event("startup")
async def on_startup():
    """Ensure database schema is ready and auto-seed demo data if empty."""
    init_database()
    try:
        if get_transaction_count() == 0:
            logger.info("Empty database detected on startup. Auto-seeding 5,000 demo transactions...")
            from scripts.seed_demo_data import generate_transactions
            csv_content = generate_transactions(count=5000)
            load_csv_data(csv_content, filename="auto_startup_seed.csv", replace=True)
            logger.info("Auto-seeded 5,000 demo transactions successfully.")
    except Exception as exc:
        logger.warning(f"Startup auto-seeding bypassed: {exc}")

    try:
        if get_gate_transaction_count() == 0:
            transit_xlsx = BASE_DIR / "data" / "raw" / "SMRC_Case_Study_Dataset.xlsx"
            if transit_xlsx.exists():
                logger.info("Empty gate_transactions table detected on startup. Auto-seeding SMRC workbook...")
                load_smrc_workbook(transit_xlsx)
    except Exception as exc:
        logger.warning(f"Startup transit auto-seeding bypassed: {exc}")


@app.get("/", response_class=FileResponse)
async def serve_index():
    """Serve the single-page dashboard shell."""
    index_file = STATIC_DIR / "index.html"
    if index_file.exists():
        return FileResponse(index_file)
    return JSONResponse(
        status_code=404,
        content={"message": "Frontend index.html not found"}
    )


@app.get("/health")
async def root_health_check():
    """Standard Kubernetes / Load Balancer health check."""
    return {"status": "ok", "app": settings.APP_NAME}


@app.get("/api/health")
async def health_check():
    """Return application system and integration health status."""
    db_status = check_database_status()
    return {
        "status": "healthy",
        "app_name": settings.APP_NAME,
        "environment": settings.APP_ENV,
        "gemini": analyst_agent.get_status(),
        "database": db_status,
        "privacy_shield": {
            "status": "active",
            "mode": "zero_pii_decoupled",
            "enforced": True
        },
        "integration_layer": {
            "status": "active",
            "supported_platforms": ["slack", "teams", "web", "api"],
            "active_sessions": len(session_manager.list_sessions())
        }
    }


@app.get("/api/system/status")
async def system_status():
    """Return overview status of application subsystems."""
    db_status = check_database_status()
    return {
        "agent": analyst_agent.get_status(),
        "database": db_status,
        "data_ready": db_status["dataset_loaded"],
        "privacy_shield": {
            "status": "active",
            "mode": "zero_pii_decoupled",
            "total_scrubs": len(GLOBAL_PRIVACY_AUDIT)
        },
        "integration_layer": {
            "status": "active",
            "active_sessions": len(session_manager.list_sessions())
        },
        "message": "Ready for investigation (Zero-PII Decoupling Active)" if db_status["dataset_loaded"] else "No transaction dataset loaded. Upload a CSV file to begin."
    }


# ==========================================
# Block 2: Data Loading & Management APIs
# ==========================================

@app.get("/api/data/status")
async def get_data_status():
    """Return current dataset loading and database status."""
    return check_database_status()


@app.post("/api/data/upload")
async def upload_transactions(
    file: UploadFile = File(...),
    replace: bool = Query(False, description="Reset database before loading (Demo Reset Mode). Default is false (Financial Append-Only).")
):
    """Upload, validate, and load transaction CSV data into SQLite.
    
    Defaults to Append-Only ingestion (financial immutability).
    If replace=True, performs an explicit demo environment reset before loading.
    """
    filename = file.filename or "uploaded.csv"
    if not filename.lower().endswith(".csv"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "success": False,
                "message": "Invalid file format. Only .csv files are supported.",
                "rows_loaded": 0,
                "errors": [f"File '{filename}' does not have a .csv extension."]
            }
        )

    try:
        raw_bytes = await file.read()
        if not raw_bytes:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "success": False,
                    "message": "The uploaded file is empty (0 bytes).",
                    "rows_loaded": 0,
                    "errors": ["Uploaded file is 0 bytes."]
                }
            )

        try:
            content = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            content = raw_bytes.decode("latin-1")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "success": False,
                "message": f"Failed to read file content: {str(exc)}",
                "rows_loaded": 0,
                "errors": [str(exc)]
            }
        )

    result = load_csv_data(content, filename=filename, replace=replace)

    if not result.get("success", False):
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=result
        )

    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content=result
    )


@app.delete("/api/data/clear")
async def clear_data():
    """Clear all loaded transactions and reset database for the next demo presentation."""
    clear_transactions()
    return {
        "success": True,
        "message": "Demo database reset successfully. Immutability protections re-armed for next presentation."
    }


@app.post("/api/data/seed")
async def seed_data(
    count: int = Query(5000, ge=100, le=50000, description="Number of synthetic transactions to generate"),
    replace: bool = Query(True, description="Replace existing dataset or append")
):
    """Seed synthetic enterprise transactions showcasing normal baselines and decline anomalies."""
    try:
        from scripts.seed_demo_data import generate_transactions
        csv_content = generate_transactions(count=count)
        result = load_csv_data(csv_content, filename="synthetic_seed.csv", replace=replace)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={
                "success": True,
                "message": f"Successfully seeded {result.get('rows_loaded', count)} transactions with decline anomaly cohorts.",
                "rows_loaded": result.get("rows_loaded", 0),
                "details": result
            }
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"success": False, "message": f"Seeding failed: {str(exc)}"}
        )


def _find_default_transit_workbook() -> Optional[Path]:
    """Locate the SMRC .xlsx workbook in data/raw/."""
    raw_dir = BASE_DIR / "data" / "raw"
    preferred = raw_dir / "SMRC_Case_Study_Dataset.xlsx"
    if preferred.exists():
        return preferred
    if raw_dir.exists():
        candidates = sorted(raw_dir.glob("*.xlsx"))
        if candidates:
            return candidates[0]
    return None


@app.post("/api/transit/upload")
async def upload_transit_workbook(
    file: UploadFile = File(...),
    replace: bool = Query(True, description="Replace existing transit tables before loading")
):
    """Upload and ingest an SMRC .xlsx workbook into transit tables."""
    filename = file.filename or "transit_dataset.xlsx"
    if not filename.lower().endswith(".xlsx"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"success": False, "message": "Only .xlsx workbooks are supported."}
        )

    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"success": False, "message": "Uploaded .xlsx file is empty."}
        )

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as tmp:
            tmp.write(raw_bytes)
            tmp_path = tmp.name
        stats = load_smrc_workbook(tmp_path, replace=replace)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={
                "success": True,
                "filename": filename,
                "stats": stats,
            }
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"success": False, "message": str(exc)}
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"success": False, "message": f"Transit workbook ingestion failed: {str(exc)}"}
        )
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)


@app.post("/api/transit/seed")
async def seed_transit_data(
    replace: bool = Query(True, description="Replace existing transit tables before loading")
):
    """Load the SMRC .xlsx workbook from data/raw/ into transit tables."""
    workbook_path = _find_default_transit_workbook()
    if workbook_path is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"success": False, "message": "No .xlsx workbook found in data/raw/."}
        )
    try:
        stats = load_smrc_workbook(workbook_path, replace=replace)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={
                "success": True,
                "filename": workbook_path.name,
                "stats": stats,
            }
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"success": False, "message": f"Transit seeding failed: {str(exc)}"}
        )



# ==========================================
# Block 3: Agent Tools APIs
# ==========================================

@app.get("/api/tools")
async def list_tools():
    """List available agent tools and their specification."""
    tools_info = []
    for tool_fn in AVAILABLE_TOOLS:
        tools_info.append({
            "name": tool_fn.__name__,
            "description": (tool_fn.__doc__ or "").strip().split("\n\n")[0],
        })

    return {
        "tools_count": len(AVAILABLE_TOOLS),
        "tools": tools_info,
        "supported_response_codes": list(RESPONSE_CODES_SPEC.keys()),
        "supported_metrics": SUPPORTED_METRICS,
        "supported_dimensions": SUPPORTED_DIMENSIONS,
        "valid_cause_categories": VALID_CAUSE_CATEGORIES
    }


@app.get("/api/tools/logs")
async def get_tool_logs(limit: int = Query(50, ge=1, le=200)):
    """Retrieve recent agent tool execution logs."""
    logs = get_tool_execution_logs(limit=limit)
    return {
        "count": len(logs),
        "logs": logs
    }


# ==========================================
# Block 4: Gemini Investigation Agent APIs
# ==========================================

class ChatRequest(BaseModel):
    message: Optional[str] = Field(None, description="User prompt or question")
    question: Optional[str] = Field(None, description="Alternative field for user question")
    max_steps: Optional[int] = Field(15, ge=1, le=15, description="Max reasoning/tool steps")
    domain: str = Field("payments", description="Investigation domain: 'payments' or 'transit'")


class InvestigateRequest(BaseModel):
    objective: Optional[str] = Field(None, description="Custom objective for decline investigation")
    max_steps: Optional[int] = Field(15, ge=1, le=15, description="Max reasoning/tool steps")
    domain: str = Field("payments", description="Investigation domain: 'payments' or 'transit'")


async def stream_investigation_events(query: str, mode: str = "chat", max_steps: int = 15, domain: str = "payments"):
    """Asynchronous generator yielding real-time SSE progress events to the browser."""
    queue: asyncio.Queue = asyncio.Queue()
    loop = asyncio.get_running_loop()

    def sync_event_callback(event: dict):
        try:
            loop.call_soon_threadsafe(queue.put_nowait, event)
        except Exception as e:
            logger.debug("Queue error in SSE streaming: %s", e)

    async def run_agent_in_thread():
        try:
            if mode == "investigate":
                res = await asyncio.to_thread(
                    investigation_manager.run_investigation,
                    objective=query,
                    max_steps=max_steps,
                    event_callback=sync_event_callback,
                    domain=domain,
                )
            else:
                res = await asyncio.to_thread(
                    investigation_manager.run_chat,
                    message=query,
                    max_steps=max_steps,
                    event_callback=sync_event_callback,
                    domain=domain,
                )
            loop.call_soon_threadsafe(queue.put_nowait, {"type": "completed_payload", "payload": res})
        except Exception as exc:
            logger.exception("Error in agent thread execution: %s", exc)
            loop.call_soon_threadsafe(queue.put_nowait, {
                "type": "tool_error",
                "stage": "facing_error",
                "status": "ERROR",
                "message": f"Execution error: {str(exc)}",
                "error": str(exc)
            })
        finally:
            loop.call_soon_threadsafe(queue.put_nowait, None)

    task = asyncio.create_task(run_agent_in_thread())

    while True:
        item = await queue.get()
        if item is None:
            break
        yield f"data: {json.dumps(item)}\n\n"
        await asyncio.sleep(0.01)

    await task


@app.post("/api/chat")
async def chat_with_agent(
    req: ChatRequest,
    stream: bool = Query(True, description="Stream live investigation events via Server-Sent Events")
):
    """Run interactive question against the Decline Analyst Agent (payments or transit)."""
    clean_domain = (req.domain or "payments").strip().lower()
    if clean_domain not in ("payments", "transit"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported domain. Must be 'payments' or 'transit'."
        )

    has_data = get_gate_transaction_count() > 0 if clean_domain == "transit" else get_transaction_count() > 0
    if not has_data:
        err_msg = (
            "No transit gate dataset loaded. Upload an SMRC .xlsx workbook or call /api/transit/seed."
            if clean_domain == "transit"
            else "No transaction dataset loaded. Upload a CSV file to begin."
        )
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={
                "error": err_msg,
                "message": err_msg,
                "domain": clean_domain,
                "investigation_status": "no_data",
                "response": err_msg,
                "tool_activity": [],
                "disclaimer": "Demo using synthetic data. Recommendations are not executed."
            }
        )

    user_query = req.message or req.question
    if not user_query or not user_query.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A 'message' or 'question' field is required."
        )

    steps = req.max_steps or 15

    if stream:
        return StreamingResponse(
            stream_investigation_events(query=user_query.strip(), mode="chat", max_steps=steps, domain=clean_domain),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no"
            }
        )

    result = investigation_manager.run_chat(message=user_query.strip(), max_steps=steps, domain=clean_domain)
    return result


@app.post("/api/investigate")
async def run_investigation(
    req: InvestigateRequest = InvestigateRequest(),
    stream: bool = Query(True, description="Stream live investigation events via Server-Sent Events")
):
    """Run structured decline investigation using the agent (payments or transit)."""
    clean_domain = (req.domain or "payments").strip().lower()
    if clean_domain not in ("payments", "transit"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported domain. Must be 'payments' or 'transit'."
        )

    has_data = get_gate_transaction_count() > 0 if clean_domain == "transit" else get_transaction_count() > 0
    if not has_data:
        err_msg = (
            "No transit gate dataset loaded. Upload an SMRC .xlsx workbook or call /api/transit/seed."
            if clean_domain == "transit"
            else "No transaction dataset loaded. Upload a CSV file to begin."
        )
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={
                "error": err_msg,
                "message": err_msg,
                "domain": clean_domain,
                "investigation_status": "no_data",
                "findings": [],
                "evidence": [],
                "tool_activity": [],
                "runtime": 0.0,
                "disclaimer": "Demo using synthetic data. Recommendations are not executed."
            }
        )

    steps = req.max_steps or 15
    default_obj = (
        "Perform a comprehensive NCMC transit gate decline investigation across media types, gate firmware, issuer banks, first taps, and pending top-ups."
        if clean_domain == "transit"
        else "Perform comprehensive decline anomaly investigation across networks, issuers, channels, and response codes."
    )
    obj = req.objective or default_obj

    if stream:
        return StreamingResponse(
            stream_investigation_events(query=obj, mode="investigate", max_steps=steps, domain=clean_domain),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no"
            }
        )

    result = investigation_manager.run_investigation(objective=req.objective, max_steps=steps, domain=clean_domain)
    return result


@app.get("/api/investigate/history")
async def get_investigation_history():
    """Retrieve history of completed decline investigations."""
    return {
        "count": len(investigation_manager.history),
        "investigations": investigation_manager.list_investigations()
    }


@app.get("/api/investigate/{investigation_id}")
async def get_investigation_detail(investigation_id: str):
    """Retrieve full details of a specific investigation run."""
    inv = investigation_manager.get_investigation(investigation_id)
    if not inv:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Investigation with ID '{investigation_id}' not found."
        )
    return inv


# ==========================================
# Block 5: Overview Analytics
# ==========================================

@app.get("/api/analytics/overview")
async def get_overview_analytics():
    """Calculate actual summary KPIs and chart aggregations from transactions database."""
    total_txns = get_transaction_count()
    if total_txns == 0:
        return {
            "dataset_loaded": False,
            "transaction_count": 0,
            "message": "No transaction dataset loaded. Upload a CSV file to begin.",
            "metrics": None,
            "charts": None
        }

    try:
        with get_connection(read_only=True) as conn:
            cursor = conn.cursor()

            # 1. High-level KPI metrics
            kpi_query = """
                SELECT
                    COUNT(*) as total,
                    SUM(CASE WHEN response_code = '00' THEN 1 ELSE 0 END) as approved,
                    SUM(CASE WHEN response_code != '00' THEN 1 ELSE 0 END) as declined,
                    SUM(CASE WHEN response_code IN ('91', '96') THEN 1 ELSE 0 END) as technical,
                    SUM(CASE WHEN response_code IN ('05', '51') OR (response_code != '00' AND response_code NOT IN ('91', '96')) THEN 1 ELSE 0 END) as business
                FROM transactions;
            """
            cursor.execute(kpi_query)
            row = cursor.fetchone()
            tot = int(row["total"])
            appr = int(row["approved"] or 0)
            decl = int(row["declined"] or 0)
            tech = int(row["technical"] or 0)
            biz = int(row["business"] or 0)

            appr_rate = round(appr * 100.0 / tot, 2) if tot > 0 else 0.0
            decl_rate = round(decl * 100.0 / tot, 2) if tot > 0 else 0.0
            tech_rate = round(tech * 100.0 / tot, 2) if tot > 0 else 0.0
            biz_rate = round(biz * 100.0 / tot, 2) if tot > 0 else 0.0

            # 2. Approval rate over time
            time_query = """
                SELECT
                    SUBSTR(ts, 1, 13) as time_bucket,
                    COUNT(*) as volume,
                    ROUND(100.0 * SUM(CASE WHEN response_code = '00' THEN 1 ELSE 0 END) / COUNT(*), 2) as approval_rate
                FROM transactions
                GROUP BY time_bucket
                ORDER BY time_bucket ASC
                LIMIT 30;
            """
            cursor.execute(time_query)
            time_rows = [dict(r) for r in cursor.fetchall()]

            # 3. Response-code distribution
            code_query = """
                SELECT
                    response_code,
                    COUNT(*) as count
                FROM transactions
                GROUP BY response_code
                ORDER BY count DESC
                LIMIT 8;
            """
            cursor.execute(code_query)
            code_rows = [dict(r) for r in cursor.fetchall()]

            # 4. Approval rate by network
            network_query = """
                SELECT
                    COALESCE(network, 'Unknown') as network,
                    COUNT(*) as volume,
                    ROUND(100.0 * SUM(CASE WHEN response_code = '00' THEN 1 ELSE 0 END) / COUNT(*), 2) as approval_rate
                FROM transactions
                GROUP BY network
                ORDER BY volume DESC;
            """
            cursor.execute(network_query)
            network_rows = [dict(r) for r in cursor.fetchall()]

            # 5. Approval rate by channel
            channel_query = """
                SELECT
                    COALESCE(channel, 'Unknown') as channel,
                    COUNT(*) as volume,
                    ROUND(100.0 * SUM(CASE WHEN response_code = '00' THEN 1 ELSE 0 END) / COUNT(*), 2) as approval_rate
                FROM transactions
                GROUP BY channel
                ORDER BY volume DESC;
            """
            cursor.execute(channel_query)
            network_rows_channel = [dict(r) for r in cursor.fetchall()]

            return {
                "dataset_loaded": True,
                "transaction_count": tot,
                "metrics": {
                    "total_transactions": tot,
                    "approval_rate": appr_rate,
                    "decline_rate": decl_rate,
                    "technical_failure_rate": tech_rate,
                    "business_decline_rate": biz_rate
                },
                "charts": {
                    "approval_over_time": time_rows,
                    "response_code_distribution": code_rows,
                    "approval_by_network": network_rows,
                    "approval_by_channel": network_rows_channel
                }
            }
    except Exception as exc:
        logger.exception("Error calculating overview analytics")
        return {
            "dataset_loaded": True,
            "error": str(exc),
            "metrics": None,
            "charts": None
        }


# ==========================================
# Block 6: Evaluation & Ground Truth APIs
# ==========================================

class ModelConfigRequest(BaseModel):
    provider: Optional[str] = Field(None, description="'gemini', 'openai', 'anthropic', or 'fallback'")
    model: Optional[str] = Field(None, description="Model identifier (e.g. gemini-3.5-flash-lite, gpt-4o-mini, claude-opus-5-5)")
    enable_failover: Optional[bool] = Field(None, description="Enable automatic failover across providers")


class EvaluateRequest(BaseModel):
    investigation_id: Optional[str] = Field(None, description="Optional ID of specific investigation to evaluate")
    domain: Optional[str] = Field(None, description="Optional domain ('payments' or 'transit')")


@app.get("/api/config/model")
async def get_agent_model():
    """Return active provider, models, and failover status."""
    st = analyst_agent.get_status()
    return {
        "provider": analyst_agent.provider,
        "model": st["model"],
        "gemini_model": analyst_agent.model_name,
        "openai_model": analyst_agent.openai_model,
        "anthropic_model": analyst_agent.anthropic_model,
        "enable_failover": analyst_agent.enable_failover,
        "gemini_configured": st["gemini_configured"],
        "openai_configured": st["openai_configured"],
        "anthropic_configured": st["anthropic_configured"],
        "supported_providers": [
            {
                "id": "gemini",
                "name": "Google Gemini",
                "default_model": "gemini-3.5-flash-lite",
                "models": ["gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-2.5-flash", "gemini-1.5-pro"],
                "configured": st["gemini_configured"],
            },
            {
                "id": "openai",
                "name": "OpenAI ChatGPT",
                "default_model": "gpt-4o-mini",
                "models": ["gpt-4o-mini", "gpt-4o", "gpt-4-turbo"],
                "configured": st["openai_configured"],
            },
            {
                "id": "anthropic",
                "name": "Claude Opus 5.5 (Anthropic)",
                "default_model": "claude-opus-5-5",
                "models": ["claude-opus-5-5"],
                "configured": st["anthropic_configured"],
                "disabled_hint": None if st["anthropic_configured"] else "Add ANTHROPIC_API_KEY in Render to enable",
            },
            {
                "id": "fallback",
                "name": "Autonomous Local SQL Engine (Offline)",
                "default_model": "local-analytical-engine",
                "models": ["local-analytical-engine"],
                "configured": True,
            }
        ]
    }


@app.post("/api/config/model")
async def update_agent_model(req: ModelConfigRequest):
    """Dynamically update active provider, model, and failover settings."""
    provider = (req.provider or analyst_agent.provider).lower()
    model = (req.model or "").strip()

    save_dict = {}
    if req.enable_failover is not None:
        analyst_agent.enable_failover = req.enable_failover
        settings.ENABLE_AUTO_FAILOVER = req.enable_failover
        save_dict["ENABLE_AUTO_FAILOVER"] = req.enable_failover

    if req.provider:
        try:
            analyst_agent.set_provider(provider, model=model or None, enable_failover=req.enable_failover)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
        settings.ACTIVE_PROVIDER = provider
        save_dict["ACTIVE_PROVIDER"] = provider

    if model:
        if provider == "gemini":
            analyst_agent.model_name = model
            settings.GEMINI_MODEL = model
            save_dict["GEMINI_MODEL"] = model
        elif provider == "openai":
            analyst_agent.openai_model = model
            analyst_agent.openai_client.model_name = model
            settings.OPENAI_MODEL = model
            save_dict["OPENAI_MODEL"] = model
        elif provider == "anthropic":
            analyst_agent.anthropic_model = model
            analyst_agent.anthropic_client.model_name = model
            settings.ANTHROPIC_MODEL = model
            save_dict["ANTHROPIC_MODEL"] = model

    if save_dict:
        try:
            save_settings_to_env(save_dict)
        except Exception:
            pass

    st = analyst_agent.get_status()
    log_lifecycle_event(
        "ADMIN_CONFIG",
        f"Admin updated active AI model: Provider={provider}, Model={st['model']}, Failover={analyst_agent.enable_failover}",
        {"provider": provider, "model": st["model"], "failover": analyst_agent.enable_failover}
    )

    return {
        "success": True,
        "message": f"Active AI routing updated to {provider} ({st['model']}).",
        "provider": analyst_agent.provider,
        "model": st["model"],
        "enable_failover": analyst_agent.enable_failover
    }


@app.get("/api/logs")
async def get_system_lifecycle_logs(limit: int = 100, category: Optional[str] = None):
    """Retrieve structured real-time lifecycle logs (Slack ingress, LLM calls, back-and-forth tool calls, failovers)."""
    return {
        "success": True,
        "count": len(get_recent_lifecycle_logs(limit=limit, category=category)),
        "logs": get_recent_lifecycle_logs(limit=limit, category=category)
    }


@app.delete("/api/logs")
async def clear_system_lifecycle_logs():
    """Clear in-memory lifecycle logs."""
    clear_lifecycle_logs()
    return {"success": True, "message": "Lifecycle logs cleared."}


@app.post("/api/ground-truth/upload")
async def upload_ground_truth(file: UploadFile = File(...)):
    """Upload, validate, and store ground_truth.json for evaluation benchmark isolation."""
    filename = file.filename or "ground_truth.json"
    if not filename.lower().endswith(".json"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid file format. Ground truth file must have a .json extension."
        )

    try:
        raw_bytes = await file.read()
        if not raw_bytes:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Uploaded ground-truth file is empty."
            )
        content = raw_bytes.decode("utf-8")
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Failed to read file: {str(exc)}"
        )

    res = evaluator.save_ground_truth(content)
    if not res.get("success", False):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=res.get("message", "Validation error")
        )

    return res


@app.post("/api/evaluate")
async def run_evaluation(req: EvaluateRequest = EvaluateRequest()):
    """Evaluate completed agent findings against uploaded ground-truth benchmarks."""
    target_inv = None
    if req.investigation_id:
        target_inv = investigation_manager.get_investigation(req.investigation_id)
        if not target_inv:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Investigation with ID '{req.investigation_id}' not found."
            )
    elif investigation_manager.history:
        if req.domain:
            wanted = req.domain.strip().lower()
            matching = [
                inv for inv in investigation_manager.history.values()
                if (inv.get("domain") or "payments").lower() == wanted
            ]
            if matching:
                target_inv = matching[-1]
        if target_inv is None:
            latest_id = list(investigation_manager.history.keys())[-1]
            target_inv = investigation_manager.history[latest_id]

    clean_domain = (req.domain or (target_inv.get("domain") if target_inv else None) or "payments").strip().lower()

    if not evaluator.is_ground_truth_available(domain=clean_domain):
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={
                "evaluation_status": "unavailable",
                "domain": clean_domain,
                "message": "Evaluation unavailable. Upload the ground-truth file to evaluate the investigation.",
                "metrics": None
            }
        )

    if not target_inv:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={
                "evaluation_status": "no_investigation",
                "domain": clean_domain,
                "message": "No completed investigation found. Please run an investigation before evaluating.",
                "metrics": None
            }
        )

    eval_result = evaluator.evaluate_investigation(target_inv, domain=clean_domain)
    return eval_result


@app.get("/api/evaluation")
async def get_evaluation_status(domain: str = Query("payments", description="'payments' or 'transit'")):
    """Return actual evaluation metrics or availability status."""
    clean_domain = (domain or "payments").strip().lower()
    if not evaluator.is_ground_truth_available(domain=clean_domain):
        return {
            "evaluation_status": "unavailable",
            "domain": clean_domain,
            "message": "Evaluation unavailable. Upload the ground-truth file to evaluate the investigation.",
            "metrics": None
        }

    return evaluator.get_summary_metrics(domain=clean_domain)


# ==========================================
# Block 7: Zero-PII Privacy & Decoupling APIs
# ==========================================

class PrivacyTestRequest(BaseModel):
    text: str = Field(..., description="Sample text or prompt containing PII (emails, cards, transaction IDs) to test")


@app.get("/api/privacy/status")
async def get_privacy_status():
    """Return active Zero-PII Shield configuration, deny-list, and operational metrics."""
    return get_global_privacy_status()


@app.get("/api/privacy/audit")
async def get_privacy_audit_logs(limit: int = Query(50, ge=1, le=200)):
    """Retrieve recent privacy redaction and surrogate tokenization audit records."""
    logs = list(GLOBAL_PRIVACY_AUDIT)[-limit:]
    return {
        "count": len(logs),
        "audit_logs": logs
    }


@app.post("/api/privacy/test")
async def test_privacy_decoupling(req: PrivacyTestRequest):
    """Interactive diagnostic endpoint to demonstrate the two-way decoupling vault in real-time.

    Shows:
    1. Raw user input.
    2. Sanitized text passed to the LLM (Zero-PII).
    3. Allocated surrogate tokens.
    4. Rehydrated output returned to the human user.
    """
    sample_text = req.text.strip()
    if not sample_text:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Text field cannot be empty.")

    test_vault = PrivacyVault(session_id="diagnostic_test")
    sanitized_prompt = test_vault.tokenize_text(sample_text, source="diagnostic_test")
    rehydrated_text = test_vault.rehydrate_text(sanitized_prompt)

    return {
        "success": True,
        "original_text": sample_text,
        "sanitized_for_llm": sanitized_prompt,
        "rehydrated_for_user": rehydrated_text,
        "tokens_created": test_vault.counters,
        "token_mapping": test_vault.token_to_real,
        "audit_records": test_vault.audit_log,
        "shield_active": True
    }


# ==========================================
# Block 8: Common Enterprise Messaging APIs (Phase 2)
# ==========================================

@app.post("/api/integration/message", response_model=CommonMessageResponse)
async def process_integration_message(req: CommonMessageRequest):
    """Universal messaging integration ingress for Slack, Microsoft Teams, Web, and API platforms.

    Connects incoming normalized platform requests to Felix, maintains isolated session context,
    runs the agent with existing tools, and returns multi-platform payloads (Block Kit, Adaptive Cards).
    """
    return await common_message_processor.process_message_async(req)


@app.get("/api/integration/sessions")
async def list_integration_sessions(workspace_id: Optional[str] = Query(None, description="Optional workspace filter")):
    """List active multi-turn conversational sessions across messaging platforms."""
    sessions = session_manager.list_sessions(workspace_id=workspace_id)
    return {
        "count": len(sessions),
        "sessions": sessions
    }


@app.get("/api/integration/sessions/{session_id:path}")
async def get_integration_session_detail(session_id: str):
    """Retrieve full conversational history and findings for a specific session."""
    session = session_manager.get_session(session_id)
    if not session:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Session with ID '{session_id}' not found."
        )
    return session.to_dict()


@app.delete("/api/integration/sessions/{session_id:path}")
async def clear_integration_session(session_id: str):
    """Reset or clear a conversation session."""
    cleared = session_manager.clear_session(session_id)
    if not cleared:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Session with ID '{session_id}' not found."
        )
    return {
        "success": True,
        "message": f"Session '{session_id}' successfully cleared."
    }


# ==========================================
# Block 9: Felix Transit Ops Monitoring APIs (Phase 3)
# ==========================================

@app.get("/api/ops/gates")
async def get_ops_gates(media: str = Query("NCMC", description="Transit media type filter")):
    """Return per-gate health metrics and NCMC vs other-media summary KPIs."""
    return gate_health(media=media)


@app.get("/api/ops/firmware")
async def get_ops_firmware(media: str = Query("NCMC", description="Transit media type filter")):
    """Return per-firmware health metrics plus median and p10 tap durations."""
    return firmware_health(media=media)


@app.get("/api/ops/trend")
async def get_ops_trend(media: str = Query("NCMC", description="Transit media type filter")):
    """Return hourly decline trend split into peak (07-10, 17-20) vs off-peak."""
    return hourly_trend(media=media)


@app.get("/api/ops/anomalies")
async def get_ops_anomalies():
    """Return deterministic NCMC cohort decline anomalies."""
    alerts = detect_anomalies()
    return {
        "count": len(alerts),
        "anomalies": alerts,
    }


@app.post("/api/ops/anomalies/{anomaly_id}/ticket")
async def draft_vendor_ticket(anomaly_id: str):
    """Build a SQL evidence pack for an anomaly, draft a defect description, and store a governed proposal."""
    alerts = detect_anomalies()
    anomaly = next((a for a in alerts if a["id"] == anomaly_id), None)
    if anomaly is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Anomaly '{anomaly_id}' not found."
        )

    evidence_pack = build_anomaly_evidence_pack(anomaly)
    defect_description, generated_by = analyst_agent.generate_defect_description(evidence_pack)

    proposal = approval_store.create_proposal(
        title=f"Vendor Defect Ticket: {anomaly['decline_code']} ({anomaly['cohort']})",
        action_type="vendor_defect_ticket",
        problem=(
            f"{anomaly['cohort']} shows {anomaly['cohort_rate']}% {anomaly['decline_code']} "
            f"vs {anomaly['fleet_rate']}% fleet ({anomaly['ratio']}x across {anomaly['taps']} NCMC taps)"
        ),
        evidence=json.dumps(evidence_pack),
        likely_cause=defect_description,
        expected_impact=f"Address {anomaly['declines']} {anomaly['decline_code']} declines",
        recommended_action=defect_description,
        suggested_owner=anomaly["owner"],
        priority="P0 - Critical" if anomaly["severity"] == "high" else "P1 - High",
    )

    return {
        "success": True,
        "anomaly_id": anomaly_id,
        "generated_by": generated_by,
        "defect_description": defect_description,
        "evidence_pack": evidence_pack,
        "proposal": proposal,
    }


# ==========================================
# Block 10: Station Staff & Commuter Assistant APIs (Phase 4)
# ==========================================

class StationActionRequest(BaseModel):
    card_suffix: str = Field(..., description="Last 4 characters or masked card_ref")
    action_type: str = Field(..., description="create_transit_service | push_pending_topup | issue_one_journey_pass")
    station: str = Field("Sagar Central", description="Station where staff queued the action")
    gate_id: Optional[str] = Field(None, description="Gate ID if known")
    staff_id: str = Field("staff_counter_01", description="Station staff identifier")


class StationClassifyRequest(BaseModel):
    text: str = Field(..., description="Free-text problem description from station staff")


class AssistantMessageRequest(BaseModel):
    session_id: str = Field("default", description="Commuter chat session identifier")
    text: str = Field(..., description="Commuter message text")


@app.get("/api/station/card/{suffix}")
async def get_station_card_diagnosis(suffix: str):
    """Diagnose an NCMC card by last 4 characters and return scripts, SLA contact, and allowed actions."""
    diag = diagnose_card(suffix)
    return build_station_guidance(diag)


@app.post("/api/station/action")
async def queue_station_action(req: StationActionRequest):
    """Create a PENDING_HUMAN_APPROVAL proposal for a station staff card/pass action (execution_locked=true)."""
    allowed_types = {
        "create_transit_service": "Create transit service",
        "push_pending_topup": "Push pending top-up to card",
        "issue_one_journey_pass": "Issue one-journey pass",
    }
    if req.action_type not in allowed_types:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported action_type '{req.action_type}'. Allowed: {list(allowed_types.keys())}",
        )

    diag = diagnose_card(req.card_suffix)
    real_ref = diag.get("card_ref") or f"XXXX{req.card_suffix[-4:].upper()}"
    vault = PrivacyVault(session_id="station_action")
    card_token = vault.get_or_create_token("CARD_REF", real_ref, masked_preview=real_ref, source="station_action")
    gate_label = req.gate_id or diag.get("latest_gate") or "Counter"

    proposal = approval_store.create_proposal(
        title=f"{allowed_types[req.action_type]} — {req.station} ({card_token})",
        action_type=req.action_type,
        problem=f"Station {req.station}, Gate {gate_label}, Card {card_token}: verdict '{diag.get('verdict', 'unresolved')}'",
        evidence=json.dumps({
            "station": req.station,
            "gate_id": gate_label,
            "card_token": card_token,
            "staff_id": req.staff_id,
            "latest_decline_code": diag.get("latest_decline_code"),
        }),
        likely_cause=(diag.get("latest_decline") or {}).get("plain_reason_en") or "Station staff manual intervention requested.",
        recommended_action=f"{allowed_types[req.action_type]} at {req.station} (Gate {gate_label}) for {card_token} by {req.staff_id}.",
        created_by=req.staff_id,
        suggested_owner=(diag.get("latest_decline") or {}).get("owner") or "SMRC",
        priority="P1 - High",
    )

    return {
        "success": True,
        "message": "Queued for approval",
        "proposal_id": proposal["proposal_id"],
        "status": proposal["status"],
        "execution_locked": proposal["execution_locked"],
        "card_token": card_token,
        "proposal": proposal,
    }


@app.post("/api/station/classify")
async def classify_station_issue(req: StationClassifyRequest):
    """Stretch endpoint: classify free-text problem into the most likely decline_code via PrivacyVault."""
    try:
        return classify_station_problem(req.text)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@app.post("/api/assistant/message")
async def post_assistant_message(req: AssistantMessageRequest):
    """Commuter Assistant chat endpoint (3 tools only, no SQL)."""
    try:
        return handle_assistant_message(session_id=req.session_id, text=req.text)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


# ==========================================
# Block 11: Complaints Routing & Issuer Scorecard APIs (Phase 5)
# ==========================================

@app.post("/api/complaints/classify")
async def run_complaint_classification(reclassify: bool = Query(False, description="Re-run classification across all complaints")):
    """Classify unclassified commuter complaints and route them to owners."""
    return classify_complaints(reclassify=reclassify)


@app.get("/api/complaints")
async def get_complaints_list(
    theme: Optional[str] = Query(None, description="Filter by complaint theme"),
    owner: Optional[str] = Query(None, description="Filter by routed owner"),
    bank: Optional[str] = Query(None, description="Filter by issuer bank"),
):
    """List commuter complaints with optional theme, owner, and bank filters."""
    return list_complaints(theme=theme, owner=owner, bank=bank)


@app.get("/api/issuer/{bank}/scorecard")
async def get_bank_scorecard(bank: str):
    """Return own-cards-only NCMC scorecard and all-bank benchmark for one issuer bank."""
    data = get_issuer_scorecard(bank)
    if data is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown issuer bank '{bank}' or transit dataset unavailable.",
        )
    return data


# ==========================================
# Block 12: Weekly MD Executive Scorecard (Phase 6)
# ==========================================

@app.get("/api/transit/scorecard")
async def get_transit_scorecard_json(week_start: Optional[str] = Query(None, description="Optional YYYY-MM-DD week start")):
    """Return weekly NCMC MD scorecard JSON (SQL metrics + optional AI board commentary)."""
    try:
        sc = build_scorecard(week_start=week_start)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid week_start: {exc}")

    commentary = analyst_agent.generate_scorecard_commentary(sc)
    return {
        **sc,
        "commentary": commentary,
        "commentary_label": "AI-drafted commentary, check before sending" if commentary else None,
    }


@app.get("/transit/scorecard", response_class=HTMLResponse)
async def get_transit_scorecard_html(week_start: Optional[str] = Query(None, description="Optional YYYY-MM-DD week start")):
    """Return standalone A4-printable HTML scorecard page (inline CSS, no external assets)."""
    try:
        sc = build_scorecard(week_start=week_start)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid week_start: {exc}")

    commentary = analyst_agent.generate_scorecard_commentary(sc)
    return HTMLResponse(content=render_scorecard_html(sc, commentary=commentary))


@app.get("/api/issuer/{bank}/declines")
async def get_bank_declines(
    bank: str,
    since: Optional[str] = Query(None, description="ISO timestamp lower bound (e.g. 2026-08-05T00:00:00)"),
):
    """Stretch feed: return declined NCMC taps for one issuer bank with card token and plain reason."""
    data = get_issuer_declines_feed(bank, since=since)
    if data is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown issuer bank '{bank}'.",
        )
    return data


# ==========================================
# Block 12: Weekly MD Executive Scorecard (Phase 6)
# ==========================================

@app.get("/api/transit/scorecard")
async def get_transit_scorecard_json(week_start: Optional[str] = Query(None, description="Optional YYYY-MM-DD week start")):
    """Return weekly NCMC MD scorecard JSON (SQL metrics + optional AI board commentary)."""
    try:
        sc = build_scorecard(week_start=week_start)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid week_start: {exc}")

    commentary = analyst_agent.generate_scorecard_commentary(sc)
    return {
        **sc,
        "commentary": commentary,
        "commentary_label": "AI-drafted commentary, check before sending" if commentary else None,
    }


@app.get("/transit/scorecard", response_class=HTMLResponse)
async def get_transit_scorecard_html(week_start: Optional[str] = Query(None, description="Optional YYYY-MM-DD week start")):
    """Return standalone A4-printable HTML scorecard page (inline CSS, no external assets)."""
    try:
        sc = build_scorecard(week_start=week_start)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid week_start: {exc}")

    commentary = analyst_agent.generate_scorecard_commentary(sc)
    return HTMLResponse(content=render_scorecard_html(sc, commentary=commentary))


