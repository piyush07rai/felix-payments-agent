"""Own-cards-only NCMC issuer bank scorecard and cardholder decline feed."""

from typing import Any, Dict, List, Optional

from app.database import get_connection, get_db_path, get_gate_transaction_count
from app.privacy import PrivacyVault

SUPPORTED_BANKS = (
    "Kaveri Bank",
    "Narmada Bank",
    "Godavari Bank",
    "Tapti Bank",
)


def list_supported_banks() -> List[str]:
    """Return distinct NCMC issuer banks from SQLite, falling back to defaults if empty."""
    db_path = get_db_path()
    if db_path.exists() and get_gate_transaction_count() > 0:
        try:
            with get_connection(read_only=True) as conn:
                rows = conn.execute(
                    """
                    SELECT DISTINCT issuer_bank
                    FROM gate_transactions
                    WHERE media_type = 'NCMC' AND issuer_bank IS NOT NULL AND TRIM(issuer_bank) != ''
                    ORDER BY issuer_bank ASC;
                    """
                ).fetchall()
                banks = [str(r["issuer_bank"]).strip() for r in rows if r["issuer_bank"]]
                if banks:
                    return banks
        except Exception:
            pass
    return list(SUPPORTED_BANKS)


def resolve_bank_name(bank_query: str) -> Optional[str]:
    """Resolve exact or short bank name (e.g. 'Godavari' -> 'Godavari Bank'), or None if unknown."""
    raw = (bank_query or "").strip().lower()
    if not raw:
        return None
    for bank in list_supported_banks():
        if raw == bank.lower() or raw == bank.lower().replace(" bank", ""):
            return bank
    return None


def get_issuer_scorecard(bank_query: str) -> Optional[Dict[str, Any]]:
    """Return own-cards-only NCMC metrics for one bank plus all-bank average benchmarks."""
    bank_name = resolve_bank_name(bank_query)
    if bank_name is None:
        return None

    db_path = get_db_path()
    if not db_path.exists() or get_gate_transaction_count() == 0:
        return None

    with get_connection(read_only=True) as conn:
        own = conn.execute(
            """
            SELECT
                COUNT(*) AS taps,
                SUM(CASE WHEN result = 'SUCCESS' THEN 1 ELSE 0 END) AS successes,
                SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) AS declines,
                SUM(CASE WHEN first_transit_tap = 1 THEN 1 ELSE 0 END) AS first_taps,
                SUM(CASE WHEN first_transit_tap = 1 AND result = 'SUCCESS' THEN 1 ELSE 0 END) AS first_tap_successes,
                SUM(CASE WHEN first_transit_tap = 1 AND decline_code = 'SVC_NOT_CREATED' THEN 1 ELSE 0 END) AS first_tap_svc_declines,
                SUM(CASE WHEN online_topup_pending = 1 THEN 1 ELSE 0 END) AS topup_pending_taps,
                SUM(CASE WHEN online_topup_pending = 1 AND result = 'DECLINED' THEN 1 ELSE 0 END) AS topup_pending_declines
            FROM gate_transactions
            WHERE media_type = 'NCMC' AND issuer_bank = ?;
            """,
            (bank_name,),
        ).fetchone()

        bench = conn.execute(
            """
            SELECT
                COUNT(*) AS taps,
                SUM(CASE WHEN result = 'SUCCESS' THEN 1 ELSE 0 END) AS successes,
                SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) AS declines,
                SUM(CASE WHEN first_transit_tap = 1 THEN 1 ELSE 0 END) AS first_taps,
                SUM(CASE WHEN first_transit_tap = 1 AND result = 'SUCCESS' THEN 1 ELSE 0 END) AS first_tap_successes,
                SUM(CASE WHEN first_transit_tap = 1 AND decline_code = 'SVC_NOT_CREATED' THEN 1 ELSE 0 END) AS first_tap_svc_declines,
                SUM(CASE WHEN online_topup_pending = 1 THEN 1 ELSE 0 END) AS topup_pending_taps,
                SUM(CASE WHEN online_topup_pending = 1 AND result = 'DECLINED' THEN 1 ELSE 0 END) AS topup_pending_declines
            FROM gate_transactions
            WHERE media_type = 'NCMC' AND issuer_bank IS NOT NULL;
            """
        ).fetchone()

        top_codes_rows = conn.execute(
            """
            SELECT decline_code AS code, COUNT(*) AS count
            FROM gate_transactions
            WHERE media_type = 'NCMC' AND issuer_bank = ? AND decline_code IS NOT NULL AND TRIM(decline_code) != ''
            GROUP BY decline_code
            ORDER BY count DESC, code ASC;
            """,
            (bank_name,),
        ).fetchall()

        comp_rows = conn.execute(
            """
            SELECT COALESCE(theme, 'unclassified') AS theme, COUNT(*) AS count
            FROM complaints
            WHERE issuer_bank = ?
            GROUP BY theme
            ORDER BY count DESC, theme ASC;
            """,
            (bank_name,),
        ).fetchall()

    def _pct(num: Any, den: Any) -> float:
        n = int(num or 0)
        d = int(den or 0)
        return round(100.0 * n / d, 2) if d > 0 else 0.0

    own_taps = int(own["taps"] or 0)
    top_codes: List[Dict[str, Any]] = [
        {
            "code": str(r["code"]),
            "count": int(r["count"]),
            "rate_pct": _pct(r["count"], own_taps),
        }
        for r in top_codes_rows
    ]

    complaints_by_theme = [
        {"theme": str(r["theme"]), "count": int(r["count"])}
        for r in comp_rows
    ]

    return {
        "bank": bank_name,
        "taps": own_taps,
        "declines": int(own["declines"] or 0),
        "success_rate": _pct(own["successes"], own_taps),
        "first_tap_count": int(own["first_taps"] or 0),
        "first_tap_success_rate": _pct(own["first_tap_successes"], own["first_taps"]),
        "first_tap_svc_not_created_rate": _pct(own["first_tap_svc_declines"], own["first_taps"]),
        "topup_pending_taps": int(own["topup_pending_taps"] or 0),
        "topup_pending_declines": int(own["topup_pending_declines"] or 0),
        "topup_pending_decline_rate": _pct(own["topup_pending_declines"], own["topup_pending_taps"]),
        "top_decline_codes": top_codes,
        "complaints_routed": {
            "total": sum(c["count"] for c in complaints_by_theme),
            "by_theme": complaints_by_theme,
        },
        "benchmark_all_banks": {
            "success_rate": _pct(bench["successes"], bench["taps"]),
            "first_tap_success_rate": _pct(bench["first_tap_successes"], bench["first_taps"]),
            "first_tap_svc_not_created_rate": _pct(bench["first_tap_svc_declines"], bench["first_taps"]),
            "topup_pending_decline_rate": _pct(bench["topup_pending_declines"], bench["topup_pending_taps"]),
        },
    }


def get_issuer_declines_feed(
    bank_query: str,
    since: Optional[str] = None,
    limit: int = 100,
) -> Optional[Dict[str, Any]]:
    """Stretch feed: declined NCMC taps for one bank with card token, decline code, and plain reason."""
    bank_name = resolve_bank_name(bank_query)
    if bank_name is None:
        return None

    sql = """
        SELECT g.ts, g.station, g.gate_id, g.card_ref, g.decline_code,
               d.plain_reason_en, d.plain_reason_hi, d.commuter_fix
        FROM gate_transactions g
        LEFT JOIN decline_codes d ON UPPER(g.decline_code) = UPPER(d.code)
        WHERE g.media_type = 'NCMC'
          AND g.issuer_bank = ?
          AND g.result = 'DECLINED'
    """
    params: List[Any] = [bank_name]
    if since:
        sql += " AND g.ts >= ?"
        params.append(since.strip())
    sql += " ORDER BY g.ts DESC LIMIT ?;"
    params.append(limit)

    vault = PrivacyVault(session_id=f"issuer_feed_{bank_name}")
    with get_connection(read_only=True) as conn:
        rows = conn.execute(sql, params).fetchall()

    feed: List[Dict[str, Any]] = []
    for r in rows:
        raw_ref = str(r["card_ref"] or "")
        card_token = (
            vault.get_or_create_token("CARD_REF", raw_ref, masked_preview=raw_ref, source="issuer_declines_feed")
            if raw_ref
            else None
        )
        feed.append({
            "ts": r["ts"],
            "station": r["station"],
            "gate_id": r["gate_id"],
            "card_token": card_token,
            "code": r["decline_code"],
            "plain_reason": r["plain_reason_en"] or "Card declined at metro gate.",
            "plain_reason_hi": r["plain_reason_hi"],
            "commuter_fix": r["commuter_fix"],
        })

    return {
        "bank": bank_name,
        "since": since,
        "count": len(feed),
        "declines": feed,
    }
