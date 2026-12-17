"""Transit diagnostic tools for Felix Transit (Gemini AFC + OpenAI/Anthropic schemas)."""

import logging
import time
from typing import Any, Dict, List, Optional

from app.database import get_connection, get_db_path, get_gate_transaction_count
from app.privacy import get_active_privacy_vault
from app.tools import (
    _emit_tool_event,
    _log_tool_execution,
    draft_action,
    execute_readonly_sql,
)

logger = logging.getLogger("app.transit.tools")

TRANSIT_ALLOWED_TABLES = ("gate_transactions", "complaints", "decline_codes")
TRANSIT_SUPPORTED_METRICS = ("decline_rate", "volume")
TRANSIT_SUPPORTED_DIMENSIONS = (
    "station",
    "gate_id",
    "gate_firmware",
    "gate_vendor",
    "media_type",
    "issuer_bank",
    "hour",
    "day_of_week",
    "first_transit_tap",
    "online_topup_pending",
)
MIN_COHORT_TAPS = 30


def run_transit_sql(query: str) -> Dict[str, Any]:
    """Execute a read-only SQL SELECT query on SMRC transit tables only.

    Allowed tables: `gate_transactions`, `complaints`, `decline_codes`.
    Enforces SELECT/WITH only, deny-list blocking (including `card_ref`), 500-row cap, and 5s timeout.

    Args:
        query: Read-only SQL SELECT query targeting `gate_transactions`, `complaints`, or `decline_codes`.

    Returns:
        Dictionary with `success`, `columns`, `rows`, `row_count`, `truncated`, and `execution_time_ms`.
    """
    return execute_readonly_sql(
        query=query,
        tool_name="run_transit_sql",
        row_count_fn=get_gate_transaction_count,
        empty_db_error="No transit gate dataset loaded. Upload an SMRC .xlsx workbook or call /api/transit/seed.",
        allowed_tables=TRANSIT_ALLOWED_TABLES,
        start_message_prefix="Executing SQL on transit tables",
    )


def lookup_decline_code(code: str) -> Dict[str, Any]:
    """Look up an SMRC/NCMC transit decline code from the `decline_codes` table.

    Args:
        code: Transit decline code (e.g. 'SVC_NOT_CREATED', 'INSUFF_OFFLINE_BAL', 'READ_TIMEOUT').

    Returns:
        Dictionary with `found`, `code`, `owner`, `plain_reason_en`, `plain_reason_hi`, `commuter_fix`, `staff_action`, and `media`.
    """
    start_time = time.time()
    clean_code = (code or "").strip().upper()
    inputs = {"code": clean_code}

    _emit_tool_event({
        "type": "tool_start",
        "agent": "Felix Transit Analyst",
        "tool": "lookup_decline_code",
        "stage": "extracting_data",
        "inputs": inputs,
        "message": f"Looking up transit decline code '{clean_code}'..."
    })

    if not clean_code:
        err = "Decline code cannot be empty."
        _log_tool_execution("lookup_decline_code", inputs, "ERROR", 0.0, None, err)
        return {"found": False, "error": err}

    try:
        with get_connection(read_only=True) as conn:
            row = conn.execute(
                """
                SELECT code, owner, plain_reason_en, plain_reason_hi,
                       commuter_fix, staff_action, media
                FROM decline_codes
                WHERE UPPER(code) = ?;
                """,
                (clean_code,),
            ).fetchone()

        elapsed_ms = (time.time() - start_time) * 1000
        if not row:
            result = {"found": False, "code": clean_code, "error": f"Unknown decline code '{clean_code}'."}
            _log_tool_execution("lookup_decline_code", inputs, "SUCCESS", elapsed_ms, result)
            return result

        result = {
            "found": True,
            "code": row["code"],
            "owner": row["owner"],
            "plain_reason_en": row["plain_reason_en"],
            "plain_reason_hi": row["plain_reason_hi"],
            "commuter_fix": row["commuter_fix"],
            "staff_action": row["staff_action"],
            "media": row["media"],
        }
        _log_tool_execution("lookup_decline_code", inputs, "SUCCESS", elapsed_ms, result)
        return result
    except Exception as exc:
        elapsed_ms = (time.time() - start_time) * 1000
        err = f"Failed to look up decline code: {exc}"
        _log_tool_execution("lookup_decline_code", inputs, "ERROR", elapsed_ms, None, err)
        return {"found": False, "error": err}


def get_transit_baseline(metric: str, dimension: str) -> Dict[str, Any]:
    """Calculate transit gate baselines across a dimension with a minimum cohort size of 30 taps.

    Args:
        metric: Either 'decline_rate' (percentage of DECLINED taps) or 'volume' (tap counts).
        dimension: One of 'station', 'gate_id', 'gate_firmware', 'gate_vendor', 'media_type',
            'issuer_bank', 'hour', 'day_of_week', 'first_transit_tap', or 'online_topup_pending'.

    Returns:
        Dictionary containing `fleet_decline_rate`, `total_taps`, `min_cohort_taps`, and grouped cohort metrics.
    """
    start_time = time.time()
    clean_metric = (metric or "").strip().lower()
    clean_dim = (dimension or "").strip().lower()
    inputs = {"metric": clean_metric, "dimension": clean_dim}

    _emit_tool_event({
        "type": "tool_start",
        "agent": "Felix Transit Analyst",
        "tool": "get_transit_baseline",
        "stage": "extracting_data",
        "inputs": inputs,
        "message": f"Computing transit {clean_metric} baseline by {clean_dim}..."
    })

    if clean_metric not in TRANSIT_SUPPORTED_METRICS:
        err = f"Unsupported metric '{metric}'. Supported: {TRANSIT_SUPPORTED_METRICS}"
        _log_tool_execution("get_transit_baseline", inputs, "ERROR", 0.0, None, err)
        return {"success": False, "error": err}

    if clean_dim not in TRANSIT_SUPPORTED_DIMENSIONS:
        err = f"Unsupported dimension '{dimension}'. Supported: {TRANSIT_SUPPORTED_DIMENSIONS}"
        _log_tool_execution("get_transit_baseline", inputs, "ERROR", 0.0, None, err)
        return {"success": False, "error": err}

    db_path = get_db_path()
    if not db_path.exists() or get_gate_transaction_count() == 0:
        err = "No transit gate dataset loaded."
        _log_tool_execution("get_transit_baseline", inputs, "ERROR", 0.0, None, err)
        return {"success": False, "error": err}

    try:
        with get_connection(read_only=True) as conn:
            fleet_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_taps,
                    SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) AS declined_taps,
                    ROUND(100.0 * SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) / COUNT(*), 2) AS fleet_decline_rate
                FROM gate_transactions;
                """
            ).fetchone()

            total_taps = int(fleet_row["total_taps"] or 0)
            fleet_decline_rate = float(fleet_row["fleet_decline_rate"] or 0.0)

            where_clause = f"WHERE {clean_dim} IS NOT NULL" if clean_dim in (
                "issuer_bank", "first_transit_tap", "online_topup_pending"
            ) else ""
            order_col = "decline_rate DESC, tap_count DESC" if clean_metric == "decline_rate" else "tap_count DESC"

            rows = conn.execute(
                f"""
                SELECT
                    CAST({clean_dim} AS TEXT) AS dim_val,
                    COUNT(*) AS tap_count,
                    SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) AS declined_count,
                    ROUND(100.0 * SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) / COUNT(*), 2) AS decline_rate
                FROM gate_transactions
                {where_clause}
                GROUP BY {clean_dim}
                HAVING COUNT(*) >= ?
                ORDER BY {order_col};
                """,
                (MIN_COHORT_TAPS,),
            ).fetchall()

        groups: List[Dict[str, Any]] = []
        for r in rows:
            rate = float(r["decline_rate"] or 0.0)
            count = int(r["tap_count"] or 0)
            declined_cnt = int(r["declined_count"] or 0)
            val_str = str(r["dim_val"]) if r["dim_val"] is not None else "Unknown"
            groups.append({
                "dimension_value": val_str,
                "decline_rate": rate,
                "tap_count": count,
                "declined_count": declined_cnt,
                "fleet_decline_rate": fleet_decline_rate,
                "difference_from_fleet": round(rate - fleet_decline_rate, 2),
                # Compatibility aliases for shared summaries
                "group_metric": rate if clean_metric == "decline_rate" else count,
                "transaction_count": count,
                "difference_from_baseline": round(rate - fleet_decline_rate, 2),
            })

        elapsed_ms = (time.time() - start_time) * 1000
        result = {
            "success": True,
            "metric": clean_metric,
            "dimension": clean_dim,
            "fleet_decline_rate": fleet_decline_rate,
            "overall_baseline": fleet_decline_rate,
            "total_taps": total_taps,
            "total_transactions": total_taps,
            "min_cohort_taps": MIN_COHORT_TAPS,
            "groups": groups,
            "execution_time_ms": round(elapsed_ms, 2),
        }
        _log_tool_execution("get_transit_baseline", inputs, "SUCCESS", elapsed_ms, result)
        return result
    except Exception as exc:
        elapsed_ms = (time.time() - start_time) * 1000
        err = f"Error computing transit baseline: {exc}"
        _log_tool_execution("get_transit_baseline", inputs, "ERROR", elapsed_ms, None, err)
        return {"success": False, "error": err}


def get_card_status(card_ref: str) -> Dict[str, Any]:
    """Retrieve the last 5 taps for one NCMC card reference and the decline code details for its latest decline.

    Args:
        card_ref: Masked card reference or surrogate token (e.g. '{{CARD_REF_1}}' or 'XXXX52D0').

    Returns:
        Dictionary with tokenized `card_ref`, last 5 taps, and `latest_decline_details` from `decline_codes`.
    """
    start_time = time.time()
    vault = get_active_privacy_vault()
    raw_input = (card_ref or "").strip()
    real_card_ref = vault.desanitize_query(raw_input).strip()
    safe_token = (
        vault.get_or_create_token("CARD_REF", real_card_ref, masked_preview=real_card_ref, source="get_card_status")
        if real_card_ref
        else ""
    )
    inputs = {"card_ref": safe_token or raw_input}

    _emit_tool_event({
        "type": "tool_start",
        "agent": "Felix Transit Analyst",
        "tool": "get_card_status",
        "stage": "extracting_data",
        "inputs": inputs,
        "message": f"Checking last 5 taps for card {safe_token or raw_input}..."
    })

    if not real_card_ref:
        err = "card_ref cannot be empty."
        _log_tool_execution("get_card_status", inputs, "ERROR", 0.0, None, err)
        return {"success": False, "error": err}

    try:
        with get_connection(read_only=True) as conn:
            tap_rows = conn.execute(
                """
                SELECT txn_id, ts, station, gate_id, gate_firmware, issuer_bank,
                       first_transit_tap, online_topup_pending, offline_balance_inr,
                       fare_inr, tap_duration_ms, result, decline_code
                FROM gate_transactions
                WHERE UPPER(card_ref) = UPPER(?)
                ORDER BY ts DESC
                LIMIT 5;
                """,
                (real_card_ref,),
            ).fetchall()

            taps: List[Dict[str, Any]] = []
            latest_decline_code: Optional[str] = None
            for r in tap_rows:
                txn_tok = vault.get_or_create_token("TXN_REF", str(r["txn_id"]), source="get_card_status")
                d_code = r["decline_code"]
                if latest_decline_code is None and r["result"] == "DECLINED" and d_code:
                    latest_decline_code = str(d_code)
                taps.append({
                    "txn_id": txn_tok,
                    "ts": r["ts"],
                    "station": r["station"],
                    "gate_id": r["gate_id"],
                    "gate_firmware": r["gate_firmware"],
                    "issuer_bank": r["issuer_bank"],
                    "first_transit_tap": r["first_transit_tap"],
                    "online_topup_pending": r["online_topup_pending"],
                    "offline_balance_inr": r["offline_balance_inr"],
                    "fare_inr": r["fare_inr"],
                    "tap_duration_ms": r["tap_duration_ms"],
                    "result": r["result"],
                    "decline_code": d_code,
                })

            latest_decline_details: Optional[Dict[str, Any]] = None
            if latest_decline_code:
                dc_row = conn.execute(
                    """
                    SELECT code, owner, plain_reason_en, plain_reason_hi,
                           commuter_fix, staff_action, media
                    FROM decline_codes
                    WHERE UPPER(code) = UPPER(?);
                    """,
                    (latest_decline_code,),
                ).fetchone()
                if dc_row:
                    latest_decline_details = dict(dc_row)

        elapsed_ms = (time.time() - start_time) * 1000
        result = {
            "success": True,
            "card_ref": safe_token,
            "tap_count": len(taps),
            "taps": taps,
            "latest_decline_code": latest_decline_code,
            "latest_decline_details": latest_decline_details,
            "zero_pii_sanitized": True,
            "execution_time_ms": round(elapsed_ms, 2),
        }
        _log_tool_execution("get_card_status", inputs, "SUCCESS", elapsed_ms, result)
        return result
    except Exception as exc:
        elapsed_ms = (time.time() - start_time) * 1000
        err = f"Error checking card status: {exc}"
        _log_tool_execution("get_card_status", inputs, "ERROR", elapsed_ms, None, err)
        return {"success": False, "error": err}


# Canonical JSON-Schema specs shared across OpenAI and Anthropic providers
TRANSIT_TOOL_SPECS: List[Dict[str, Any]] = [
    {
        "name": "run_transit_sql",
        "description": (
            "Execute a read-only SQL SELECT query on gate_transactions, complaints, or decline_codes. "
            "Returns columns, rows (max 500), and execution time."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Read-only SQL SELECT query referencing gate_transactions, complaints, or decline_codes."
                }
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lookup_decline_code",
        "description": "Look up an SMRC/NCMC transit decline code in decline_codes (owner, English/Hindi explanations, fixes).",
        "parameters": {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "Decline code such as SVC_NOT_CREATED, INSUFF_OFFLINE_BAL, READ_TIMEOUT, CARD_BLOCKED, QR_EXPIRED, TOKEN_INVALID, SMRC_LOW_BAL."
                }
            },
            "required": ["code"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_transit_baseline",
        "description": "Compute transit decline_rate or volume across a dimension (minimum cohort 30 taps) alongside fleet decline rate.",
        "parameters": {
            "type": "object",
            "properties": {
                "metric": {
                    "type": "string",
                    "enum": ["decline_rate", "volume"],
                    "description": "Metric to calculate: 'decline_rate' or 'volume'."
                },
                "dimension": {
                    "type": "string",
                    "enum": list(TRANSIT_SUPPORTED_DIMENSIONS),
                    "description": "Dimension to group by."
                },
            },
            "required": ["metric", "dimension"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_card_status",
        "description": "Get the last 5 taps for one card_ref (or {{CARD_REF_n}} token) plus the decline_codes row for its latest decline.",
        "parameters": {
            "type": "object",
            "properties": {
                "card_ref": {
                    "type": "string",
                    "description": "Surrogate card token (e.g. '{{CARD_REF_1}}') or masked card_ref."
                }
            },
            "required": ["card_ref"],
            "additionalProperties": False,
        },
    },
    {
        "name": "draft_action",
        "description": "Draft a governed PENDING_HUMAN_APPROVAL remediation recommendation (advisory only; execution_locked = true).",
        "parameters": {
            "type": "object",
            "properties": {
                "problem": {"type": "string", "description": "Concise statement of the transit gate/NCMC decline issue."},
                "evidence": {"type": "string", "description": "Exact metric evidence from tool results (decline %, affected taps, cohort)."},
                "likely_cause": {"type": "string", "description": "Diagnosed root cause explanation."},
                "cause_category": {
                    "type": "string",
                    "description": "Category: 'Issuer technical', 'Acquirer technical', 'Payment aggregator technical', 'Business decline', 'Authentication issue', or 'Unknown'."
                },
                "responsible_party": {"type": "string", "description": "Owner from decline_codes (e.g. 'AFC vendor', 'Issuer bank', 'Issuer bank / acquirer')."},
                "recommended_action": {"type": "string", "description": "Concrete remediation step for SMRC ops, AFC vendor, or issuer bank."},
                "suggested_owner": {"type": "string", "description": "Team to execute/coordinate the fix."},
                "priority": {"type": "string", "description": "Priority: 'P0', 'P1', 'P2', or 'P3'."},
                "estimated_approval_rate_uplift": {"type": "string", "description": "Estimated uplift or decline reduction, e.g. '+3.5% NCMC approval (Estimated)'."}
            },
            "required": ["problem", "likely_cause", "recommended_action"],
            "additionalProperties": False,
        },
    },
]


def to_openai_tools(specs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Convert canonical tool specs to OpenAI Chat Completions tool definitions."""
    return [
        {
            "type": "function",
            "function": {
                "name": spec["name"],
                "description": spec["description"],
                "parameters": spec["parameters"],
            },
        }
        for spec in specs
    ]


def to_anthropic_tools(specs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Convert canonical tool specs to Anthropic strict tool definitions."""
    out: List[Dict[str, Any]] = []
    for spec in specs:
        schema = dict(spec["parameters"])
        schema["additionalProperties"] = False
        out.append({
            "name": spec["name"],
            "description": spec["description"],
            "strict": True,
            "input_schema": schema,
        })
    return out


TRANSIT_AVAILABLE_TOOLS = [
    run_transit_sql,
    lookup_decline_code,
    get_transit_baseline,
    get_card_status,
    draft_action,
]

TRANSIT_TOOL_MAP = {fn.__name__: fn for fn in TRANSIT_AVAILABLE_TOOLS}
