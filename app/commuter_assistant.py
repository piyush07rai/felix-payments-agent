"""Commuter Assistant for SMRC Metro NCMC cards (strictly scoped 3-tool chat agent)."""

import json
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from app.agent import GENAI_AVAILABLE, analyst_agent, types
from app.anthropic_client import AnthropicAnalystClient, _extract_text_from_blocks
from app.card_diagnosis import build_station_guidance, diagnose_card, get_escalation_contact
from app.config import settings
from app.database import get_connection, init_database
from app.privacy import PrivacyVault, reset_active_privacy_vault, set_active_privacy_vault
from app.transit.tools import lookup_decline_code, to_anthropic_tools, to_openai_tools

logger = logging.getLogger("app.commuter_assistant")

SYSTEM_INSTRUCTION_ASSISTANT = """You are the SMRC Metro Commuter Card Assistant helping riders resolve NCMC (RuPay transit card) gate issues.

STRICT RULES:
1. LANGUAGE MATCHING: Always reply in the same language and script the commuter used (English, Hindi in Devanagari, or Hinglish in Latin script).
2. ANSWER SYMPTOM & CODE QUESTIONS DIRECTLY FIRST: If the commuter describes a gate issue (e.g. pending top-up, brand-new card not accepted, reader timeout, blocked card) or asks about a decline code without giving a 4-character card suffix, call `lookup_decline_code(code)` when relevant, give the clear actionable explanation for their exact issue first, and then politely ask for the last 4 characters of their card (e.g. C055 or 52D0) to check their specific tap history.
3. DIAGNOSE CARD WHEN SUFFIX IS AVAILABLE: Once you have the 4-character suffix, call `get_card_status(card_suffix)` first. Answer the commuter's exact question (tap history, offline balance vs fare, decline reason, SLA/contact, or overall status) using only facts returned by your tools.
4. NO OVER-PROMISING: Never promise a refund or a timeline beyond the SLA returned by `get_card_status` (`escalation_sla_hours`).
5. PRIVACY & ISOLATION: Never reveal information about any other cards. Preserve surrogate tokens like `{{CARD_REF_1}}` in tool calls and responses.
6. ESCALATE WHEN UNRESOLVED: If the commuter says the suggested fix did not work (or asks to file a complaint/escalate), call `raise_case(card_suffix, summary, category)` and share the returned `case_id` and SLA.
7. NO SQL / NO INVENTED NUMBERS: You have NO SQL query tools. Only state facts returned by your tools.
"""

# In-memory session store for commuter assistant conversations
ASSISTANT_SESSIONS: Dict[str, List[Dict[str, str]]] = {}

_HINGLISH_MARKERS = {
    "mera", "meri", "mere", "nahi", "nhi", "kyu", "kyun", "kya", "kaise",
    "kab", "kahan", "paisa", "paise", "kat", "gaya", "gayi", "chal", "raha",
    "rahi", "pe", "hai", "hain", "kar", "karo", "karna", "naya", "pehli",
    "baar", "madad", "bol", "dikha", "bata", "batao", "chala", "kaam",
    "kitne", "ghante", "kiska", "kisko", "abhi", "thik",
}

_KNOWN_DECLINE_CODES = (
    "SVC_NOT_CREATED",
    "INSUFF_OFFLINE_BAL",
    "READ_TIMEOUT",
    "CARD_BLOCKED",
    "QR_EXPIRED",
    "TOKEN_INVALID",
    "SMRC_LOW_BAL",
)


def get_card_status(card_suffix: str) -> Dict[str, Any]:
    """Diagnose one NCMC card using only its last 4 characters (no SQL exposed to LLM).

    Args:
        card_suffix: Last 4 characters of the commuter's NCMC card (e.g. 'C055').

    Returns:
        Card diagnosis with tokenized card_ref, verdict, last 5 taps, decline details, and SLA hours.
    """
    from app.privacy import get_active_privacy_vault

    vault = get_active_privacy_vault()
    raw_input = vault.desanitize_query(card_suffix or "").strip()
    diag = diagnose_card(raw_input)

    if not diag.get("found"):
        return diag

    if diag.get("multiple_matches"):
        tok_matches = [
            vault.get_or_create_token("CARD_REF", ref, masked_preview=ref, source="assistant_card_match")
            for ref in diag.get("matches", [])
        ]
        return {
            "found": True,
            "multiple_matches": True,
            "card_suffix": diag.get("card_suffix"),
            "matches": tok_matches,
        }

    guided = build_station_guidance(diag)
    real_ref = str(guided.get("card_ref") or "")
    card_token = vault.get_or_create_token("CARD_REF", real_ref, masked_preview=real_ref, source="assistant_card")
    contact = guided.get("escalation_contact") or {}

    return {
        "found": True,
        "multiple_matches": False,
        "card_ref": card_token,
        "card_suffix": guided.get("card_suffix"),
        "issuer_bank": guided.get("issuer_bank"),
        "latest_station": guided.get("latest_station"),
        "latest_gate": guided.get("latest_gate"),
        "latest_firmware": guided.get("latest_firmware"),
        "latest_balance_inr": guided.get("latest_balance_inr"),
        "latest_fare_inr": guided.get("latest_fare_inr"),
        "verdict": guided.get("verdict"),
        "latest_decline_code": guided.get("latest_decline_code"),
        "latest_decline": guided.get("latest_decline"),
        "flags": guided.get("flags"),
        "commuter_script": guided.get("commuter_script"),
        "escalation_owner": guided.get("owner"),
        "escalation_sla_hours": contact.get("sla_hours"),
        "escalation_contact_name": contact.get("name"),
        "escalation_phone": contact.get("phone"),
        "taps": guided.get("taps"),
    }


def raise_case(card_suffix: str, summary: str, category: str) -> Dict[str, Any]:
    """Log an unresolved commuter case into the `complaints` table with channel='Assistant'.

    Args:
        card_suffix: Last 4 characters of the NCMC card (e.g. 'C055').
        summary: Short description of the unresolved issue.
        category: Decline code or issue category (e.g. 'SVC_NOT_CREATED', 'INSUFF_OFFLINE_BAL', 'READ_TIMEOUT').

    Returns:
        Dictionary with `case_id`, `owner`, `sla_hours`, `channel`, and `status`.
    """
    from app.privacy import get_active_privacy_vault

    vault = get_active_privacy_vault()
    init_database()

    clean_suffix = vault.desanitize_query(card_suffix or "").strip()
    diag = diagnose_card(clean_suffix) if clean_suffix else {}
    station = diag.get("latest_station") if diag.get("found") and not diag.get("multiple_matches") else None
    issuer_bank = diag.get("issuer_bank") if diag.get("found") and not diag.get("multiple_matches") else None
    gate_vendor = diag.get("latest_vendor") if diag.get("found") and not diag.get("multiple_matches") else None

    owner = "SMRC"
    clean_cat = (category or "").strip().upper()
    with get_connection() as conn:
        if clean_cat:
            row = conn.execute(
                "SELECT owner FROM decline_codes WHERE UPPER(code) = ?;",
                (clean_cat,),
            ).fetchone()
            if row and row["owner"]:
                owner = str(row["owner"])
        if owner == "SMRC" and diag.get("latest_decline") and diag["latest_decline"].get("owner"):
            owner = str(diag["latest_decline"]["owner"])

        case_id = f"AST_{uuid.uuid4().hex[:8].upper()}"
        now_utc = datetime.now(timezone.utc)
        rehydrated_summary = vault.rehydrate_text(summary or "Unresolved NCMC gate failure")

        conn.execute(
            """
            INSERT INTO complaints (
                complaint_id, date, channel, text, theme, owner, station, issuer_bank, routed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                case_id,
                now_utc.date().isoformat(),
                "Assistant",
                rehydrated_summary,
                category or (diag.get("latest_decline_code") or "GENERAL"),
                owner,
                station,
                issuer_bank,
                now_utc.isoformat(),
            ),
        )

    contact = get_escalation_contact(owner=owner, issuer_bank=issuer_bank, gate_vendor=gate_vendor)
    return {
        "success": True,
        "case_id": case_id,
        "channel": "Assistant",
        "owner": owner,
        "sla_hours": contact.get("sla_hours", 48),
        "status": "logged",
    }


ASSISTANT_TOOLS = [
    get_card_status,
    lookup_decline_code,
    raise_case,
]

ASSISTANT_TOOL_MAP = {fn.__name__: fn for fn in ASSISTANT_TOOLS}

ASSISTANT_TOOL_SPECS: List[Dict[str, Any]] = [
    {
        "name": "get_card_status",
        "description": "Diagnose one NCMC card by its last 4 characters and return verdict, last 5 taps, decline code details, and SLA.",
        "parameters": {
            "type": "object",
            "properties": {
                "card_suffix": {
                    "type": "string",
                    "description": "Last 4 characters of the commuter's card (e.g. 'C055')."
                }
            },
            "required": ["card_suffix"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lookup_decline_code",
        "description": "Look up a transit decline code explanation, owner, and commuter fix.",
        "parameters": {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "Decline code such as SVC_NOT_CREATED, INSUFF_OFFLINE_BAL, READ_TIMEOUT, CARD_BLOCKED."
                }
            },
            "required": ["code"],
            "additionalProperties": False,
        },
    },
    {
        "name": "raise_case",
        "description": "Log an unresolved commuter complaint in complaints table when the suggested fix did not work.",
        "parameters": {
            "type": "object",
            "properties": {
                "card_suffix": {"type": "string", "description": "Last 4 characters of the card."},
                "summary": {"type": "string", "description": "Concise summary of the unresolved issue."},
                "category": {"type": "string", "description": "Decline code or issue category."},
            },
            "required": ["card_suffix", "summary", "category"],
            "additionalProperties": False,
        },
    },
]


def _detect_language(text: str) -> str:
    """Detect 'hi' (Devanagari), 'hinglish' (Latin Hindi mix), or 'en'."""
    if re.search(r"[\u0900-\u097F]", text or ""):
        return "hi"
    words = set(re.findall(r"[a-z]+", (text or "").lower()))
    if len(words & _HINGLISH_MARKERS) >= 1:
        return "hinglish"
    return "en"


def _extract_suffix_from_text(text: str) -> Optional[str]:
    """Extract a likely 4-character card suffix from commuter text without matching years/amounts."""
    raw = text or ""
    m_full = re.search(r"\bXXXX([0-9A-Za-z]{4})\b", raw, re.IGNORECASE)
    if m_full:
        return m_full.group(1).upper()

    # Check explicit phrasing like "ending in 1234", "last 4 1234", "card 1234"
    m_ctx = re.search(
        r"(?:card|suffix|ending(?:\s+in)?|last\s*4(?:\s*digits|\s*chars|\s*characters)?(?:\s*is|\s*are)?)\s*[:#-]?\s*([0-9A-Za-z]{4})\b",
        raw,
        re.IGNORECASE,
    )
    if m_ctx:
        cand = m_ctx.group(1).upper()
        if any(ch.isdigit() for ch in cand):
            return cand

    # Candidate 4-char tokens with at least one digit, excluding obvious years/rupee amounts
    candidates: List[str] = []
    for match in re.finditer(r"\b([0-9A-Za-z]{4})\b", raw):
        tok = match.group(1).upper()
        if not any(ch.isdigit() for ch in tok):
            continue
        # Skip standalone 4-digit years or currency amounts like "Rs 1000" / "1000 rupees"
        if tok.isdigit():
            val = int(tok)
            before = raw[max(0, match.start() - 6):match.start()].lower()
            after = raw[match.end():min(len(raw), match.end() + 10)].lower()
            if (2020 <= val <= 2035) or any(c in before for c in ("rs", "₹", "inr")) or any(
                c in after for c in ("rs", "rupee", "inr", "pm", "am")
            ):
                continue
        candidates.append(tok)

    if not candidates:
        return None

    # Prefer a candidate that actually exists in gate_transactions (or contains a hex letter A-F)
    for cand in candidates:
        if any(ch.isalpha() for ch in cand):
            return cand
    for cand in candidates:
        diag = diagnose_card(cand)
        if diag.get("found"):
            return cand
    return candidates[0]


def _extract_explicit_code(text: str) -> Optional[str]:
    upper = (text or "").upper()
    for code in _KNOWN_DECLINE_CODES:
        if code in upper:
            return code
    return None


def _detect_symptom_code(text: str) -> Tuple[Optional[str], str]:
    """Map free-text commuter symptom to (decline_code, intent_tag)."""
    low = (text or "").lower()

    if any(k in low for k in (
        "refund", "deducted twice", "double deduct", "charged twice", "two deductions", "max fare", "paisa kat", "paise kat"
    )):
        if any(k in low for k in ("top up", "top-up", "topup", "recharge", "low balance", "pending")):
            return "INSUFF_OFFLINE_BAL", "topup_pending"
        return "INSUFF_OFFLINE_BAL", "refund_double"

    if any(k in low for k in (
        "brand new", "new card", "naya card", "never used", "first time", "first tap",
        "pehli baar", "activate", "activation", "not accepted", "transit service", "wallet not created",
    )):
        return "SVC_NOT_CREATED", "new_card"

    if any(k in low for k in (
        "top up", "top-up", "topup", "recharge", "topped up", "low balance",
        "insufficient", "pending", "balance", "paisa", "paise", "wallet",
    )):
        return "INSUFF_OFFLINE_BAL", "topup_pending"

    if any(k in low for k in (
        "timeout", "timed out", "reader", "beep", "slow", "3-4 times", "tap again",
        "not reading", "sunlight", "gate error",
    )):
        return "READ_TIMEOUT", "reader_timeout"

    if any(k in low for k in ("block", "blocked", "frozen", "deactivated", "hotlist")):
        return "CARD_BLOCKED", "card_blocked"

    if "qr" in low:
        return "QR_EXPIRED", "qr_issue"

    if "token" in low:
        return "TOKEN_INVALID", "token_issue"

    if any(k in low for k in ("nahi chal", "not working", "gate pe", "stopped working", "fail")):
        return None, "general_card_fail"

    return None, "general"


def _format_code_guidance(code: str, lang: str, intent_tag: str) -> Tuple[str, List[str]]:
    """Build a query-specific reply from SQLite `decline_codes` in English, Hindi, or Hinglish."""
    info = lookup_decline_code(code)
    tools = ["lookup_decline_code"]
    if not info.get("found"):
        return (
            f"I could not find details for `{code}`. Please share the last 4 characters of your card so I can check your tap history.",
            tools,
        )

    reason_en = info.get("plain_reason_en", "")
    reason_hi = info.get("plain_reason_hi", "")
    fix = info.get("commuter_fix", "")
    owner = info.get("owner", "SMRC")

    if lang == "hi":
        body = f"**{code}** ({owner}): {reason_hi or reason_en}"
        ask = "अपना विशिष्ट कार्ड जांचने के लिए कृपया कार्ड के **अंतिम 4 अक्षर (last 4 characters)** बताएं (जैसे `C055` या `52D0`)।"
        return f"{body}\n\n{ask}", tools

    if lang == "hinglish":
        hints = {
            "SVC_NOT_CREATED": "Naye NCMC card ka offline transit wallet pehli baar counter ya top-up machine (TOM) par ek baar activate karna padta hai.",
            "INSUFF_OFFLINE_BAL": "Agar aapne online top-up kiya hai, toh aapka paisa safe hai — bas card chip par sync hone ke liye station ke balance-update / top-up terminal par ek baar tap karna hoga.",
            "READ_TIMEOUT": "Yeh card ki galti nahi hai — gate reader timeout ki wajah se hota hai. Pass wale gate (prefer A-4.0 G1/G2) par try karein.",
            "CARD_BLOCKED": "Yeh card aapke issuing bank ne block kiya hai. Bank ko call karke unblock karayein; abhi ke liye QR ya token ticket le sakte hain.",
            "QR_EXPIRED": "QR ticket expire ho gaya hai — SMRC app mein naya QR generate karein.",
            "TOKEN_INVALID": "Token invalid ho gaya hai — ticket counter par swap karwa lein.",
        }
        hint = hints.get(code, f"{reason_en} {fix}")
        return (
            f"**{code}** ({owner}): {hint}\n\n"
            "Apne card ka exact status check karne ke liye, kripya card ke **last 4 characters** (jaise `C055` ya `52D0`) bhejein.",
            tools,
        )

    # English
    extra_note = ""
    if intent_tag == "topup_pending":
        extra_note = " If you recharged online recently, your money is safe — online top-ups sync to the card chip only when you tap at a balance-update / top-up point."
    elif intent_tag == "new_card":
        extra_note = " New NCMC cards need a one-time offline transit wallet activation at the station ticket counter or TOM before gates will accept them."
    elif intent_tag == "refund_double":
        extra_note = " If money was deducted twice or an online top-up didn't sync, share your card's last 4 characters so I can check your taps and log a case if needed."

    return (
        f"**{code}** (Owner: {owner}): {reason_en} {fix}{extra_note}\n\n"
        "To check your specific card's tap history, please share the **last 4 characters** (for example, `C055` or `52D0`).",
        tools,
    )


def _format_card_followup(guided: Dict[str, Any], text: str, lang: str) -> Tuple[str, List[str]]:
    """Answer a specific follow-up or lookup query for a diagnosed card."""
    low = (text or "").lower()
    tools = ["get_card_status"]
    card_ref = guided.get("card_ref")
    verdict = guided.get("verdict")
    code = guided.get("latest_decline_code")
    bank = guided.get("issuer_bank") or "Unknown bank"
    station = guided.get("latest_station") or "Unknown station"
    gate = guided.get("latest_gate") or "N/A"
    firmware = guided.get("latest_firmware") or "N/A"
    bal = guided.get("latest_balance_inr")
    fare = guided.get("latest_fare_inr")
    flags = guided.get("flags") or {}
    pending = flags.get("online_topup_pending") == 1
    contact = guided.get("escalation_contact") or {}
    sla = contact.get("sla_hours", 24)
    owner = guided.get("owner", "SMRC")
    taps = guided.get("taps") or []

    # 1. User asks specifically about last taps / history / station / gate
    if any(k in low for k in ("tap", "history", "last 5", "recent", "station", "gate", "when", "kahan", "kab")):
        if not taps:
            return f"No gate taps were recorded for card `{card_ref}`.", tools
        lines = [f"Last {len(taps)} tap(s) for `{card_ref}` ({bank}):"]
        for t in taps:
            code_str = f" (`{t['decline_code']}`)" if t.get("decline_code") else ""
            lines.append(f"- {t['time']} — {t['station']} `{t['gate']}` ({t['firmware']}): **{t['result']}**{code_str}")
        return "\n".join(lines), tools

    # 2. User asks specifically about balance / fare / pending top-up amount
    if any(k in low for k in ("balance", "fare", "rupee", "amount", "kitna", "paisa", "paise")) and any(
        k in low for k in ("what", "check", "kitna", "show", "my", "card", "tera", "mera", "is")
    ):
        bal_str = f"₹{bal:.0f}" if bal is not None else "N/A"
        fare_str = f"₹{fare:.0f}" if fare is not None else "N/A"
        pend_str = "Yes (`online_topup_pending = 1` — money is safe, tap at a top-up point to sync)" if pending else "No"
        return (
            f"Card `{card_ref}` ({bank}) latest tap at **{station}** (`{gate}`):\n"
            f"- Offline chip balance: **{bal_str}** | Fare: **{fare_str}**\n"
            f"- Online top-up pending: {pend_str}",
            tools,
        )

    # 3. User asks about SLA, contact, phone, escalation owner
    if any(k in low for k in ("sla", "contact", "phone", "call", "who", "owner", "escalat", "kitne ghante", "kisko", "hours")):
        return (
            f"For card `{card_ref}` (`{code or verdict}`), the responsible owner is **{owner}**.\n"
            f"- Escalation desk: **{contact.get('name', 'SMRC Support')}** (`{contact.get('phone', 'N/A')}`)\n"
            f"- Review SLA: within **{sla} hours**.",
            tools,
        )

    # 4. User asks why / meaning of decline code
    if code and any(k in low for k in ("why", "kyun", "kyu", "reason", "mean", "explain", "kya hai", "code")):
        dc = lookup_decline_code(code)
        tools.append("lookup_decline_code")
        reason = dc.get("plain_reason_hi") if lang == "hi" else dc.get("plain_reason_en")
        fix = dc.get("commuter_fix", "")
        return (
            f"Card `{card_ref}` failed at **{station}** (`{gate}`, `{firmware}`) with `{code}` (Owner: {owner}):\n"
            f"{reason} {fix}",
            tools,
        )

    # 5. Default tailored diagnosis in matching language
    script = guided.get("commuter_script") or {}
    if lang == "hi":
        msg = script.get("hi") or script.get("en", "")
        code_part = f" (`{code}`)" if code else ""
        return (
            f"कार्ड `{card_ref}` ({bank}) की जांच — **{verdict}**{code_part} ({station}, `{gate}`):\n"
            f"{msg}\n(जिम्मेदार टीम: {owner}; SLA: {sla} घंटे)",
            tools,
        )

    msg = script.get("en", "")
    code_part = f" (`{code}`)" if code else ""
    return (
        f"Card `{card_ref}` ({bank}) diagnosis at **{station}** (`{gate}`): **{verdict}**{code_part}.\n"
        f"{msg} (Owner: {owner}; escalation SLA if needed: {sla} hours.)",
        tools,
    )


def _template_assistant_reply(text: str, history: List[Dict[str, str]]) -> Dict[str, Any]:
    """Query-aware deterministic fallback reply using only card lookup, decline codes, and case logging."""
    clean_text = (text or "").strip()
    lang = _detect_language(clean_text)
    explicit_code = _extract_explicit_code(clean_text)
    symptom_code, intent_tag = _detect_symptom_code(clean_text)

    lower_t = clean_text.lower()
    did_not_work = any(
        phrase in lower_t
        for phrase in (
            "didn't work", "did not work", "not working still", "still failing",
            "nahi chala", "still failed", "raise case", "raise a case",
            "file complaint", "log complaint", "escalate", "open ticket",
        )
    )

    # Check if user explicitly asks about a decline code (e.g. "What is READ_TIMEOUT?") without naming a new card
    suffix_in_msg = _extract_suffix_from_text(clean_text)
    if explicit_code and not suffix_in_msg and not did_not_work:
        reply, tools_used = _format_code_guidance(explicit_code, lang, intent_tag)
        return {"reply": reply, "tools_used": tools_used, "provider_used": "template"}

    # Check if user is asking a general symptom question without mentioning a card suffix
    # (even if an earlier turn had a suffix, only reuse history suffix for card-specific follow-ups or escalations)
    suffix = suffix_in_msg
    is_followup_to_prev_card = any(
        k in lower_t
        for k in (
            "tap", "history", "last", "station", "gate", "balance", "fare",
            "sla", "contact", "phone", "owner", "bank", "why", "kyun", "kyu",
            "explain", "hindi", "my card", "this card", "that card", "same card",
        )
    ) or did_not_work

    if not suffix and (is_followup_to_prev_card or not (symptom_code or explicit_code)):
        for turn in reversed(history):
            if turn.get("role") == "user":
                suffix = _extract_suffix_from_text(turn.get("text", ""))
                if suffix:
                    break

    if not suffix:
        if did_not_work:
            return {
                "reply": (
                    "I can log an escalation case right away. Please share the **last 4 characters** of your NCMC card "
                    "(e.g. `C055` or `52D0`) along with what happened at the gate."
                ),
                "tools_used": [],
                "provider_used": "template",
            }
        if symptom_code:
            reply, tools_used = _format_code_guidance(symptom_code, lang, intent_tag)
            return {"reply": reply, "tools_used": tools_used, "provider_used": "template"}

        if lang == "hi":
            return {
                "reply": (
                    "मैं आपके NCMC कार्ड की समस्या तुरंत जांच सकता हूँ। कार्ड बंद होने के मुख्य कारण नए कार्ड का वॉलेट सक्रिय न होना, "
                    "ऑनलाइन टॉप-अप का चिप पर सिंक न होना, या गेट रीडर टाइमआउट होते हैं।\n\n"
                    "सटीक जांच के लिए कृपया अपने कार्ड के **अंतिम 4 अक्षर (last 4 characters)** बताएं (जैसे `C055` या `52D0`)।"
                ),
                "tools_used": [],
                "provider_used": "template",
            }
        if lang == "hinglish":
            return {
                "reply": (
                    "Main aapke NCMC card ki issue abhi check kar sakta hoon. Gate pe card na chalne ke aam reasons hain: "
                    "(1) naya card abhi counter/TOM par activate nahi hua, (2) online top-up chip par sync hona baaki hai, ya (3) gate reader timeout.\n\n"
                    "Exact status batane ke liye kripya apne card ke **last 4 characters** (jaise `C055` ya `52D0`) share karein."
                ),
                "tools_used": [],
                "provider_used": "template",
            }
        return {
            "reply": (
                "I can help diagnose NCMC gate issues (new card activation, pending online top-ups, reader timeouts, or bank blocks). "
                "Tell me what happened at the gate or share the **last 4 characters** of your card (for example, `C055` or `52D0`)."
            ),
            "tools_used": [],
            "provider_used": "template",
        }

    diag = diagnose_card(suffix)
    if not diag.get("found"):
        return {
            "reply": f"I could not find an NCMC card ending in `{suffix}` in the loaded transit records. Please double-check the last 4 characters.",
            "tools_used": ["get_card_status"],
            "provider_used": "template",
        }

    if diag.get("multiple_matches"):
        return {
            "reply": f"Multiple cards end in `{suffix}`: {', '.join(diag['matches'])}. Please specify the full masked reference.",
            "tools_used": ["get_card_status"],
            "provider_used": "template",
        }

    guided = build_station_guidance(diag)
    code = guided.get("latest_decline_code")
    verdict = guided.get("verdict")

    if did_not_work and (history or "raise" in lower_t or "complaint" in lower_t or "escalat" in lower_t):
        case = raise_case(
            card_suffix=suffix,
            summary=f"Commuter reported issue unresolved for card {guided['card_ref']} ({code or verdict}): {clean_text[:180]}",
            category=code or "UNRESOLVED",
        )
        return {
            "reply": (
                f"I have logged an escalation case (`{case['case_id']}`) for card `{guided['card_ref']}` "
                f"with **{case['owner']}**. Expected review SLA: within **{case['sla_hours']} hours**."
            ),
            "tools_used": ["get_card_status", "raise_case"],
            "case": case,
            "provider_used": "template",
        }

    reply, tools_used = _format_card_followup(guided, clean_text, lang)
    return {
        "reply": reply,
        "tools_used": tools_used,
        "diagnosis": guided,
        "provider_used": "template",
    }


def _execute_assistant_tool(tool_name: str, tool_args: Dict[str, Any]) -> Dict[str, Any]:
    """Execute one of the 3 allowed assistant tools."""
    fn = ASSISTANT_TOOL_MAP.get(tool_name)
    if fn is None:
        raise ValueError(f"Tool '{tool_name}' is not permitted in Commuter Assistant.")
    return fn(**tool_args)


def _extract_gemini_tools_used(chat: Any) -> List[str]:
    """Inspect Gemini AFC chat history for tool function call names."""
    used: List[str] = []
    try:
        for msg in chat.get_history():
            for part in getattr(msg, "parts", None) or []:
                fc = getattr(part, "function_call", None)
                name = getattr(fc, "name", None) if fc is not None else None
                if name and name not in used:
                    used.append(name)
    except Exception:
        pass
    return used


def handle_assistant_message(session_id: str, text: str) -> Dict[str, Any]:
    """Process one commuter message using active provider (Anthropic effort='low') with failover or smart fallback."""
    clean_sid = (session_id or "default_assistant").strip()
    clean_text = (text or "").strip()
    if not clean_text:
        raise ValueError("Message text cannot be empty.")

    history = ASSISTANT_SESSIONS.setdefault(clean_sid, [])
    vault = PrivacyVault(session_id=f"assistant_{clean_sid}")
    p_tok = set_active_privacy_vault(vault)

    try:
        sanitized_text = vault.tokenize_text(clean_text, source="assistant_prompt")
        sanitized_history = [
            {"role": h["role"], "text": vault.tokenize_text(h["text"], source="assistant_history")}
            for h in history[-6:]
        ]

        provider = analyst_agent.provider
        reply_text = ""
        tools_used: List[str] = []
        provider_used = "template"
        extra: Dict[str, Any] = {}

        def _try_gemini() -> Tuple[str, List[str]]:
            if not (analyst_agent.is_configured and GENAI_AVAILABLE):
                raise RuntimeError("Gemini unavailable")
            client = analyst_agent.get_client()
            if client is None:
                raise RuntimeError("Gemini client unavailable")
            config = types.GenerateContentConfig(
                tools=ASSISTANT_TOOLS,
                system_instruction=SYSTEM_INSTRUCTION_ASSISTANT,
                temperature=0.2,
            )
            chat = client.chats.create(model=analyst_agent.model_name, config=config)
            ctx_lines = [f"{h['role']}: {h['text']}" for h in sanitized_history]
            prompt_msg = ("\n".join(ctx_lines) + "\nuser: " + sanitized_text) if ctx_lines else sanitized_text
            resp = chat.send_message(prompt_msg)
            out = (getattr(resp, "text", "") or "").strip()
            used = _extract_gemini_tools_used(chat)
            if not out and used:
                follow = chat.send_message("Summarize the answer clearly for the commuter using only the tool results.")
                out = (getattr(follow, "text", "") or "").strip()
            return out, used

        def _try_openai() -> Tuple[str, List[str]]:
            if not analyst_agent.is_openai_configured:
                raise RuntimeError("OpenAI unavailable")
            out, act = analyst_agent.openai_client.execute_reasoning_loop(
                system_instruction=SYSTEM_INSTRUCTION_ASSISTANT,
                user_prompt=sanitized_text,
                history=sanitized_history,
                tool_executor=_execute_assistant_tool,
                tools=to_openai_tools(ASSISTANT_TOOL_SPECS),
                max_steps=6,
            )
            return (out or "").strip(), [a["tool"] for a in act]

        def _try_anthropic() -> Tuple[str, List[str]]:
            if not analyst_agent.is_anthropic_configured:
                raise RuntimeError("Anthropic unavailable")
            low_effort_client = AnthropicAnalystClient(
                api_key=analyst_agent.anthropic_client.api_key,
                model=analyst_agent.anthropic_model,
                effort="low",
            )
            out, act = low_effort_client.execute_reasoning_loop(
                system_instruction=SYSTEM_INSTRUCTION_ASSISTANT,
                user_prompt=sanitized_text,
                history=sanitized_history,
                tool_executor=_execute_assistant_tool,
                tools=to_anthropic_tools(ASSISTANT_TOOL_SPECS),
                max_steps=6,
            )
            return (out or "").strip(), [a["tool"] for a in act]

        runners = {
            "gemini": _try_gemini,
            "openai": _try_openai,
            "anthropic": _try_anthropic,
        }

        if provider in runners:
            order = [provider]
            if analyst_agent.enable_failover:
                order.extend(p for p in ("gemini", "openai", "anthropic") if p != provider)
            for cand in order:
                try:
                    cand_reply, cand_tools = runners[cand]()
                    if cand_reply:
                        reply_text = cand_reply
                        tools_used = cand_tools
                        provider_used = cand
                        break
                except Exception as exc:
                    logger.warning("Assistant %s call failed (%s).", cand, exc)

        if not reply_text:
            fb = _template_assistant_reply(clean_text, history)
            reply_text = fb["reply"]
            tools_used = fb["tools_used"]
            provider_used = fb["provider_used"]
            if "case" in fb:
                extra["case"] = fb["case"]

        final_reply = vault.rehydrate_text(reply_text)
        history.append({"role": "user", "text": clean_text})
        history.append({"role": "assistant", "text": final_reply})

        return {
            "success": True,
            "session_id": clean_sid,
            "reply": final_reply,
            "provider_used": provider_used,
            "tools_used": tools_used,
            **extra,
        }
    finally:
        reset_active_privacy_vault(p_tok)


def classify_station_problem(text: str) -> Dict[str, Any]:
    """Scrub free-text via PrivacyVault and classify likely decline_code across active LLM or DB-backed rules."""
    clean_text = (text or "").strip()
    if not clean_text:
        raise ValueError("Problem description cannot be empty.")

    vault = PrivacyVault(session_id="station_classify")
    scrubbed = vault.tokenize_text(clean_text, source="station_classify")

    # Deterministic keyword baseline (order matters: specific activation/top-up/block/QR before generic gate/beep)
    low = scrubbed.lower()
    if any(k in low for k in (
        "brand new", "new card", "naya card", "never used", "not created", "transit service",
        "first time", "first tap", "pehli baar", "activate", "wallet not",
    )):
        code_guess = "SVC_NOT_CREATED"
    elif any(k in low for k in (
        "topup", "top-up", "top up", "recharged", "online", "pending", "app shows", "balance", "paisa kat", "low bal",
    )):
        code_guess = "INSUFF_OFFLINE_BAL"
    elif any(k in low for k in ("block", "blocked", "frozen", "bank block", "hotlist")):
        code_guess = "CARD_BLOCKED"
    elif "qr" in low:
        code_guess = "QR_EXPIRED"
    elif "token" in low:
        code_guess = "TOKEN_INVALID"
    elif any(k in low for k in ("timeout", "reader", "gate", "slow", "beep", "sunlight", "read error")):
        code_guess = "READ_TIMEOUT"
    else:
        code_guess = "INSUFF_OFFLINE_BAL"

    dc_info = lookup_decline_code(code_guess)
    fallback_reason = (
        f"{dc_info['plain_reason_en']} Action: {dc_info['staff_action']}"
        if dc_info.get("found")
        else "Most likely insufficient offline wallet balance on the card chip."
    )

    prompt = (
        "Pick the single most likely SMRC decline_code from "
        "[SVC_NOT_CREATED, INSUFF_OFFLINE_BAL, READ_TIMEOUT, CARD_BLOCKED, QR_EXPIRED, TOKEN_INVALID, SMRC_LOW_BAL] "
        "for this staff problem description and reply as JSON {\"decline_code\": ..., \"reason\": ...} "
        "with a concise one-line reason:\n\n" + scrubbed
    )
    raw, src = analyst_agent._generate_plain_text(prompt, max_tokens=256)
    if raw:
        try:
            m = re.search(r"\{.*\}", raw, re.DOTALL)
            if m:
                parsed = json.loads(m.group(0))
                if parsed.get("decline_code") and parsed.get("reason"):
                    return {
                        "decline_code": str(parsed["decline_code"]).strip().upper(),
                        "reason": str(parsed["reason"]).strip(),
                        "source": src or analyst_agent.provider,
                    }
        except Exception:
            pass

    return {
        "decline_code": code_guess,
        "reason": fallback_reason,
        "source": "rules",
    }
