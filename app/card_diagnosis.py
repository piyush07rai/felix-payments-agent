"""Deterministic NCMC card lookup, diagnosis, scripts, and contact routing (no LLM)."""

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.database import get_connection, get_db_path, get_gate_transaction_count

CONTACTS_PATH = Path(__file__).resolve().parent.parent / "data" / "contacts.json"


def load_contacts() -> Dict[str, Any]:
    """Load escalation contacts and SLAs from data/contacts.json."""
    with open(CONTACTS_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def get_escalation_contact(
    owner: Optional[str],
    issuer_bank: Optional[str] = None,
    gate_vendor: Optional[str] = None,
) -> Dict[str, Any]:
    """Resolve the escalation contact and SLA in hours for a decline owner."""
    contacts = load_contacts()
    owner_lower = (owner or "").strip().lower()

    if "afc" in owner_lower:
        vendors = contacts.get("afc_vendors", {})
        if gate_vendor and gate_vendor in vendors:
            return vendors[gate_vendor]
        return vendors.get("Vendor B") or next(iter(vendors.values()), contacts["smrc_customer_care"])

    if "issuer" in owner_lower:
        banks = contacts.get("issuer_banks", {})
        if issuer_bank and issuer_bank in banks:
            return banks[issuer_bank]
        return next(iter(banks.values()), contacts["smrc_customer_care"])

    return contacts.get("smrc_customer_care", {})


def _normalize_suffix(card_suffix: str) -> str:
    """Extract the 4-character card suffix (supporting 'C055' or 'XXXXC055')."""
    raw = re.sub(r"[^A-Za-z0-9]", "", (card_suffix or "").strip().upper())
    if len(raw) == 8 and raw.startswith("XXXX"):
        return raw[-4:]
    if len(raw) > 4:
        return raw[-4:]
    return raw


def _compute_verdict(latest_decline_code: Optional[str], online_topup_pending: Optional[int]) -> str:
    """Map latest decline code + flags to a plain-language deterministic verdict."""
    if not latest_decline_code:
        return "no recent decline"
    code = latest_decline_code.upper()
    if code == "SVC_NOT_CREATED":
        return "card needs transit service"
    if code == "INSUFF_OFFLINE_BAL":
        if online_topup_pending == 1:
            return "top-up pending, money is safe"
        return "low balance"
    if code == "READ_TIMEOUT":
        return "gate reader fault, not your card"
    if code == "CARD_BLOCKED":
        return "card blocked by bank"
    if code in ("SMRC_LOW_BAL",):
        return "low balance"
    return "low balance"


def diagnose_card(card_suffix: str) -> Dict[str, Any]:
    """Look up NCMC card(s) by last 4 characters and return a deterministic diagnosis (no LLM)."""
    clean_suffix = _normalize_suffix(card_suffix)
    if len(clean_suffix) != 4:
        return {
            "found": False,
            "multiple_matches": False,
            "card_suffix": clean_suffix,
            "matches": [],
            "error": "Please provide the last 4 characters of the NCMC card (e.g. C055).",
        }

    db_path = get_db_path()
    if not db_path.exists() or get_gate_transaction_count() == 0:
        return {
            "found": False,
            "multiple_matches": False,
            "card_suffix": clean_suffix,
            "matches": [],
            "error": "No transit gate dataset loaded.",
        }

    with get_connection(read_only=True) as conn:
        matched_rows = conn.execute(
            """
            SELECT DISTINCT card_ref
            FROM gate_transactions
            WHERE media_type = 'NCMC'
              AND card_ref IS NOT NULL
              AND UPPER(card_ref) LIKE ?
            ORDER BY card_ref ASC;
            """,
            (f"%{clean_suffix}",),
        ).fetchall()
        matched_refs = [str(r["card_ref"]) for r in matched_rows]

        if not matched_refs:
            return {
                "found": False,
                "multiple_matches": False,
                "card_suffix": clean_suffix,
                "matches": [],
                "error": f"No NCMC card found ending with '{clean_suffix}'.",
            }

        if len(matched_refs) > 1:
            return {
                "found": True,
                "multiple_matches": True,
                "card_suffix": clean_suffix,
                "matches": matched_refs,
            }

        target_ref = matched_refs[0]
        tap_rows = conn.execute(
            """
            SELECT txn_id, ts, station, gate_id, gate_vendor, gate_firmware,
                   issuer_bank, first_transit_tap, online_topup_pending,
                   offline_balance_inr, fare_inr, tap_duration_ms, result, decline_code
            FROM gate_transactions
            WHERE card_ref = ?
            ORDER BY ts DESC
            LIMIT 5;
            """,
            (target_ref,),
        ).fetchall()

        taps: List[Dict[str, Any]] = []
        latest_decline_tap: Optional[Dict[str, Any]] = None
        for r in tap_rows:
            tap_item = {
                "time": r["ts"],
                "station": r["station"],
                "gate": r["gate_id"],
                "gate_vendor": r["gate_vendor"],
                "firmware": r["gate_firmware"],
                "issuer_bank": r["issuer_bank"],
                "first_transit_tap": r["first_transit_tap"],
                "online_topup_pending": r["online_topup_pending"],
                "offline_balance_inr": r["offline_balance_inr"],
                "fare_inr": r["fare_inr"],
                "tap_duration_ms": r["tap_duration_ms"],
                "result": r["result"],
                "decline_code": r["decline_code"],
            }
            taps.append(tap_item)
            if latest_decline_tap is None and r["result"] == "DECLINED":
                latest_decline_tap = tap_item

        ref_tap = latest_decline_tap or (taps[0] if taps else {})
        latest_code = latest_decline_tap.get("decline_code") if latest_decline_tap else None

        decline_row: Optional[Dict[str, Any]] = None
        if latest_code:
            dc = conn.execute(
                """
                SELECT code, owner, plain_reason_en, plain_reason_hi,
                       commuter_fix, staff_action, media
                FROM decline_codes
                WHERE UPPER(code) = UPPER(?);
                """,
                (latest_code,),
            ).fetchone()
            if dc:
                decline_row = dict(dc)

    flags = {
        "first_transit_tap": ref_tap.get("first_transit_tap"),
        "online_topup_pending": ref_tap.get("online_topup_pending"),
    }
    verdict = _compute_verdict(latest_code, flags.get("online_topup_pending"))

    return {
        "found": True,
        "multiple_matches": False,
        "card_suffix": clean_suffix,
        "card_ref": target_ref,
        "issuer_bank": ref_tap.get("issuer_bank"),
        "latest_station": ref_tap.get("station"),
        "latest_gate": ref_tap.get("gate"),
        "latest_firmware": ref_tap.get("firmware"),
        "latest_vendor": ref_tap.get("gate_vendor"),
        "latest_decline_code": latest_code,
        "latest_decline": decline_row,
        "flags": flags,
        "verdict": verdict,
        "taps": taps,
    }


def build_station_guidance(diagnosis: Dict[str, Any]) -> Dict[str, Any]:
    """Attach bilingual commuter scripts, escalation SLA, and allowed station actions."""
    if not diagnosis.get("found") or diagnosis.get("multiple_matches"):
        return diagnosis

    verdict = diagnosis.get("verdict", "no recent decline")
    code = diagnosis.get("latest_decline_code")
    decline_row = diagnosis.get("latest_decline") or {}
    owner = decline_row.get("owner") or "SMRC"
    flags = diagnosis.get("flags") or {}
    pending = flags.get("online_topup_pending") == 1

    scripts_by_verdict = {
        "card needs transit service": {
            "en": (
                "Your NCMC card's offline transit wallet has not been created yet. "
                "We can enable it once at the ticket counter or top-up machine, and then it will work at all gates."
            ),
            "hi": (
                "आपके NCMC कार्ड का ऑफ़लाइन ट्रांजिट वॉलेट अभी तक सक्रिय नहीं हुआ है। "
                "इसे टिकट काउंटर या टॉप-अप मशीन पर केवल एक बार सक्रिय करा लें, इसके बाद यह सभी गेट पर काम करेगा।"
            ),
        },
        "top-up pending, money is safe": {
            "en": (
                "Your online top-up is safe, but it has not loaded onto the card chip yet. "
                "Please tap once at a top-up point / balance update terminal to write the money onto your card."
            ),
            "hi": (
                "आपका ऑनलाइन टॉप-अप पैसा पूरी तरह सुरक्षित है, लेकिन अभी कार्ड चिप पर लोड नहीं हुआ है। "
                "कृपया बैलेंस अपडेट टर्मिनल या टॉप-अप पॉइंट पर एक बार कार्ड टैप करें ताकि बैलेंस लोड हो जाए।"
            ),
        },
        "gate reader fault, not your card": {
            "en": (
                "Your card is fine — this gate reader timed out while reading it. "
                "Please try an adjacent gate (prefer A-4.0 gates G1/G2 where available), or we can issue a one-journey pass."
            ),
            "hi": (
                "आपके कार्ड में कोई खराबी नहीं है — यह गेट रीडर की तकनीकी देरी के कारण हुआ। "
                "कृपया पास के दूसरे गेट (जहां उपलब्ध हो, A-4.0 गेट G1/G2) का उपयोग करें, या हम आपको एक यात्रा पास दे सकते हैं।"
            ),
        },
        "low balance": {
            "en": (
                "The offline balance stored on your card chip is below the fare. "
                "Please recharge at the counter or top-up machine before tapping at the gate."
            ),
            "hi": (
                "आपके कार्ड चिप पर उपलब्ध ऑफ़लाइन बैलेंस किराए से कम है। "
                "कृपया गेट पर टैप करने से पहले काउंटर या टॉप-अप मशीन से रिचार्ज करा लें।"
            ),
        },
        "card blocked by bank": {
            "en": (
                "This card has been blocked by your issuing bank. "
                "Please call your bank to unblock or replace it; for this trip we can issue a ticket or pass."
            ),
            "hi": (
                "यह कार्ड आपके बैंक द्वारा ब्लॉक कर दिया गया है। "
                "कृपया कार्ड अनब्लॉक कराने के लिए अपने बैंक को कॉल करें; इस यात्रा के लिए आप काउंटर से टिकट ले सकते हैं।"
            ),
        },
        "no recent decline": {
            "en": "No recent decline was recorded on this card across its last 5 taps. Your card looks healthy.",
            "hi": "पिछले 5 टैप में इस कार्ड पर कोई असफल लेनदेन दर्ज नहीं हुआ है। आपका कार्ड सामान्य रूप से काम कर रहा है।",
        },
    }

    allowed_actions: List[Dict[str, str]] = []
    if code == "SVC_NOT_CREATED":
        allowed_actions.append({"action_type": "create_transit_service", "label": "Create transit service"})
    elif code == "INSUFF_OFFLINE_BAL" and pending:
        allowed_actions.append({"action_type": "push_pending_topup", "label": "Push pending top-up to card"})
    elif code is not None:
        allowed_actions.append({"action_type": "issue_one_journey_pass", "label": "Issue one-journey pass"})

    if code in ("SVC_NOT_CREATED", "INSUFF_OFFLINE_BAL") and pending:
        # Also allow fallback one-journey pass if commuter cannot wait
        allowed_actions.append({"action_type": "issue_one_journey_pass", "label": "Issue one-journey pass"})

    contact = get_escalation_contact(
        owner=owner,
        issuer_bank=diagnosis.get("issuer_bank"),
        gate_vendor=diagnosis.get("latest_vendor"),
    )

    return {
        **diagnosis,
        "owner": owner,
        "commuter_script": scripts_by_verdict.get(verdict, scripts_by_verdict["no recent decline"]),
        "escalation_contact": contact,
        "allowed_actions": allowed_actions,
    }
