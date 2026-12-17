"""SMRC workbook ingestion, data cleaning, and decline-code seeding for Felix Transit."""

import json
import logging
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import openpyxl

from app.database import get_connection, init_database

logger = logging.getLogger("app.transit.ingest")

ALLOWED_MEDIA_TYPES = ("NCMC", "QR (App)", "Token", "SMRC Card")

_NCMC_SYNONYMS = {
    "ncmc card",
    "ncmc",
    "rupay ncmc",
    "rupay-ncmc",
    "rupay_ncmc",
    "rupay ncmc card",
    "ncmc (rupay)",
    "mcmc",
}

_MEDIA_SYNONYMS = {
    **{syn: "NCMC" for syn in _NCMC_SYNONYMS},
    "qr": "QR (App)",
    "qr app": "QR (App)",
    "qr (app)": "QR (App)",
    "qr code": "QR (App)",
    "smrc": "SMRC Card",
    "smrc card": "SMRC Card",
    "token": "Token",
}

_VENDOR_PREFIX_MAP = {
    "A-": "Vendor A",
    "B-": "Vendor B",
}

DECLINE_CODE_ROWS: List[Tuple[str, str, str, str, str, str, str]] = [
    (
        "SVC_NOT_CREATED",
        "Issuer bank",
        "The card's transit service (offline wallet) was never created.",
        "कार्ड की ट्रांजिट सेवा (ऑफ़लाइन वॉलेट) कभी बनाई नहीं गई है।",
        "Create it at a ticket counter or top-up machine, one time only.",
        "Direct commuter to ticket counter or top-up machine for one-time offline transit wallet creation.",
        "NCMC",
    ),
    (
        "INSUFF_OFFLINE_BAL",
        "Issuer bank / acquirer",
        "On-chip offline balance is below the fare.",
        "कार्ड चिप पर ऑफ़लाइन बैलेंस किराए से कम है। यदि ऑनलाइन टॉप-अप लंबित है, तो आपका पैसा सुरक्षित है और अगली बार टॉप-अप पॉइंट पर टैप करने से लोड हो जाएगा।",
        "Recharge offline balance. If online_topup_pending = 1, your money is safe and will load at the next tap at a top-up point.",
        "Check pending top-up status; reassure commuter their money is safe and direct them to a top-up point.",
        "NCMC",
    ),
    (
        "READ_TIMEOUT",
        "AFC vendor",
        "The reader did not finish reading the card. Not the commuter's fault.",
        "गेट रीडर कार्ड को समय पर पढ़ नहीं सका। इसमें यात्री की कोई गलती नहीं है। दूसरे गेट (जहां उपलब्ध हो, A-4.0 गेट G1/G2) का उपयोग करें।",
        "Not your fault. Use another gate (A-4.0 gates G1/G2 where available).",
        "Route commuter to another gate (prefer A-4.0 gates G1/G2) and log reader timeout for AFC vendor.",
        "NCMC, SMRC Card",
    ),
    (
        "CARD_BLOCKED",
        "Issuer bank",
        "Card blocked by the issuing bank.",
        "कार्ड बैंक द्वारा ब्लॉक किया गया है। कृपया अपने बैंक को कॉल करें।",
        "Call the issuing bank to unblock or replace the card.",
        "Advise commuter to call their bank and offer an alternate ticket (QR or token).",
        "NCMC",
    ),
    (
        "QR_EXPIRED",
        "SMRC app",
        "QR ticket expired.",
        "QR टिकट समाप्त हो गया है। कृपया SMRC ऐप में फिर से जनरेट करें।",
        "Regenerate the QR ticket in the SMRC app.",
        "Ask commuter to regenerate the QR ticket in the SMRC app.",
        "QR (App)",
    ),
    (
        "TOKEN_INVALID",
        "SMRC",
        "Token not valid.",
        "टोकन मान्य नहीं है। कृपया काउंटर पर बदलवा लें।",
        "Swap the token at the ticket counter.",
        "Verify and swap the invalid token at the ticket counter.",
        "Token",
    ),
    (
        "SMRC_LOW_BAL",
        "SMRC",
        "SMRC card balance is low.",
        "SMRC कार्ड का बैलेंस कम है। कृपया रिचार्ज करें।",
        "Recharge your SMRC card at a counter or recharge machine.",
        "Direct commuter to recharge their SMRC card.",
        "SMRC Card",
    ),
]


def _clean_str(value: Any) -> Optional[str]:
    """Strip string values and turn empty strings into None."""
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def _clean_float(value: Any) -> Optional[float]:
    """Convert cell value to float or None when blank."""
    if value is None or str(value).strip() == "":
        return None
    return float(value)


def _parse_txn_datetime(value: Any) -> Tuple[str, int, bool]:
    """Parse ISO or DD/MM/YYYY HH:MM datetime into (ISO-8601 string, hour, was_slash_format)."""
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds"), value.hour, False

    raw = _clean_str(value)
    if not raw:
        raise ValueError("Missing txn_datetime")

    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            dt = datetime.strptime(raw, fmt)
            return dt.isoformat(timespec="seconds"), dt.hour, False
        except ValueError:
            pass

    for fmt in ("%d/%m/%Y %H:%M", "%d/%m/%Y %H:%M:%S"):
        try:
            dt = datetime.strptime(raw, fmt)
            return dt.isoformat(timespec="seconds"), dt.hour, True
        except ValueError:
            pass

    dt = datetime.fromisoformat(raw)
    return dt.isoformat(timespec="seconds"), dt.hour, False


def _normalize_media_type(value: Any) -> Tuple[Optional[str], bool]:
    """Normalize fare-media variants (e.g. RuPay NCMC, NCMC Card, ncmc -> NCMC)."""
    raw = _clean_str(value)
    if raw is None:
        return None, False
    collapsed = " ".join(raw.split())
    if collapsed in ALLOWED_MEDIA_TYPES:
        return collapsed, collapsed != raw
    canonical = _MEDIA_SYNONYMS.get(collapsed.lower())
    if canonical:
        return canonical, True
    return collapsed, collapsed != raw


def _infer_gate_vendor(vendor: Any, firmware: Any) -> Tuple[Optional[str], bool]:
    """Backfill blank gate_vendor using the firmware prefix ('A-' / 'B-')."""
    clean_vendor = _clean_str(vendor)
    if clean_vendor is not None:
        return clean_vendor, False

    fw = _clean_str(firmware) or ""
    for prefix, mapped_vendor in _VENDOR_PREFIX_MAP.items():
        if fw.startswith(prefix):
            return mapped_vendor, True
    return None, False


def _parse_yn_nullable(value: Any) -> Tuple[Optional[int], bool]:
    """Convert Y/N to 1/0 while preserving blanks as None."""
    if value is None:
        return None, False
    if isinstance(value, bool):
        return (1 if value else 0), False
    raw = str(value).strip()
    if raw == "":
        return None, False
    upper = raw.upper()
    if upper == "Y":
        return 1, True
    if upper == "N":
        return 0, True
    if upper in ("1", "0"):
        return int(upper), False
    raise ValueError(f"Unexpected Y/N flag value: {value!r}")


def _parse_complaint_date(value: Any) -> Optional[str]:
    """Normalize Excel complaint date (datetime, serial number, or string) to YYYY-MM-DD."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (int, float)):
        # Excel 1900 epoch serial date
        dt = datetime(1899, 12, 30) + timedelta(days=float(value))
        return dt.date().isoformat()
    raw = _clean_str(value)
    if not raw:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            pass
    return raw


def seed_decline_codes(conn: Optional[sqlite3.Connection] = None) -> int:
    """Idempotently seed the 7 SMRC/NCMC decline code reference rows."""
    sql = """
        INSERT INTO decline_codes (
            code, owner, plain_reason_en, plain_reason_hi,
            commuter_fix, staff_action, media
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(code) DO UPDATE SET
            owner = excluded.owner,
            plain_reason_en = excluded.plain_reason_en,
            plain_reason_hi = excluded.plain_reason_hi,
            commuter_fix = excluded.commuter_fix,
            staff_action = excluded.staff_action,
            media = excluded.media;
    """
    if conn is not None:
        conn.executemany(sql, DECLINE_CODE_ROWS)
        return len(DECLINE_CODE_ROWS)

    with get_connection() as own_conn:
        own_conn.executemany(sql, DECLINE_CODE_ROWS)
    return len(DECLINE_CODE_ROWS)


def _read_sheet_rows(ws: Any) -> Tuple[Dict[str, int], List[Tuple[Any, ...]]]:
    """Read header index map and non-empty data rows from an openpyxl worksheet."""
    iterator = ws.iter_rows(values_only=True)
    header_row = next(iterator, None)
    if not header_row:
        raise ValueError(f"Worksheet '{ws.title}' has no header row.")

    col_idx = {
        str(col).strip(): idx
        for idx, col in enumerate(header_row)
        if col is not None and str(col).strip()
    }
    rows = [row for row in iterator if any(cell is not None and str(cell).strip() != "" for cell in row)]
    return col_idx, rows


def _cell(row: Tuple[Any, ...], col_idx: Dict[str, int], name: str) -> Any:
    """Safely extract cell value by column name."""
    idx = col_idx.get(name)
    if idx is None or idx >= len(row):
        return None
    return row[idx]


def load_smrc_workbook(
    path: Union[str, Path],
    replace: bool = True,
    display_filename: Optional[str] = None,
) -> Dict[str, Any]:
    """Load and clean Gate_Transactions and Commuter_Complaints from an SMRC .xlsx workbook."""
    workbook_path = Path(path)
    if not workbook_path.exists():
        raise FileNotFoundError(f"SMRC workbook not found: {workbook_path}")

    init_database()

    wb = openpyxl.load_workbook(workbook_path, read_only=True, data_only=True)
    try:
        if "Gate_Transactions" not in wb.sheetnames:
            raise ValueError("Missing required worksheet 'Gate_Transactions'")
        if "Commuter_Complaints" not in wb.sheetnames:
            raise ValueError("Missing required worksheet 'Commuter_Complaints'")

        gt_idx, gt_rows = _read_sheet_rows(wb["Gate_Transactions"])
        cc_idx, cc_rows = _read_sheet_rows(wb["Commuter_Complaints"])
    finally:
        wb.close()

    stats: Dict[str, int] = {
        "rows_read": len(gt_rows),
        "duplicates_dropped": 0,
        "slash_dates_parsed": 0,
        "media_type_normalized": 0,
        "vendor_backfilled": 0,
        "yn_converted": 0,
        "card_ref_preserved": 0,
        "gate_rows_loaded": 0,
        "complaints_loaded": 0,
        "decline_codes_seeded": 0,
    }

    seen_txn_ids = set()
    cleaned_gate_rows: List[Tuple[Any, ...]] = []

    for row in gt_rows:
        txn_id = _clean_str(_cell(row, gt_idx, "txn_id"))
        if not txn_id:
            continue
        if txn_id in seen_txn_ids:
            stats["duplicates_dropped"] += 1
            continue
        seen_txn_ids.add(txn_id)

        ts_iso, hour, was_slash = _parse_txn_datetime(_cell(row, gt_idx, "txn_datetime"))
        if was_slash:
            stats["slash_dates_parsed"] += 1

        media_type, media_fixed = _normalize_media_type(_cell(row, gt_idx, "media_type"))
        if media_fixed:
            stats["media_type_normalized"] += 1

        firmware = _clean_str(_cell(row, gt_idx, "gate_firmware"))
        vendor, vendor_fixed = _infer_gate_vendor(_cell(row, gt_idx, "gate_vendor"), firmware)
        if vendor_fixed:
            stats["vendor_backfilled"] += 1

        first_tap, tap_conv = _parse_yn_nullable(_cell(row, gt_idx, "first_transit_tap"))
        topup_pending, topup_conv = _parse_yn_nullable(_cell(row, gt_idx, "online_topup_pending"))
        if tap_conv:
            stats["yn_converted"] += 1
        if topup_conv:
            stats["yn_converted"] += 1

        card_ref = _clean_str(_cell(row, gt_idx, "card_ref"))
        if card_ref is not None:
            stats["card_ref_preserved"] += 1

        raw_result = _clean_str(_cell(row, gt_idx, "result"))
        clean_result = raw_result.upper() if raw_result else None
        raw_code = _clean_str(_cell(row, gt_idx, "decline_code"))
        clean_code = raw_code.upper() if raw_code else None

        cleaned_gate_rows.append((
            txn_id,
            ts_iso,
            _clean_str(_cell(row, gt_idx, "day_of_week")),
            hour,
            _clean_str(_cell(row, gt_idx, "station")),
            _clean_str(_cell(row, gt_idx, "gate_id")),
            vendor,
            firmware,
            media_type,
            _clean_str(_cell(row, gt_idx, "issuer_bank")),
            card_ref,
            first_tap,
            _clean_float(_cell(row, gt_idx, "offline_balance_inr")),
            _clean_float(_cell(row, gt_idx, "fare_inr")),
            topup_pending,
            _clean_float(_cell(row, gt_idx, "tap_duration_ms")),
            clean_result,
            clean_code,
        ))

    cleaned_complaints: List[Tuple[Any, ...]] = []
    seen_complaint_ids = set()
    for row in cc_rows:
        complaint_id = _clean_str(_cell(row, cc_idx, "complaint_id"))
        if not complaint_id or complaint_id in seen_complaint_ids:
            continue
        seen_complaint_ids.add(complaint_id)
        cleaned_complaints.append((
            complaint_id,
            _parse_complaint_date(_cell(row, cc_idx, "date")),
            _clean_str(_cell(row, cc_idx, "channel")),
            _clean_str(_cell(row, cc_idx, "text")),
            None,
            None,
            None,
            None,
            None,
        ))

    with get_connection() as conn:
        if replace:
            conn.execute("DELETE FROM gate_transactions;")
            conn.execute("DELETE FROM complaints;")

        insert_verb = "INSERT OR REPLACE" if replace else "INSERT OR IGNORE"
        conn.executemany(
            f"""
            {insert_verb} INTO gate_transactions (
                txn_id, ts, day_of_week, hour, station, gate_id,
                gate_vendor, gate_firmware, media_type, issuer_bank, card_ref,
                first_transit_tap, offline_balance_inr, fare_inr,
                online_topup_pending, tap_duration_ms, result, decline_code
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            cleaned_gate_rows,
        )
        conn.executemany(
            f"""
            {insert_verb} INTO complaints (
                complaint_id, date, channel, text,
                theme, owner, station, issuer_bank, routed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            cleaned_complaints,
        )
        stats["decline_codes_seeded"] = seed_decline_codes(conn)
        stats["gate_rows_loaded"] = len(cleaned_gate_rows)
        stats["complaints_loaded"] = len(cleaned_complaints)

        now_iso = datetime.now(timezone.utc).isoformat()
        meta_payload = {
            "filename": display_filename or workbook_path.name,
            "loaded_at": now_iso,
            **stats,
        }
        conn.execute(
            """
            INSERT INTO dataset_metadata (key, value, updated_at)
            VALUES ('transit_cleaning_stats', ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at;
            """,
            (json.dumps(meta_payload), now_iso),
        )

    logger.info(
        "SMRC workbook ingest complete (%s): rows_read=%d, duplicates_dropped=%d, "
        "slash_dates_parsed=%d, media_type_normalized=%d, vendor_backfilled=%d, "
        "yn_converted=%d, card_ref_preserved=%d, gate_rows_loaded=%d, "
        "complaints_loaded=%d, decline_codes_seeded=%d",
        workbook_path.name,
        stats["rows_read"],
        stats["duplicates_dropped"],
        stats["slash_dates_parsed"],
        stats["media_type_normalized"],
        stats["vendor_backfilled"],
        stats["yn_converted"],
        stats["card_ref_preserved"],
        stats["gate_rows_loaded"],
        stats["complaints_loaded"],
        stats["decline_codes_seeded"],
    )
    return stats
