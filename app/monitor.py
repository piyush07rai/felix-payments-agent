"""Pure-SQL / Python operational monitoring and anomaly detection for Felix Transit.

All metrics, quantiles, rates, and anomaly flags are computed deterministically over SQLite.
No LLM is invoked in this module.
"""

import re
import statistics
from typing import Any, Dict, List, Optional, Tuple

from app.database import get_connection, get_db_path, get_gate_transaction_count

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


def gate_health(media: str = "NCMC") -> Dict[str, Any]:
    """Return per-gate health metrics (taps, declines, decline_rate, per-decline_code rates)."""
    db_path = get_db_path()
    if not db_path.exists() or get_gate_transaction_count() == 0:
        return {"ready": False, "media": media, "summary": {}, "gates": []}

    with get_connection(read_only=True) as conn:
        summary = _compute_fleet_summary(conn, media=media)
        fleet_threshold_2x = round(summary["overall_fleet_decline_rate"] * 2.0, 2)

        gate_rows = conn.execute(
            """
            SELECT
                gate_id,
                station,
                gate_vendor,
                gate_firmware,
                COUNT(*) AS taps,
                SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) AS declines
            FROM gate_transactions
            WHERE media_type = ?
            GROUP BY gate_id, station, gate_vendor, gate_firmware
            ORDER BY (1.0 * SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) / COUNT(*)) DESC, taps DESC;
            """,
            (media,),
        ).fetchall()

        code_rows = conn.execute(
            """
            SELECT gate_id, decline_code, COUNT(*) AS cnt
            FROM gate_transactions
            WHERE media_type = ? AND decline_code IS NOT NULL AND TRIM(decline_code) != ''
            GROUP BY gate_id, decline_code;
            """,
            (media,),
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
        "fleet_threshold_2x": fleet_threshold_2x,
        "summary": summary,
        "gates": gates,
    }


def firmware_health(media: str = "NCMC") -> Dict[str, Any]:
    """Return per-firmware health metrics plus median and p10 tap_duration_ms for SUCCESS and READ_TIMEOUT."""
    db_path = get_db_path()
    if not db_path.exists() or get_gate_transaction_count() == 0:
        return {"ready": False, "media": media, "firmware": []}

    with get_connection(read_only=True) as conn:
        fw_rows = conn.execute(
            """
            SELECT
                gate_firmware,
                gate_vendor,
                COUNT(*) AS taps,
                SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) AS declines
            FROM gate_transactions
            WHERE media_type = ?
            GROUP BY gate_firmware, gate_vendor
            ORDER BY (1.0 * SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) / COUNT(*)) DESC;
            """,
            (media,),
        ).fetchall()

        code_rows = conn.execute(
            """
            SELECT gate_firmware, decline_code, COUNT(*) AS cnt
            FROM gate_transactions
            WHERE media_type = ? AND decline_code IS NOT NULL AND TRIM(decline_code) != ''
            GROUP BY gate_firmware, decline_code;
            """,
            (media,),
        ).fetchall()

        dur_rows = conn.execute(
            """
            SELECT gate_firmware, result, decline_code, tap_duration_ms
            FROM gate_transactions
            WHERE media_type = ? AND tap_duration_ms IS NOT NULL
              AND (result = 'SUCCESS' OR decline_code = 'READ_TIMEOUT');
            """,
            (media,),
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


def hourly_trend(media: str = "NCMC") -> Dict[str, Any]:
    """Return decline rate by hour of day split into peak (07-10, 17-20) vs off-peak."""
    db_path = get_db_path()
    if not db_path.exists() or get_gate_transaction_count() == 0:
        return {"ready": False, "media": media, "hourly": [], "peak": {}, "off_peak": {}}

    with get_connection(read_only=True) as conn:
        rows = conn.execute(
            """
            SELECT
                hour,
                COUNT(*) AS taps,
                SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) AS declines
            FROM gate_transactions
            WHERE media_type = ? AND hour IS NOT NULL
            GROUP BY hour
            ORDER BY hour ASC;
            """,
            (media,),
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
