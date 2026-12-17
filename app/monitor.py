"""Pure-SQL / Python operational monitoring and anomaly detection for Felix Transit.

All metrics, quantiles, rates, and anomaly flags are computed deterministically over SQLite.
No LLM is invoked in this module.
"""

from collections import Counter
import json
import re
import statistics
from typing import Any, Dict, List, Optional, Tuple

from app.database import get_connection, get_db_path, get_gate_transaction_count, get_metadata
from app.complaint_keywords import THEME_LABELS, THEME_OWNER_MAP, match_complaint_keywords

ANOMALY_COHORT_DIMENSIONS: Tuple[str, ...] = (
    "gate_id",
    "gate_firmware",
    "issuer_bank",
    "first_transit_tap",
    "online_topup_pending",
)

PEAK_HOURS = {7, 8, 9, 10, 17, 18, 19, 20}
MIN_ANOMALY_TAPS = 30
MIN_ANOMALY_DECLINES = 5
MIN_RATIO_MEDIUM = 3.0
MIN_RATIO_HIGH = 5.0


def _percentile(sorted_values: List[float], q: float) -> Optional[float]:
    """Compute linear-interpolated quantile (0.0 <= q <= 1.0) on a pre-sorted list."""
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return round(float(sorted_values[0]), 2)
    pos = (len(sorted_values) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = pos - lo
    val = sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * frac
    return round(float(val), 2)


def _duration_stats(values: List[float]) -> Dict[str, Any]:
    """Return count, median, and p10 for tap_duration_ms samples."""
    if not values:
        return {"count": 0, "median": None, "p10": None}
    ordered = sorted(float(v) for v in values)
    return {
        "count": len(ordered),
        "median": round(float(statistics.median(ordered)), 2),
        "p10": _percentile(ordered, 0.10),
    }


def _slugify_id(dimension: str, cohort_value: Any, decline_code: str) -> str:
    """Create a deterministic URL-safe anomaly ID."""
    raw = f"{dimension}__{cohort_value}__{decline_code}".lower()
    return re.sub(r"[^a-z0-9_.-]+", "_", raw).strip("_")


def _compute_fleet_summary(conn: Any, media: str = "NCMC") -> Dict[str, Any]:
    """Compute headline NCMC vs other-media vs overall fleet rates."""
    overall = conn.execute(
        """
        SELECT
            COUNT(*) AS total_taps,
            SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) AS declined_taps
        FROM gate_transactions;
        """
    ).fetchone()
    total_all = int(overall["total_taps"] or 0)
    decl_all = int(overall["declined_taps"] or 0)

    media_row = conn.execute(
        """
        SELECT
            COUNT(*) AS taps,
            SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) AS declines
        FROM gate_transactions
        WHERE media_type = ?;
        """,
        (media,),
    ).fetchone()
    media_taps = int(media_row["taps"] or 0)
    media_decl = int(media_row["declines"] or 0)

    other_row = conn.execute(
        """
        SELECT
            COUNT(*) AS taps,
            SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) AS declines
        FROM gate_transactions
        WHERE media_type != ?;
        """,
        (media,),
    ).fetchone()
    other_taps = int(other_row["taps"] or 0)
    other_decl = int(other_row["declines"] or 0)

    media_decline_rate = round(100.0 * media_decl / media_taps, 2) if media_taps else 0.0
    media_success_rate = round(100.0 - media_decline_rate, 2) if media_taps else 0.0
    other_decline_rate = round(100.0 * other_decl / other_taps, 2) if other_taps else 0.0
    overall_decline_rate = round(100.0 * decl_all / total_all, 2) if total_all else 0.0

    return {
        "media": media,
        "media_taps": media_taps,
        "media_declines": media_decl,
        "media_success_rate": media_success_rate,
        "media_decline_rate": media_decline_rate,
        "other_media_taps": other_taps,
        "other_media_declines": other_decl,
        "other_media_decline_rate": other_decline_rate,
        "overall_fleet_taps": total_all,
        "overall_fleet_decline_rate": overall_decline_rate,
    }


def _build_media_station_where(media: str = "NCMC", station: Optional[str] = None) -> Tuple[str, List[Any]]:
    """Build SQL WHERE clause and bound params for optional media and station filters."""
    clauses: List[str] = []
    params: List[Any] = []
    clean_media = (media or "NCMC").strip()
    if clean_media.upper() != "ALL":
        clauses.append("media_type = ?")
        params.append(clean_media)
    if station and station.strip().upper() != "ALL":
        clauses.append("station = ?")
        params.append(station.strip())
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return where_sql, params


def gate_health(media: str = "NCMC", station: Optional[str] = None) -> Dict[str, Any]:
    """Return per-gate health metrics (taps, declines, decline_rate, per-decline_code rates)."""
    db_path = get_db_path()
    if not db_path.exists() or get_gate_transaction_count() == 0:
        return {"ready": False, "media": media, "station": station, "summary": {}, "gates": []}

    where_sql, params = _build_media_station_where(media=media, station=station)
    code_where = f"{where_sql} AND decline_code IS NOT NULL AND TRIM(decline_code) != ''" if where_sql else "WHERE decline_code IS NOT NULL AND TRIM(decline_code) != ''"
    summary_media = "NCMC" if (media or "NCMC").strip().upper() == "ALL" else media

    with get_connection(read_only=True) as conn:
        summary = _compute_fleet_summary(conn, media=summary_media)
        fleet_threshold_2x = round(summary["overall_fleet_decline_rate"] * 2.0, 2)

        gate_rows = conn.execute(
            f"""
            SELECT
                gate_id,
                station,
                gate_vendor,
                gate_firmware,
                COUNT(*) AS taps,
                SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) AS declines
            FROM gate_transactions
            {where_sql}
            GROUP BY gate_id, station, gate_vendor, gate_firmware
            ORDER BY (1.0 * SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) / COUNT(*)) DESC, taps DESC;
            """,
            params,
        ).fetchall()

        code_rows = conn.execute(
            f"""
            SELECT gate_id, decline_code, COUNT(*) AS cnt
            FROM gate_transactions
            {code_where}
            GROUP BY gate_id, decline_code;
            """,
            params,
        ).fetchall()

    codes_by_gate: Dict[str, Dict[str, int]] = {}
    for cr in code_rows:
        codes_by_gate.setdefault(str(cr["gate_id"]), {})[str(cr["decline_code"])] = int(cr["cnt"])

    gates: List[Dict[str, Any]] = []
    for gr in gate_rows:
        gid = str(gr["gate_id"])
        taps = int(gr["taps"] or 0)
        declines = int(gr["declines"] or 0)
        decline_rate = round(100.0 * declines / taps, 2) if taps else 0.0
        counts = codes_by_gate.get(gid, {})
        code_rates = {
            code: round(100.0 * cnt / taps, 2) if taps else 0.0
            for code, cnt in sorted(counts.items())
        }
        gates.append({
            "gate_id": gid,
            "station": gr["station"],
            "gate_vendor": gr["gate_vendor"],
            "gate_firmware": gr["gate_firmware"],
            "taps": taps,
            "declines": declines,
            "decline_rate": decline_rate,
            "success_rate": round(100.0 - decline_rate, 2) if taps else 0.0,
            "decline_code_rates": code_rates,
            "decline_code_counts": counts,
            "above_2x_fleet": decline_rate > fleet_threshold_2x,
        })

    return {
        "ready": True,
        "media": media,
        "station": station,
        "fleet_threshold_2x": fleet_threshold_2x,
        "summary": summary,
        "gates": gates,
    }


def firmware_health(media: str = "NCMC", station: Optional[str] = None) -> Dict[str, Any]:
    """Return per-firmware health metrics plus median and p10 tap_duration_ms for SUCCESS and READ_TIMEOUT."""
    db_path = get_db_path()
    if not db_path.exists() or get_gate_transaction_count() == 0:
        return {"ready": False, "media": media, "station": station, "firmware": []}

    where_sql, params = _build_media_station_where(media=media, station=station)
    code_where = f"{where_sql} AND decline_code IS NOT NULL AND TRIM(decline_code) != ''" if where_sql else "WHERE decline_code IS NOT NULL AND TRIM(decline_code) != ''"
    dur_where = (
        f"{where_sql} AND tap_duration_ms IS NOT NULL AND (result = 'SUCCESS' OR decline_code = 'READ_TIMEOUT')"
        if where_sql
        else "WHERE tap_duration_ms IS NOT NULL AND (result = 'SUCCESS' OR decline_code = 'READ_TIMEOUT')"
    )

    with get_connection(read_only=True) as conn:
        fw_rows = conn.execute(
            f"""
            SELECT
                gate_firmware,
                gate_vendor,
                COUNT(*) AS taps,
                SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) AS declines
            FROM gate_transactions
            {where_sql}
            GROUP BY gate_firmware, gate_vendor
            ORDER BY (1.0 * SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) / COUNT(*)) DESC;
            """,
            params,
        ).fetchall()

        code_rows = conn.execute(
            f"""
            SELECT gate_firmware, decline_code, COUNT(*) AS cnt
            FROM gate_transactions
            {code_where}
            GROUP BY gate_firmware, decline_code;
            """,
            params,
        ).fetchall()

        dur_rows = conn.execute(
            f"""
            SELECT gate_firmware, result, decline_code, tap_duration_ms
            FROM gate_transactions
            {dur_where};
            """,
            params,
        ).fetchall()

    codes_by_fw: Dict[str, Dict[str, int]] = {}
    for cr in code_rows:
        codes_by_fw.setdefault(str(cr["gate_firmware"]), {})[str(cr["decline_code"])] = int(cr["cnt"])

    success_durs: Dict[str, List[float]] = {}
    timeout_durs: Dict[str, List[float]] = {}
    for dr in dur_rows:
        fw = str(dr["gate_firmware"])
        dur = float(dr["tap_duration_ms"])
        if dr["result"] == "SUCCESS":
            success_durs.setdefault(fw, []).append(dur)
        if dr["decline_code"] == "READ_TIMEOUT":
            timeout_durs.setdefault(fw, []).append(dur)

    firmware_list: List[Dict[str, Any]] = []
    for fr in fw_rows:
        fw = str(fr["gate_firmware"])
        taps = int(fr["taps"] or 0)
        declines = int(fr["declines"] or 0)
        decline_rate = round(100.0 * declines / taps, 2) if taps else 0.0
        counts = codes_by_fw.get(fw, {})
        code_rates = {
            code: round(100.0 * cnt / taps, 2) if taps else 0.0
            for code, cnt in sorted(counts.items())
        }
        firmware_list.append({
            "gate_firmware": fw,
            "gate_vendor": fr["gate_vendor"],
            "taps": taps,
            "declines": declines,
            "decline_rate": decline_rate,
            "decline_code_rates": code_rates,
            "decline_code_counts": counts,
            "success_tap_duration_ms": _duration_stats(success_durs.get(fw, [])),
            "read_timeout_tap_duration_ms": _duration_stats(timeout_durs.get(fw, [])),
        })

    return {
        "ready": True,
        "media": media,
        "firmware": firmware_list,
    }


def hourly_trend(media: str = "NCMC", station: Optional[str] = None) -> Dict[str, Any]:
    """Return decline rate by hour of day split into peak (07-10, 17-20) vs off-peak."""
    db_path = get_db_path()
    if not db_path.exists() or get_gate_transaction_count() == 0:
        return {"ready": False, "media": media, "station": station, "hourly": [], "peak": {}, "off_peak": {}}

    where_sql, params = _build_media_station_where(media=media, station=station)
    hour_where = f"{where_sql} AND hour IS NOT NULL" if where_sql else "WHERE hour IS NOT NULL"

    with get_connection(read_only=True) as conn:
        rows = conn.execute(
            f"""
            SELECT
                hour,
                COUNT(*) AS taps,
                SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) AS declines
            FROM gate_transactions
            {hour_where}
            GROUP BY hour
            ORDER BY hour ASC;
            """,
            params,
        ).fetchall()

    hourly: List[Dict[str, Any]] = []
    peak_taps = peak_decl = 0
    off_taps = off_decl = 0

    for r in rows:
        hr = int(r["hour"])
        taps = int(r["taps"] or 0)
        declines = int(r["declines"] or 0)
        rate = round(100.0 * declines / taps, 2) if taps else 0.0
        is_peak = hr in PEAK_HOURS
        if is_peak:
            peak_taps += taps
            peak_decl += declines
        else:
            off_taps += taps
            off_decl += declines

        hourly.append({
            "hour": hr,
            "label": f"{hr:02d}:00",
            "period": "peak" if is_peak else "off_peak",
            "taps": taps,
            "declines": declines,
            "decline_rate": rate,
        })

    return {
        "ready": True,
        "media": media,
        "peak_hours": sorted(PEAK_HOURS),
        "hourly": hourly,
        "peak": {
            "taps": peak_taps,
            "declines": peak_decl,
            "decline_rate": round(100.0 * peak_decl / peak_taps, 2) if peak_taps else 0.0,
        },
        "off_peak": {
            "taps": off_taps,
            "declines": off_decl,
            "decline_rate": round(100.0 * off_decl / off_taps, 2) if off_taps else 0.0,
        },
    }


def detect_anomalies() -> List[Dict[str, Any]]:
    """Detect high/medium NCMC decline-code anomalies across configured cohort dimensions.

    Flags cohorts in (gate_id, gate_firmware, issuer_bank, first_transit_tap, online_topup_pending)
    where cohort_rate >= 3x rest-of-NCMC-fleet rate for that code, taps >= 30, and declines >= 5.
    Severity is 'high' when ratio >= 5x (or baseline rest-of-fleet rate is 0), else 'medium'.
    """
    db_path = get_db_path()
    if not db_path.exists() or get_gate_transaction_count() == 0:
        return []

    anomalies: List[Dict[str, Any]] = []

    with get_connection(read_only=True) as conn:
        total_ncmc = int(
            conn.execute("SELECT COUNT(*) FROM gate_transactions WHERE media_type = 'NCMC';").fetchone()[0] or 0
        )
        if total_ncmc == 0:
            return []

        owners_map = {
            str(r["code"]): str(r["owner"])
            for r in conn.execute("SELECT code, owner FROM decline_codes;").fetchall()
        }

        code_totals = {
            str(r["decline_code"]): int(r["cnt"])
            for r in conn.execute(
                """
                SELECT decline_code, COUNT(*) AS cnt
                FROM gate_transactions
                WHERE media_type = 'NCMC' AND decline_code IS NOT NULL AND TRIM(decline_code) != ''
                GROUP BY decline_code;
                """
            ).fetchall()
        }

        for code, code_total_ncmc in sorted(code_totals.items()):
            owner = owners_map.get(code, "Unknown")
            for dim in ANOMALY_COHORT_DIMENSIONS:
                rows = conn.execute(
                    f"""
                    SELECT
                        CAST({dim} AS TEXT) AS cohort_val,
                        COUNT(*) AS taps,
                        SUM(CASE WHEN decline_code = ? THEN 1 ELSE 0 END) AS code_declines
                    FROM gate_transactions
                    WHERE media_type = 'NCMC' AND {dim} IS NOT NULL
                    GROUP BY {dim}
                    HAVING COUNT(*) >= ?
                       AND SUM(CASE WHEN decline_code = ? THEN 1 ELSE 0 END) >= ?;
                    """,
                    (code, MIN_ANOMALY_TAPS, code, MIN_ANOMALY_DECLINES),
                ).fetchall()

                for r in rows:
                    cohort_val = str(r["cohort_val"])
                    taps = int(r["taps"])
                    declines = int(r["code_declines"])
                    cohort_rate = declines / taps

                    rest_taps = total_ncmc - taps
                    rest_declines = code_total_ncmc - declines
                    if rest_taps <= 0:
                        continue
                    fleet_rate = rest_declines / rest_taps

                    if fleet_rate == 0.0:
                        ratio = float("inf")
                    else:
                        ratio = cohort_rate / fleet_rate

                    if ratio < MIN_RATIO_MEDIUM:
                        continue

                    severity = "high" if ratio >= MIN_RATIO_HIGH else "medium"
                    anomalies.append({
                        "id": _slugify_id(dim, cohort_val, code),
                        "severity": severity,
                        "dimension": dim,
                        "cohort": f"{dim}={cohort_val}",
                        "cohort_value": cohort_val,
                        "decline_code": code,
                        "cohort_rate": round(cohort_rate * 100.0, 2),
                        "fleet_rate": round(fleet_rate * 100.0, 2),
                        "ratio": round(ratio, 2) if ratio != float("inf") else 999.0,
                        "taps": taps,
                        "declines": declines,
                        "owner": owner,
                    })

    severity_rank = {"high": 0, "medium": 1}
    anomalies.sort(
        key=lambda a: (
            severity_rank.get(a["severity"], 2),
            -a["ratio"],
            -a["declines"],
        )
    )
    return anomalies


def build_anomaly_evidence_pack(anomaly: Dict[str, Any]) -> Dict[str, Any]:
    """Assemble a Zero-PII SQL evidence pack for an anomaly (for vendor defect ticket drafting)."""
    dim = anomaly["dimension"]
    val = anomaly["cohort_value"]
    code = anomaly["decline_code"]

    if dim not in ANOMALY_COHORT_DIMENSIONS:
        raise ValueError(f"Invalid anomaly dimension: {dim}")

    with get_connection(read_only=True) as conn:
        range_row = conn.execute(
            f"""
            SELECT MIN(ts) AS min_ts, MAX(ts) AS max_ts
            FROM gate_transactions
            WHERE media_type = 'NCMC' AND CAST({dim} AS TEXT) = ?;
            """,
            (val,),
        ).fetchone()

        gate_rows = conn.execute(
            f"""
            SELECT
                gate_id,
                station,
                gate_vendor,
                gate_firmware,
                COUNT(*) AS taps,
                SUM(CASE WHEN decline_code = ? THEN 1 ELSE 0 END) AS code_declines,
                ROUND(100.0 * SUM(CASE WHEN decline_code = ? THEN 1 ELSE 0 END) / COUNT(*), 2) AS code_rate_pct
            FROM gate_transactions
            WHERE media_type = 'NCMC' AND CAST({dim} AS TEXT) = ?
            GROUP BY gate_id, station, gate_vendor, gate_firmware
            HAVING SUM(CASE WHEN decline_code = ? THEN 1 ELSE 0 END) > 0
            ORDER BY code_declines DESC, taps DESC
            LIMIT 10;
            """,
            (code, code, val, code),
        ).fetchall()

        fw_rows = conn.execute(
            f"""
            SELECT
                gate_firmware,
                gate_vendor,
                COUNT(*) AS taps,
                SUM(CASE WHEN decline_code = ? THEN 1 ELSE 0 END) AS code_declines,
                ROUND(100.0 * SUM(CASE WHEN decline_code = ? THEN 1 ELSE 0 END) / COUNT(*), 2) AS code_rate_pct
            FROM gate_transactions
            WHERE media_type = 'NCMC' AND CAST({dim} AS TEXT) = ?
            GROUP BY gate_firmware, gate_vendor
            ORDER BY code_declines DESC;
            """,
            (code, code, val),
        ).fetchall()

        dur_success = [
            float(r[0])
            for r in conn.execute(
                f"""
                SELECT tap_duration_ms
                FROM gate_transactions
                WHERE media_type = 'NCMC' AND CAST({dim} AS TEXT) = ?
                  AND result = 'SUCCESS' AND tap_duration_ms IS NOT NULL;
                """,
                (val,),
            ).fetchall()
        ]
        dur_code = [
            float(r[0])
            for r in conn.execute(
                f"""
                SELECT tap_duration_ms
                FROM gate_transactions
                WHERE media_type = 'NCMC' AND CAST({dim} AS TEXT) = ?
                  AND decline_code = ? AND tap_duration_ms IS NOT NULL;
                """,
                (val, code),
            ).fetchall()
        ]

    return {
        "anomaly_id": anomaly["id"],
        "severity": anomaly["severity"],
        "card_type": "NCMC",
        "cohort": anomaly["cohort"],
        "decline_code": code,
        "owner": anomaly["owner"],
        "counts": {
            "cohort_taps": anomaly["taps"],
            "cohort_code_declines": anomaly["declines"],
            "cohort_rate_pct": anomaly["cohort_rate"],
            "fleet_rate_pct": anomaly["fleet_rate"],
            "rate_ratio_x": anomaly["ratio"],
        },
        "date_range": {
            "start": range_row["min_ts"] if range_row else None,
            "end": range_row["max_ts"] if range_row else None,
        },
        "affected_firmware": [dict(r) for r in fw_rows],
        "affected_gates": [dict(r) for r in gate_rows],
        "tap_duration_distribution_ms": {
            "success": _duration_stats(dur_success),
            "cohort_decline": _duration_stats(dur_code),
        },
    }


_CLEAN_MEDIA_SQL = """
    CASE
        WHEN LOWER(TRIM(COALESCE(media_type, ''))) IN (
            'ncmc', 'ncmc card', 'rupay ncmc', 'rupay-ncmc',
            'rupay_ncmc', 'rupay ncmc card', 'ncmc (rupay)', 'mcmc'
        ) THEN 'NCMC'
        WHEN LOWER(TRIM(COALESCE(media_type, ''))) IN ('qr', 'qr app', 'qr (app)', 'qr code') THEN 'QR (App)'
        WHEN LOWER(TRIM(COALESCE(media_type, ''))) IN ('smrc', 'smrc card') THEN 'SMRC Card'
        WHEN LOWER(TRIM(COALESCE(media_type, ''))) = 'token' THEN 'Token'
        ELSE COALESCE(NULLIF(TRIM(media_type), ''), 'Unknown')
    END
"""


def overview_transit_analytics() -> Dict[str, Any]:
    """Compute Overview transit KPIs and the 6 diagnostic chart series from gate_transactions."""
    db_path = get_db_path()
    total_gate_taps = get_gate_transaction_count() if db_path.exists() else 0
    if total_gate_taps == 0:
        return {
            "dataset_loaded": False,
            "transaction_count": 0,
            "gate_transaction_count": 0,
            "message": "No transit gate dataset loaded. Upload an SMRC .xlsx workbook to begin.",
            "metrics": None,
            "charts": None,
        }

    with get_connection(read_only=True) as conn:
        # Check whether any uncleaned media_type strings exist directly in SQLite
        raw_media_rows = conn.execute(
            "SELECT media_type, COUNT(*) AS cnt FROM gate_transactions GROUP BY media_type;"
        ).fetchall()
        raw_variants = {str(r["media_type"]): int(r["cnt"]) for r in raw_media_rows if r["media_type"]}

        # 1. Decline rate by cleaned media type (NCMC, QR (App), SMRC Card, Token)
        media_rows = conn.execute(
            f"""
            SELECT
                {_CLEAN_MEDIA_SQL} AS clean_media,
                COUNT(*) AS taps,
                SUM(CASE WHEN UPPER(TRIM(COALESCE(result, ''))) = 'DECLINED' THEN 1 ELSE 0 END) AS declines,
                SUM(CASE WHEN UPPER(TRIM(COALESCE(result, ''))) = 'SUCCESS' THEN 1 ELSE 0 END) AS successes
            FROM gate_transactions
            GROUP BY clean_media
            ORDER BY (1.0 * SUM(CASE WHEN UPPER(TRIM(COALESCE(result, ''))) = 'DECLINED' THEN 1 ELSE 0 END) / COUNT(*)) DESC, taps DESC;
            """
        ).fetchall()

        decline_by_media: List[Dict[str, Any]] = []
        tot_taps = 0
        tot_decl = 0
        tot_succ = 0
        ncmc_taps = ncmc_decl = ncmc_succ = 0
        other_taps = other_decl = 0

        for r in media_rows:
            mt = str(r["clean_media"])
            taps = int(r["taps"] or 0)
            decl = int(r["declines"] or 0)
            succ = int(r["successes"] or 0)
            d_rate = round(100.0 * decl / taps, 2) if taps else 0.0
            s_rate = round(100.0 * succ / taps, 2) if taps else 0.0
            decline_by_media.append({
                "media_type": mt,
                "taps": taps,
                "declines": decl,
                "successes": succ,
                "decline_rate": d_rate,
                "success_rate": s_rate,
            })
            tot_taps += taps
            tot_decl += decl
            tot_succ += succ
            if mt == "NCMC":
                ncmc_taps += taps
                ncmc_decl += decl
                ncmc_succ += succ
            else:
                other_taps += taps
                other_decl += decl

        # 2. Declines by code (count)
        code_meta = {
            str(r["code"]).upper(): {"owner": r["owner"], "media": r["media"]}
            for r in conn.execute("SELECT code, owner, media FROM decline_codes;").fetchall()
        }
        code_rows = conn.execute(
            """
            SELECT
                UPPER(TRIM(decline_code)) AS decline_code,
                COUNT(*) AS cnt
            FROM gate_transactions
            WHERE UPPER(TRIM(COALESCE(result, ''))) = 'DECLINED'
              AND decline_code IS NOT NULL
              AND TRIM(decline_code) != ''
            GROUP BY UPPER(TRIM(decline_code))
            ORDER BY cnt DESC, decline_code ASC;
            """
        ).fetchall()
        declines_by_code = [
            {
                "decline_code": str(r["decline_code"]),
                "count": int(r["cnt"] or 0),
                "share_of_declines_pct": round(100.0 * int(r["cnt"] or 0) / tot_decl, 2) if tot_decl else 0.0,
                "owner": (code_meta.get(str(r["decline_code"])) or {}).get("owner", "Unknown"),
                "media": (code_meta.get(str(r["decline_code"])) or {}).get("media", ""),
            }
            for r in code_rows
        ]

        # 3. First-tap SVC_NOT_CREATED rate by issuer bank
        bank_rows = conn.execute(
            f"""
            SELECT
                COALESCE(NULLIF(TRIM(issuer_bank), ''), 'Unknown') AS issuer_bank,
                COUNT(*) AS taps,
                SUM(CASE WHEN UPPER(TRIM(COALESCE(result, ''))) = 'DECLINED' THEN 1 ELSE 0 END) AS declines,
                SUM(CASE WHEN UPPER(TRIM(COALESCE(decline_code, ''))) = 'SVC_NOT_CREATED' THEN 1 ELSE 0 END) AS svc_not_created
            FROM gate_transactions
            WHERE ({_CLEAN_MEDIA_SQL}) = 'NCMC'
              AND first_transit_tap = 1
            GROUP BY COALESCE(NULLIF(TRIM(issuer_bank), ''), 'Unknown')
            ORDER BY (1.0 * SUM(CASE WHEN UPPER(TRIM(COALESCE(decline_code, ''))) = 'SVC_NOT_CREATED' THEN 1 ELSE 0 END) / COUNT(*)) DESC, taps DESC;
            """
        ).fetchall()
        first_tap_svc_by_bank = []
        for r in bank_rows:
            taps = int(r["taps"] or 0)
            svc = int(r["svc_not_created"] or 0)
            decl = int(r["declines"] or 0)
            first_tap_svc_by_bank.append({
                "issuer_bank": str(r["issuer_bank"]),
                "taps": taps,
                "declines": decl,
                "svc_not_created": svc,
                "rate": round(100.0 * svc / taps, 2) if taps else 0.0,
            })

        # 4. NCMC READ_TIMEOUT rate by gate firmware
        fw_rows = conn.execute(
            f"""
            SELECT
                COALESCE(NULLIF(TRIM(gate_firmware), ''), 'Unknown') AS gate_firmware,
                COALESCE(NULLIF(TRIM(gate_vendor), ''), 'Unknown') AS gate_vendor,
                COUNT(*) AS taps,
                SUM(CASE WHEN UPPER(TRIM(COALESCE(decline_code, ''))) = 'READ_TIMEOUT' THEN 1 ELSE 0 END) AS read_timeouts
            FROM gate_transactions
            WHERE ({_CLEAN_MEDIA_SQL}) = 'NCMC'
            GROUP BY COALESCE(NULLIF(TRIM(gate_firmware), ''), 'Unknown'),
                     COALESCE(NULLIF(TRIM(gate_vendor), ''), 'Unknown')
            ORDER BY (1.0 * SUM(CASE WHEN UPPER(TRIM(COALESCE(decline_code, ''))) = 'READ_TIMEOUT' THEN 1 ELSE 0 END) / COUNT(*)) DESC, taps DESC;
            """
        ).fetchall()
        ncmc_read_timeout_by_firmware = []
        for r in fw_rows:
            taps = int(r["taps"] or 0)
            rt = int(r["read_timeouts"] or 0)
            ncmc_read_timeout_by_firmware.append({
                "gate_firmware": str(r["gate_firmware"]),
                "gate_vendor": str(r["gate_vendor"]),
                "taps": taps,
                "read_timeouts": rt,
                "rate": round(100.0 * rt / taps, 2) if taps else 0.0,
            })

        # 5. INSUFF_OFFLINE_BAL rate: top-up pending x balance (Below Fare vs At/Above Fare)
        tb_rows = conn.execute(
            f"""
            SELECT
                online_topup_pending AS topup_pending,
                CASE
                    WHEN offline_balance_inr < COALESCE(fare_inr, 50.0) THEN 'Balance < Fare'
                    ELSE 'Balance >= Fare'
                END AS balance_bucket,
                COUNT(*) AS taps,
                SUM(CASE WHEN UPPER(TRIM(COALESCE(decline_code, ''))) = 'INSUFF_OFFLINE_BAL' THEN 1 ELSE 0 END) AS insuff_declines
            FROM gate_transactions
            WHERE ({_CLEAN_MEDIA_SQL}) = 'NCMC'
              AND offline_balance_inr IS NOT NULL
              AND online_topup_pending IN (0, 1)
            GROUP BY online_topup_pending, balance_bucket;
            """
        ).fetchall()
        tb_map: Dict[Tuple[int, str], Tuple[int, int]] = {
            (int(r["topup_pending"]), str(r["balance_bucket"])): (
                int(r["taps"] or 0),
                int(r["insuff_declines"] or 0),
            )
            for r in tb_rows
        }
        balance_buckets = ["Balance < Fare", "Balance >= Fare"]
        topup_levels = [
            (1, "Top-Up Pending (Yes)"),
            (0, "No Top-Up Pending (No)"),
        ]
        cells: List[Dict[str, Any]] = []
        series: List[Dict[str, Any]] = []
        for tp_val, tp_label in topup_levels:
            series_points: List[Dict[str, Any]] = []
            for bb in balance_buckets:
                taps, insuff = tb_map.get((tp_val, bb), (0, 0))
                rate = round(100.0 * insuff / taps, 2) if taps else 0.0
                cell = {
                    "topup_pending": tp_val,
                    "topup_label": tp_label,
                    "balance_bucket": bb,
                    "taps": taps,
                    "insuff_declines": insuff,
                    "rate": rate,
                }
                cells.append(cell)
                series_points.append(cell)
            series.append({
                "label": tp_label,
                "topup_pending": tp_val,
                "points": series_points,
            })

        # 6. Decline rate by hour (all media vs NCMC)
        hr_rows = conn.execute(
            f"""
            SELECT
                COALESCE(hour, CAST(SUBSTR(ts, 12, 2) AS INTEGER)) AS hr,
                COUNT(*) AS all_taps,
                SUM(CASE WHEN UPPER(TRIM(COALESCE(result, ''))) = 'DECLINED' THEN 1 ELSE 0 END) AS all_declines,
                SUM(CASE WHEN ({_CLEAN_MEDIA_SQL}) = 'NCMC' THEN 1 ELSE 0 END) AS ncmc_taps,
                SUM(CASE WHEN ({_CLEAN_MEDIA_SQL}) = 'NCMC' AND UPPER(TRIM(COALESCE(result, ''))) = 'DECLINED' THEN 1 ELSE 0 END) AS ncmc_declines
            FROM gate_transactions
            WHERE COALESCE(hour, CAST(SUBSTR(ts, 12, 2) AS INTEGER)) IS NOT NULL
            GROUP BY hr
            ORDER BY hr ASC;
            """
        ).fetchall()
        hourly_decline_all_vs_ncmc = []
        for r in hr_rows:
            hr = int(r["hr"])
            a_taps = int(r["all_taps"] or 0)
            a_decl = int(r["all_declines"] or 0)
            n_taps = int(r["ncmc_taps"] or 0)
            n_decl = int(r["ncmc_declines"] or 0)
            hourly_decline_all_vs_ncmc.append({
                "hour": hr,
                "label": f"{hr:02d}:00",
                "period": "peak" if hr in PEAK_HOURS else "off_peak",
                "all_taps": a_taps,
                "all_declines": a_decl,
                "all_decline_rate": round(100.0 * a_decl / a_taps, 2) if a_taps else 0.0,
                "ncmc_taps": n_taps,
                "ncmc_declines": n_decl,
                "ncmc_decline_rate": round(100.0 * n_decl / n_taps, 2) if n_taps else 0.0,
            })

        # Date range & dataset scope metadata
        meta_row = conn.execute(
            """
            SELECT
                MIN(ts) AS min_ts,
                MAX(ts) AS max_ts,
                COUNT(DISTINCT station) AS stations_count,
                COUNT(DISTINCT gate_id) AS gates_count
            FROM gate_transactions;
            """
        ).fetchone()
        complaints_rows = conn.execute("SELECT text FROM complaints;").fetchall()
        complaints_count = len(complaints_rows)

        theme_counts: Counter = Counter()
        kw_hits_by_theme: Dict[str, Counter] = {}
        for cr in complaints_rows:
            matched_theme, matched_kws = match_complaint_keywords(str(cr["text"] or ""))
            theme_counts[matched_theme] += 1
            bucket = kw_hits_by_theme.setdefault(matched_theme, Counter())
            for kw in matched_kws:
                bucket[kw] += 1

        complaints_by_keyword: List[Dict[str, Any]] = []
        for theme, cnt in sorted(theme_counts.items(), key=lambda x: (-x[1], x[0])):
            kw_counter = kw_hits_by_theme.get(theme, Counter())
            top_kws = [
                {"keyword": kw, "count": k_cnt}
                for kw, k_cnt in kw_counter.most_common(5)
            ]
            complaints_by_keyword.append({
                "theme": theme,
                "label": THEME_LABELS.get(theme, theme),
                "owner": THEME_OWNER_MAP.get(theme, "SMRC customer care"),
                "count": int(cnt),
                "share_pct": round(100.0 * int(cnt) / complaints_count, 2) if complaints_count else 0.0,
                "total_keyword_hits": int(sum(kw_counter.values())),
                "top_keywords": top_kws,
            })

        top_complaint_keywords_raw: List[Dict[str, Any]] = []
        for theme, kw_counter in kw_hits_by_theme.items():
            for kw, k_cnt in kw_counter.items():
                top_complaint_keywords_raw.append({
                    "keyword": kw,
                    "count": int(k_cnt),
                    "theme": theme,
                    "label": THEME_LABELS.get(theme, theme),
                    "owner": THEME_OWNER_MAP.get(theme, "SMRC customer care"),
                })
        top_complaint_keywords = sorted(
            top_complaint_keywords_raw,
            key=lambda x: (-x["count"], x["keyword"]),
        )[:12]

    cleaning_stats = None
    raw_meta = get_metadata("transit_cleaning_stats")
    if raw_meta:
        try:
            cleaning_stats = json.loads(raw_meta)
        except Exception:
                top_complaint_keywords_raw: List[Dict[str, Any]] = []
        for theme, kw_counter in kw_hits_by_theme.items():
            for kw, k_cnt in kw_counter.items():
                top_complaint_keywords_raw.append({
                    "keyword": kw,
                    "count": int(k_cnt),
                    "theme": theme,
                    "label": THEME_LABELS.get(theme, theme),
                    "owner": THEME_OWNER_MAP.get(theme, "SMRC customer care"),
                })
        top_complaint_keywords = sorted(
            top_complaint_keywords_raw,
            key=lambda x: (-x["count"], x["keyword"]),
        )[:12]

    cleaning_stats = None

    return {
        "dataset_loaded": True,
        "transaction_count": tot_taps,
        "gate_transaction_count": tot_taps,
        "metrics": {
            "total_taps": tot_taps,
            "overall_success_count": tot_succ,
            "overall_success_rate": round(100.0 * tot_succ / tot_taps, 2) if tot_taps else 0.0,
            "overall_decline_count": tot_decl,
            "overall_decline_rate": round(100.0 * tot_decl / tot_taps, 2) if tot_taps else 0.0,
            "ncmc_taps": ncmc_taps,
            "ncmc_declines": ncmc_decl,
            "ncmc_decline_rate": round(100.0 * ncmc_decl / ncmc_taps, 2) if ncmc_taps else 0.0,
            "ncmc_success_rate": round(100.0 * ncmc_succ / ncmc_taps, 2) if ncmc_taps else 0.0,
            "ncmc_success_share": round(100.0 * ncmc_succ / tot_succ, 2) if tot_succ else 0.0,
            "other_media_taps": other_taps,
            "other_media_declines": other_decl,
            "other_media_decline_rate": round(100.0 * other_decl / other_taps, 2) if other_taps else 0.0,
            "stations_count": int(meta_row["stations_count"] or 0) if meta_row else 0,
            "gates_count": int(meta_row["gates_count"] or 0) if meta_row else 0,
            "complaints_count": complaints_count,
            "date_range": {
                "start": meta_row["min_ts"] if meta_row else None,
                "end": meta_row["max_ts"] if meta_row else None,
            },
            "raw_media_variants_detected": raw_variants,
            "cleaning_summary": cleaning_stats,
        },
        "charts": {
            "decline_by_media": decline_by_media,
            "declines_by_code": declines_by_code,
            "first_tap_svc_by_bank": first_tap_svc_by_bank,
            "ncmc_read_timeout_by_firmware": ncmc_read_timeout_by_firmware,
            "insuff_bal_topup_by_balance": {
                "balance_buckets": balance_buckets,
                "cells": cells,
                "series": series,
            },
            "hourly_decline_all_vs_ncmc": hourly_decline_all_vs_ncmc,
            "complaints_by_keyword": complaints_by_keyword,
            "top_complaint_keywords": top_complaint_keywords,
        },
    }
