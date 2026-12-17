"""Complaint classification and routing for Felix Transit (single-batch LLM or keyword fallback)."""

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel

from app.agent import GENAI_AVAILABLE, analyst_agent, types
from app.anthropic_client import _extract_text_from_blocks
from app.config import settings
from app.database import get_connection, init_database

logger = logging.getLogger("app.complaint_router")

THEME_OWNER_MAP: Dict[str, str] = {
    "top_up_not_reflected": "Issuer bank",
    "first_use_not_activated": "Issuer bank",
    "card_not_read": "AFC vendor",
    "refund_or_double_deduction": "SMRC finance",
    "staff_awareness": "SMRC station ops",
    "qr_or_token": "SMRC app",
    "other": "SMRC customer care",
}

ALLOWED_THEMES = tuple(THEME_OWNER_MAP.keys())

CANONICAL_STATIONS = (
    "Airport Road",
    "Old Market",
    "Riverside",
    "Sagar Central",
    "Tech Park",
    "University",
)

CANONICAL_BANKS = (
    "Godavari Bank",
    "Kaveri Bank",
    "Narmada Bank",
    "Tapti Bank",
)

REFERENCE_EXPECTED_COUNTS: Dict[str, int] = {
    "top_up_not_reflected": 26,
    "first_use_not_activated": 22,
    "card_not_read": 16,
    "refund_or_double_deduction": 7,
    "staff_awareness": 18,
}


class ComplaintClassificationItem(BaseModel):
    complaint_id: str
    theme: str
    station: Optional[str] = None
    issuer_bank: Optional[str] = None


class ComplaintClassificationBatch(BaseModel):
    items: List[ComplaintClassificationItem]


CLASSIFICATION_JSON_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "complaint_id": {"type": "string"},
                    "theme": {"type": "string", "enum": list(ALLOWED_THEMES)},
                    "station": {"type": ["string", "null"]},
                    "issuer_bank": {"type": ["string", "null"]},
                },
                "required": ["complaint_id", "theme", "station", "issuer_bank"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["items"],
    "additionalProperties": False,
}


def _get_canonical_stations() -> Tuple[str, ...]:
    """Return distinct stations from gate_transactions merged with defaults."""
    stations = set(CANONICAL_STATIONS)
    try:
        with get_connection(read_only=True) as conn:
            rows = conn.execute(
                "SELECT DISTINCT station FROM gate_transactions WHERE station IS NOT NULL AND TRIM(station) != '';"
            ).fetchall()
            for r in rows:
                stations.add(str(r["station"]).strip())
    except Exception:
        pass
    return tuple(sorted(stations))


def _get_canonical_banks() -> Tuple[str, ...]:
    """Return distinct issuer banks from gate_transactions merged with defaults."""
    banks = set(CANONICAL_BANKS)
    try:
        with get_connection(read_only=True) as conn:
            rows = conn.execute(
                "SELECT DISTINCT issuer_bank FROM gate_transactions WHERE issuer_bank IS NOT NULL AND TRIM(issuer_bank) != '';"
            ).fetchall()
            for r in rows:
                banks.add(str(r["issuer_bank"]).strip())
    except Exception:
        pass
    return tuple(sorted(banks))


def _extract_station(text: str) -> Optional[str]:
    """Return canonical station name only when explicitly named in complaint text."""
    low = (text or "").lower()
    for st in _get_canonical_stations():
        if st.lower() in low:
            return st
    return None


def _extract_bank(text: str) -> Optional[str]:
    """Return canonical bank name only when explicitly named in complaint text."""
    low = (text or "").lower()
    for bank in _get_canonical_banks():
        short = bank.lower().replace(" bank", "")
        if bank.lower() in low or re.search(rf"\b{re.escape(short)}\b", low):
            return bank
    return None


def keyword_classify_text(text: str) -> str:
    """Deterministic English + Hinglish keyword classifier for commuter complaints."""
    low = (text or "").lower()

    # 1. QR or token / app ticket issues (including QR generation crashes)
    if any(k in low for k in (
        "qr", "app login otp", "otp takes too long", "token",
    )):
        return "qr_or_token"

    # 2. Refund / double deduction
    if any(k in low for k in (
        "refund", "deducted twice", "two deductions", "charged maximum fare",
        "balance still reduced", "amount deducted but gate did not open",
    )):
        return "refund_or_double_deduction"

    # 3. Staff awareness / signage / customer care / helpline gaps
    if any(k in low for k in (
        "nobody knew", "no clue", "no idea", "help desk", "security guard",
        "helpline", "no signage", "where is this written", "nobody told me",
        "customer care room, which was closed",
    )):
        return "staff_awareness"

    # 4. Top-up not reflected
    if any(k in low for k in (
        "recharge", "topped up", "top-up", "top up", "added rs",
        "weekend top-up", "online top-up", "loaded money online",
        "balance in bank app", "paisa kat gaya", "shown as pending",
        "insufficient balance", "insufficient funds", "low balance bol raha",
        "old balance",
    )):
        return "top_up_not_reflected"

    # 5. First use / wallet not activated
    if any(k in low for k in (
        "brand new", "never used", "naya card", "pehli baar",
        "first day", "very first try", "on day one", "received card last week",
        "separate registration", "activate the metro wallet", "service not available",
        "first time at", "counter to 'activate'",
    )):
        return "first_use_not_activated"

    # 6. Card reader / gate read slowness or failure
    if any(k in low for k in (
        "hardly read", "read error", "hold the card still", "tap 5 times",
        "3-4 taps", "tap karo", "very slow", "keep beeping error",
        "reject my card randomly", "readers",
    )):
        return "card_not_read"

    return "other"


def _normalize_row(item: Dict[str, Any], original_text: str) -> Dict[str, Any]:
    """Validate theme against ALLOWED_THEMES and map canonical owner, station, and bank."""
    theme = str(item.get("theme") or "").strip().lower()
    if theme not in THEME_OWNER_MAP:
        theme = keyword_classify_text(original_text)

    raw_station = item.get("station")
    station = None
    if raw_station:
        for st in _get_canonical_stations():
            if st.lower() == str(raw_station).strip().lower() and st.lower() in original_text.lower():
                station = st
                break
    if station is None:
        station = _extract_station(original_text)

    raw_bank = item.get("issuer_bank")
    bank = None
    if raw_bank:
        for b in _get_canonical_banks():
            if b.lower() == str(raw_bank).strip().lower() and b.lower().replace(" bank", "") in original_text.lower():
                bank = b
                break
    if bank is None:
        bank = _extract_bank(original_text)

    return {
        "complaint_id": str(item["complaint_id"]),
        "theme": theme,
        "owner": THEME_OWNER_MAP[theme],
        "station": station,
        "issuer_bank": bank,
    }


def _classify_batch_with_llm(rows: List[Dict[str, Any]]) -> Optional[List[Dict[str, Any]]]:
    """Classify all complaints in a single structured-output call using active LLM provider (with failover)."""
    provider = analyst_agent.provider
    if provider == "fallback":
        return None
    stations = list(_get_canonical_stations())
    banks = list(_get_canonical_banks())
    payload_rows = [{"complaint_id": r["complaint_id"], "text": r["text"]} for r in rows]
    prompt = (
        "Classify every SMRC metro commuter complaint below into exactly one theme from "
        f"{list(ALLOWED_THEMES)}. Extract `station` (only one of {stations} if named in text, else null) "
        f"and `issuer_bank` (only one of {banks} if named in text, else null).\n\n"
        + json.dumps(payload_rows, ensure_ascii=False)
    )

    def _run_gemini():
        if not (analyst_agent.is_configured and GENAI_AVAILABLE):
            raise RuntimeError("Gemini unavailable")
        client = analyst_agent.get_client()
        if client is None:
            raise RuntimeError("Gemini client unavailable")
        cfg = types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=ComplaintClassificationBatch,
            temperature=0.1,
        )
        resp = client.models.generate_content(
            model=analyst_agent.model_name,
            contents=prompt,
            config=cfg,
        )
        parsed = json.loads((getattr(resp, "text", "") or "").strip())
        return parsed.get("items") if isinstance(parsed, dict) else parsed

    def _run_openai():
        if not analyst_agent.is_openai_configured:
            raise RuntimeError("OpenAI unavailable")
        import urllib.request
        url = "https://api.openai.com/v1/chat/completions"
        headers = {
            "Authorization": f"Bearer {analyst_agent.openai_client.api_key.strip()}",
            "Content-Type": "application/json; charset=utf-8",
        }
        body = {
            "model": analyst_agent.openai_model,
            "messages": [{"role": "user", "content": prompt}],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "complaint_classifications",
                    "strict": True,
                    "schema": CLASSIFICATION_JSON_SCHEMA,
                },
            },
            "temperature": 0.1,
        }
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=settings.LLM_TIMEOUT_SECONDS) as resp:
            api_resp = json.loads(resp.read().decode("utf-8"))
        content = api_resp["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        return parsed.get("items")

    def _run_anthropic():
        if not analyst_agent.is_anthropic_configured:
            raise RuntimeError("Anthropic unavailable")
        sdk = analyst_agent.anthropic_client._build_client()
        resp = sdk.beta.messages.create(
            model=analyst_agent.anthropic_model,
            max_tokens=8000,
            messages=[{"role": "user", "content": prompt}],
            output_config={
                "effort": "low",
                "format": {
                    "type": "json_schema",
                    "schema": CLASSIFICATION_JSON_SCHEMA,
                },
            },
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        txt = _extract_text_from_blocks(getattr(resp, "content", None))
        parsed = json.loads(txt)
        return parsed.get("items")

    runners = {"gemini": _run_gemini, "openai": _run_openai, "anthropic": _run_anthropic}
    order = [provider] if provider in runners else []
    if analyst_agent.enable_failover:
        order.extend(p for p in ("gemini", "openai", "anthropic") if p not in order)

    for cand in order:
        try:
            items = runners[cand]()
            if items:
                return items
        except Exception as exc:
            logger.warning("Structured LLM complaint classification (%s) failed (%s).", cand, exc)

    return None


def compute_sanity_check(theme_counts: Dict[str, int]) -> List[Dict[str, Any]]:
    """Compare actual theme counts against manual baseline and flag >50% divergence."""
    report: List[Dict[str, Any]] = []
    for theme, expected in REFERENCE_EXPECTED_COUNTS.items():
        actual = int(theme_counts.get(theme, 0))
        drift_pct = round(abs(actual - expected) / expected * 100.0, 1) if expected > 0 else 0.0
        flagged = drift_pct > 50.0
        report.append({
            "theme": theme,
            "actual": actual,
            "expected": expected,
            "drift_pct": drift_pct,
            "flagged_over_50pct": flagged,
        })
    return report


def classify_complaints(reclassify: bool = False) -> Dict[str, Any]:
    """Classify unclassified complaints (single-batch LLM or keyword fallback) and save to SQLite."""
    init_database()
    with get_connection() as conn:
        if reclassify:
            target_rows = conn.execute(
                "SELECT complaint_id, text FROM complaints ORDER BY complaint_id;"
            ).fetchall()
        else:
            target_rows = conn.execute(
                "SELECT complaint_id, text FROM complaints WHERE theme IS NULL OR TRIM(theme) = '' ORDER BY complaint_id;"
            ).fetchall()

        rows_list = [{"complaint_id": str(r["complaint_id"]), "text": str(r["text"] or "")} for r in target_rows]
        text_by_id = {r["complaint_id"]: r["text"] for r in rows_list}

        method_used = "already_classified"
        classified_count = 0

        if rows_list:
            llm_items = _classify_batch_with_llm(rows_list)
            now_iso = datetime.now(timezone.utc).isoformat()
            updates: List[tuple] = []

            if llm_items:
                method_used = analyst_agent.provider
                by_id = {str(it.get("complaint_id")): it for it in llm_items if isinstance(it, dict)}
                for row in rows_list:
                    cid = row["complaint_id"]
                    item = by_id.get(cid) or {"complaint_id": cid}
                    norm = _normalize_row(item, text_by_id[cid])
                    updates.append((norm["theme"], norm["owner"], norm["station"], norm["issuer_bank"], now_iso, cid))
            else:
                method_used = "keyword"
                for row in rows_list:
                    cid = row["complaint_id"]
                    norm = _normalize_row({"complaint_id": cid, "theme": keyword_classify_text(row["text"])}, row["text"])
                    updates.append((norm["theme"], norm["owner"], norm["station"], norm["issuer_bank"], now_iso, cid))

            conn.executemany(
                """
                UPDATE complaints
                SET theme = ?, owner = ?, station = ?, issuer_bank = ?, routed_at = ?
                WHERE complaint_id = ?;
                """,
                updates,
            )
            classified_count = len(updates)

        count_rows = conn.execute(
            "SELECT COALESCE(theme, 'unclassified') AS theme, COUNT(*) AS cnt FROM complaints GROUP BY theme;"
        ).fetchall()
        theme_counts = {str(r["theme"]): int(r["cnt"]) for r in count_rows}
        total = sum(theme_counts.values())

    sanity = compute_sanity_check(theme_counts)
    logger.info("Complaint classification (%s): classified=%d total=%d counts=%s", method_used, classified_count, total, theme_counts)
    return {
        "success": True,
        "method_used": method_used,
        "classified_count": classified_count,
        "total_complaints": total,
        "theme_counts": theme_counts,
        "sanity_check": sanity,
    }


def list_complaints(
    theme: Optional[str] = None,
    owner: Optional[str] = None,
    bank: Optional[str] = None,
) -> Dict[str, Any]:
    """Return complaints from SQLite with optional theme, owner, and bank filters."""
    init_database()
    sql = "SELECT complaint_id, date, channel, text, theme, owner, station, issuer_bank, routed_at FROM complaints WHERE 1=1"
    params: List[Any] = []

    if theme:
        sql += " AND LOWER(theme) = LOWER(?)"
        params.append(theme.strip())
    if owner:
        sql += " AND LOWER(owner) = LOWER(?)"
        params.append(owner.strip())
    if bank:
        clean_bank = bank.strip()
        sql += " AND (LOWER(issuer_bank) = LOWER(?) OR LOWER(issuer_bank) = LOWER(?))"
        params.extend([clean_bank, f"{clean_bank} Bank"])

    sql += " ORDER BY complaint_id ASC;"

    with get_connection(read_only=True) as conn:
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
        counts_rows = conn.execute(
            "SELECT COALESCE(theme, 'unclassified') AS theme, COUNT(*) AS cnt FROM complaints GROUP BY theme;"
        ).fetchall()
        theme_counts = {str(r["theme"]): int(r["cnt"]) for r in counts_rows}

    return {
        "count": len(rows),
        "theme_counts": theme_counts,
        "complaints": rows,
    }
