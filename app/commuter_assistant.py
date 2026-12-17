"""Commuter Assistant for SMRC Metro NCMC cards (strictly scoped 3-tool chat agent)."""

import json
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.agent import GENAI_AVAILABLE, analyst_agent, types
from app.anthropic_client import AnthropicAnalystClient
from app.card_diagnosis import build_station_guidance, diagnose_card, get_escalation_contact
from app.database import get_connection, init_database
from app.privacy import PrivacyVault, reset_active_privacy_vault, set_active_privacy_vault
from app.transit.tools import lookup_decline_code, to_anthropic_tools, to_openai_tools

logger = logging.getLogger("app.commuter_assistant")

SYSTEM_INSTRUCTION_ASSISTANT = """You are the SMRC Metro Commuter Card Assistant helping riders resolve NCMC (RuPay transit card) gate issues.

STRICT RULES:
1. LANGUAGE MATCHING: Always reply in the same language and script the commuter used (English, Hindi in Devanagari, or Hinglish in Latin script).
2. ASK FOR LAST 4 CHARACTERS: If the commuter has not provided the last 4 characters of their card (e.g. C055 or 52D0), politely ask for the last 4 characters first before guessing.
3. DIAGNOSE FIRST: Once you have the 4-character suffix, call `get_card_status(card_suffix)` first. If a decline code is present, also check `lookup_decline_code(code)` if needed, and give the specific actionable fix from the tool result.
4. NO OVER-PROMISING: Never promise a refund or a timeline beyond the SLA returned by `get_card_status` (`escalation_sla_hours`).
5. PRIVACY & ISOLATION: Never reveal information about any other cards. Preserve surrogate tokens like `{{CARD_REF_1}}` in tool calls and responses.
6. ESCALATE WHEN UNRESOLVED: If the commuter says the suggested fix did not work (or remains stuck after trying), call `raise_case(card_suffix, summary, category)` and share the returned `case_id` and SLA.
7. NO SQL / NO INVENTED NUMBERS: You have NO SQL query tools. Only state facts returned by your tools.
"""

# In-memory session store for commuter assistant conversations
ASSISTANT_SESSIONS: Dict[str, List[Dict[str, str]]] = {}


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
        "verdict": guided.get("verdict"),
        "latest_decline_code": guided.get("latest_decline_code"),
        "latest_decline": guided.get("latest_decline"),
        "flags": guided.get("flags"),
        "commuter_script": guided.get("commuter_script"),
        "escalation_owner": guided.get("owner"),
        "escalation_sla_hours": contact.get("sla_hours"),
        "escalation_contact_name": contact.get("name"),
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


def _extract_suffix_from_text(text: str) -> Optional[str]:
    """Extract a likely 4-character hex/alphanumeric card suffix from commuter text."""
    m_full = re.search(r"\bXXXX([0-9A-Fa-f]{4})\b", text or "")
    if m_full:
        return m_full.group(1).upper()
    # Look for 4-char tokens containing at least one digit (avoids ordinary 4-letter English words)
    for tok in re.findall(r"\b[0-9A-Za-z]{4}\b", text or ""):
        if any(ch.isdigit() for ch in tok):
            return tok.upper()
    return None


def _template_assistant_reply(text: str, history: List[Dict[str, str]]) -> Dict[str, Any]:
    """Deterministic English fallback reply built from diagnose_card when no LLM is configured."""
    suffix = _extract_suffix_from_text(text)
    if not suffix:
        for turn in reversed(history):
            if turn.get("role") == "user":
                suffix = _extract_suffix_from_text(turn.get("text", ""))
                if suffix:
                    break

    if not suffix:
        return {
            "reply": (
                "I can check your NCMC card right away. Please share the last 4 characters "
                "printed or shown for your card (for example, C055 or 52D0)."
            ),
            "tools_used": [],
            "provider_used": "template",
        }

    # Check if user reports the fix did not work
    lower_t = (text or "").lower()
    did_not_work = any(
        phrase in lower_t
        for phrase in ("didn't work", "did not work", "not working", "still failing", "nahi chala", "still failed")
    )

    diag = diagnose_card(suffix)
    if not diag.get("found"):
        return {
            "reply": f"I could not find an NCMC card ending in {suffix}. Please double-check the last 4 characters.",
            "tools_used": ["get_card_status"],
            "provider_used": "template",
        }

    if diag.get("multiple_matches"):
        return {
            "reply": f"Multiple cards end in {suffix}: {', '.join(diag['matches'])}. Please specify the full masked reference.",
            "tools_used": ["get_card_status"],
            "provider_used": "template",
        }

    guided = build_station_guidance(diag)
    verdict = guided.get("verdict")
    code = guided.get("latest_decline_code")
    script_en = (guided.get("commuter_script") or {}).get("en", "")
    contact = guided.get("escalation_contact") or {}
    sla = contact.get("sla_hours", 24)
    owner = guided.get("owner", "SMRC")

    if did_not_work and history:
        case = raise_case(
            card_suffix=suffix,
            summary=f"Commuter reported fix did not work for card {guided['card_ref']} ({code or verdict}).",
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

    code_part = f" (`{code}`)" if code else ""
    reply = (
        f"Card `{guided['card_ref']}` diagnosis: **{verdict}**{code_part}. "
        f"{script_en} (Owner: {owner}; escalation SLA if needed: {sla} hours.)"
    )
    return {
        "reply": reply,
        "tools_used": ["get_card_status"],
        "diagnosis": guided,
        "provider_used": "template",
    }


def _execute_assistant_tool(tool_name: str, tool_args: Dict[str, Any]) -> Dict[str, Any]:
    """Execute one of the 3 allowed assistant tools."""
    fn = ASSISTANT_TOOL_MAP.get(tool_name)
    if fn is None:
        raise ValueError(f"Tool '{tool_name}' is not permitted in Commuter Assistant.")
    return fn(**tool_args)


def handle_assistant_message(session_id: str, text: str) -> Dict[str, Any]:
    """Process one commuter message using active provider (Anthropic effort='low') or template fallback."""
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

        if provider == "gemini" and analyst_agent.is_configured and GENAI_AVAILABLE:
            try:
                client = analyst_agent.get_client()
                if client is not None:
                    config = types.GenerateContentConfig(
                        tools=ASSISTANT_TOOLS,
                        system_instruction=SYSTEM_INSTRUCTION_ASSISTANT,
                        temperature=0.2,
                    )
                    chat = client.chats.create(model=analyst_agent.model_name, config=config)
                    ctx_lines = [f"{h['role']}: {h['text']}" for h in sanitized_history]
                    prompt_msg = ("\n".join(ctx_lines) + "\nuser: " + sanitized_text) if ctx_lines else sanitized_text
                    resp = chat.send_message(prompt_msg)
                    reply_text = (getattr(resp, "text", "") or "").strip()
                    if reply_text:
                        provider_used = "gemini"
            except Exception as exc:
                logger.warning("Assistant Gemini call failed (%s); falling back.", exc)

        elif provider == "openai" and analyst_agent.is_openai_configured:
            try:
                reply_text, act = analyst_agent.openai_client.execute_reasoning_loop(
                    system_instruction=SYSTEM_INSTRUCTION_ASSISTANT,
                    user_prompt=sanitized_text,
                    history=sanitized_history,
                    tool_executor=_execute_assistant_tool,
                    tools=to_openai_tools(ASSISTANT_TOOL_SPECS),
                    max_steps=6,
                )
                tools_used = [a["tool"] for a in act]
                if reply_text:
                    provider_used = "openai"
            except Exception as exc:
                logger.warning("Assistant OpenAI call failed (%s); falling back.", exc)

        elif provider == "anthropic" and analyst_agent.is_anthropic_configured:
            try:
                # Override effort to 'low' specifically for the commuter assistant route
                low_effort_client = AnthropicAnalystClient(
                    api_key=analyst_agent.anthropic_client.api_key,
                    model=analyst_agent.anthropic_model,
                    effort="low",
                )
                reply_text, act = low_effort_client.execute_reasoning_loop(
                    system_instruction=SYSTEM_INSTRUCTION_ASSISTANT,
                    user_prompt=sanitized_text,
                    history=sanitized_history,
                    tool_executor=_execute_assistant_tool,
                    tools=to_anthropic_tools(ASSISTANT_TOOL_SPECS),
                    max_steps=6,
                )
                tools_used = [a["tool"] for a in act]
                if reply_text:
                    provider_used = "anthropic"
            except Exception as exc:
                logger.warning("Assistant Anthropic call failed (%s); falling back.", exc)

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
    """Stretch helper: scrub free-text via PrivacyVault and classify likely decline_code."""
    clean_text = (text or "").strip()
    if not clean_text:
        raise ValueError("Problem description cannot be empty.")

    vault = PrivacyVault(session_id="station_classify")
    scrubbed = vault.tokenize_text(clean_text, source="station_classify")

    # Deterministic keyword baseline
    low = scrubbed.lower()
    if any(k in low for k in ("new card", "never used", "not created", "service", "first time", "pehli baar")):
        guess = ("SVC_NOT_CREATED", "Card offline transit wallet/service likely needs one-time activation at a counter or TOM.")
    elif any(k in low for k in ("topup", "top-up", "recharged online", "pending", "app shows", "balance")):
        guess = ("INSUFF_OFFLINE_BAL", "Chip offline balance is low or a pending online top-up has not been tapped onto the card.")
    elif any(k in low for k in ("timeout", "reader", "gate", "slow", "beep", "sunlight")):
        guess = ("READ_TIMEOUT", "Gate reader timed out before finishing card read; try an adjacent A-4.0 gate.")
    elif any(k in low for k in ("block", "frozen", "bank block")):
        guess = ("CARD_BLOCKED", "Card appears blocked by the issuing bank.")
    elif "qr" in low:
        guess = ("QR_EXPIRED", "QR ticket expired or could not be scanned.")
    elif "token" in low:
        guess = ("TOKEN_INVALID", "Single-journey token invalid; swap at the counter.")
    else:
        guess = ("INSUFF_OFFLINE_BAL", "Most likely insufficient offline wallet balance on the card chip.")

    # Optional active LLM refinement (strictly from scrubbed text)
    if analyst_agent.provider == "gemini" and analyst_agent.is_configured and GENAI_AVAILABLE:
        try:
            client = analyst_agent.get_client()
            if client is not None:
                prompt = (
                    "Pick the single most likely SMRC decline_code from "
                    "[SVC_NOT_CREATED, INSUFF_OFFLINE_BAL, READ_TIMEOUT, CARD_BLOCKED, QR_EXPIRED, TOKEN_INVALID, SMRC_LOW_BAL] "
                    "for this staff problem description and reply as JSON {\"decline_code\": ..., \"reason\": ...} "
                    "with a one-line reason:\n\n" + scrubbed
                )
                resp = client.models.generate_content(model=analyst_agent.model_name, contents=prompt)
                raw = (getattr(resp, "text", "") or "").strip()
                m = re.search(r"\{.*\}", raw, re.DOTALL)
                if m:
                    parsed = json.loads(m.group(0))
                    if parsed.get("decline_code") and parsed.get("reason"):
                        return {
                            "decline_code": str(parsed["decline_code"]).strip().upper(),
                            "reason": str(parsed["reason"]).strip(),
                            "source": "gemini",
                        }
        except Exception:
            pass

    return {
        "decline_code": guess[0],
        "reason": guess[1],
        "source": "rules",
    }
