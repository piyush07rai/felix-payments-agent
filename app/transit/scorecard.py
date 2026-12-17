"""Pure-SQL weekly MD scorecard builder and standalone A4-printable HTML renderer."""

import html
import json
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from app.database import get_connection, get_db_path, get_gate_transaction_count


def _format_week_label(min_ts: Optional[str], max_ts: Optional[str]) -> str:
    """Format an ISO timestamp range into a compact human range (e.g. '3-9 Aug 2026')."""
    if not min_ts or not max_ts:
        return "No transit data"
    try:
        d1 = datetime.fromisoformat(min_ts).date()
        d2 = datetime.fromisoformat(max_ts).date()
        if d1.year == d2.year and d1.month == d2.month:
            return f"{d1.day}-{d2.day} {d1.strftime('%b %Y')}"
        if d1.year == d2.year:
            return f"{d1.day} {d1.strftime('%b')} - {d2.day} {d2.strftime('%b %Y')}"
        return f"{d1.isoformat()} to {d2.isoformat()}"
    except Exception:
        return f"{min_ts[:10]} to {max_ts[:10]}"


def build_scorecard(week_start: Optional[str] = None) -> Dict[str, Any]:
    """Compute the weekly NCMC MD scorecard deterministically from SQLite (no LLM)."""
    db_path = get_db_path()
    if not db_path.exists() or get_gate_transaction_count() == 0:
        return {
            "ready": False,
            "week_covered": "No transit data",
            "caveat": "Synthetic sample data",
        }

    where_sql = ""
    params: List[Any] = []
    if week_start:
        start_d = datetime.strptime(week_start.strip()[:10], "%Y-%m-%d").date()
        end_d = start_d + timedelta(days=7)
        where_sql = "WHERE ts >= ? AND ts < ?"
        params = [start_d.isoformat(), end_d.isoformat()]

    def _and(clause: str) -> str:
        return f"{where_sql} AND {clause}" if where_sql else f"WHERE {clause}"

    with get_connection(read_only=True) as conn:
        dr = conn.execute(f"SELECT MIN(ts) AS min_ts, MAX(ts) AS max_ts FROM gate_transactions {where_sql};", params).fetchone()
        min_ts = dr["min_ts"] if dr else None
        max_ts = dr["max_ts"] if dr else None

        media_rows = conn.execute(
            f"""
            SELECT
                media_type,
                COUNT(*) AS taps,
                SUM(CASE WHEN result = 'SUCCESS' THEN 1 ELSE 0 END) AS successes,
                SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) AS declines
            FROM gate_transactions
            {where_sql}
            GROUP BY media_type
            ORDER BY taps DESC;
            """,
            params,
        ).fetchall()

        total_succ = sum(int(r["successes"] or 0) for r in media_rows)
        ncmc_row = next((r for r in media_rows if r["media_type"] == "NCMC"), None)
        ncmc_taps = int(ncmc_row["taps"] or 0) if ncmc_row else 0
        ncmc_succ = int(ncmc_row["successes"] or 0) if ncmc_row else 0

        other_taps = sum(int(r["taps"] or 0) for r in media_rows if r["media_type"] != "NCMC")
        other_succ = sum(int(r["successes"] or 0) for r in media_rows if r["media_type"] != "NCMC")

        north_star_pct = round(100.0 * ncmc_succ / total_succ, 2) if total_succ else 0.0
        ncmc_succ_rate = round(100.0 * ncmc_succ / ncmc_taps, 2) if ncmc_taps else 0.0
        other_succ_rate = round(100.0 * other_succ / other_taps, 2) if other_taps else 0.0

        gate_status = "GO" if ncmc_succ_rate >= 95.0 else "HOLD"
        gap_points = 0.0 if gate_status == "GO" else round(95.0 - ncmc_succ_rate, 2)

        media_breakdown = []
        for r in media_rows:
            taps = int(r["taps"] or 0)
            succ = int(r["successes"] or 0)
            s_rate = round(100.0 * succ / taps, 2) if taps else 0.0
            media_breakdown.append({
                "media_type": r["media_type"],
                "taps": taps,
                "successful_taps": succ,
                "success_rate_pct": s_rate,
                "decline_rate_pct": round(100.0 - s_rate, 2) if taps else 0.0,
            })

        owners_map = {
            str(r["code"]): str(r["owner"])
            for r in conn.execute("SELECT code, owner FROM decline_codes;").fetchall()
        }

        # Dynamically discover top NCMC failure cohorts in the selected period
        m_topup = conn.execute(
            f"""
            SELECT
                COUNT(*) AS cohort_taps,
                SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) AS declines
            FROM gate_transactions
            {_and("media_type = 'NCMC' AND online_topup_pending = 1")};
            """,
            params,
        ).fetchone()

        m_svc = conn.execute(
            f"""
            SELECT
                COUNT(*) AS cohort_taps,
                SUM(CASE WHEN decline_code = 'SVC_NOT_CREATED' THEN 1 ELSE 0 END) AS declines
            FROM gate_transactions
            {_and("media_type = 'NCMC' AND first_transit_tap = 1")};
            """,
            params,
        ).fetchone()

        # Dynamically find the firmware with highest READ_TIMEOUT declines in this slice
        m_fw_timeout = conn.execute(
            f"""
            SELECT
                gate_firmware,
                COUNT(*) AS cohort_taps,
                SUM(CASE WHEN decline_code = 'READ_TIMEOUT' THEN 1 ELSE 0 END) AS declines
            FROM gate_transactions
            {_and("media_type = 'NCMC' AND gate_firmware IS NOT NULL")}
            GROUP BY gate_firmware
            ORDER BY declines DESC, cohort_taps DESC
            LIMIT 1;
            """,
            params,
        ).fetchone()

        # Also check other decline codes (e.g. CARD_BLOCKED) so non-standard datasets surface real top drivers
        m_other_codes = conn.execute(
            f"""
            SELECT
                decline_code,
                COUNT(*) AS declines
            FROM gate_transactions
            {_and("media_type = 'NCMC' AND decline_code IS NOT NULL AND decline_code NOT IN ('INSUFF_OFFLINE_BAL', 'SVC_NOT_CREATED', 'READ_TIMEOUT')")}
            GROUP BY decline_code
            ORDER BY declines DESC
            LIMIT 2;
            """,
            params,
        ).fetchall()

        def _mode_entry(label: str, c_taps: int, c_decl: int, owner: str) -> Dict[str, Any]:
            return {
                "mode": label,
                "cohort_taps": c_taps,
                "share_of_ncmc_taps_pct": round(100.0 * c_taps / ncmc_taps, 2) if ncmc_taps else 0.0,
                "decline_count": c_decl,
                "share_of_ncmc_declines_pct": round(100.0 * c_decl / (ncmc_taps - ncmc_succ), 2) if (ncmc_taps - ncmc_succ) > 0 else 0.0,
                "owner": owner,
            }

        candidate_modes: List[Dict[str, Any]] = []
        if m_topup and int(m_topup["declines"] or 0) > 0:
            candidate_modes.append(
                _mode_entry(
                    "Top-up pending (online top-up not written to chip)",
                    int(m_topup["cohort_taps"] or 0),
                    int(m_topup["declines"] or 0),
                    owners_map.get("INSUFF_OFFLINE_BAL", "Issuer bank / acquirer"),
                )
            )
        if m_svc and int(m_svc["declines"] or 0) > 0:
            candidate_modes.append(
                _mode_entry(
                    "Service not created on first tap (SVC_NOT_CREATED)",
                    int(m_svc["cohort_taps"] or 0),
                    int(m_svc["declines"] or 0),
                    owners_map.get("SVC_NOT_CREATED", "Issuer bank"),
                )
            )
        if m_fw_timeout and int(m_fw_timeout["declines"] or 0) > 0:
            top_fw = str(m_fw_timeout["gate_firmware"])
            candidate_modes.append(
                _mode_entry(
                    f"{top_fw} firmware reader timeouts (READ_TIMEOUT)",
                    int(m_fw_timeout["cohort_taps"] or 0),
                    int(m_fw_timeout["declines"] or 0),
                    owners_map.get("READ_TIMEOUT", "AFC vendor"),
                )
            )
        for oc in m_other_codes:
            c_code = str(oc["decline_code"])
            c_decl = int(oc["declines"] or 0)
            if c_decl > 0:
                candidate_modes.append(
                    _mode_entry(
                        f"{c_code} declines",
                        c_decl,
                        c_decl,
                        owners_map.get(c_code, "SMRC"),
                    )
                )

        candidate_modes.sort(key=lambda m: -m["decline_count"])
        failure_modes = candidate_modes[:3]

        # Compute available week windows across full dataset for UI selector
        full_dr = conn.execute("SELECT MIN(ts) AS min_ts, MAX(ts) AS max_ts FROM gate_transactions;").fetchone()
        available_weeks: List[Dict[str, str]] = []
        if full_dr and full_dr["min_ts"] and full_dr["max_ts"]:
            try:
                d_start = datetime.fromisoformat(str(full_dr["min_ts"])).date()
                d_end = datetime.fromisoformat(str(full_dr["max_ts"])).date()
                cur = d_start
                while cur <= d_end:
                    nxt = min(cur + timedelta(days=6), d_end)
                    available_weeks.append({
                        "week_start": cur.isoformat(),
                        "label": _format_week_label(cur.isoformat(), nxt.isoformat()),
                    })
                    cur = cur + timedelta(days=7)
            except Exception:
                pass

        comp_rows = conn.execute(
            """
            SELECT COALESCE(theme, 'unclassified') AS theme, COALESCE(owner, 'Unrouted') AS owner, COUNT(*) AS count
            FROM complaints
            GROUP BY theme, owner
            ORDER BY count DESC, theme ASC;
            """
        ).fetchall()
        complaints_by_theme = [
            {"theme": str(r["theme"]), "owner": str(r["owner"]), "count": int(r["count"])}
            for r in comp_rows
        ]

        prop_rows = conn.execute(
            """
            SELECT action_type, COUNT(*) AS count
            FROM action_proposals
            WHERE status = 'PENDING_HUMAN_APPROVAL'
            GROUP BY action_type
            ORDER BY count DESC, action_type ASC;
            """
        ).fetchall()
        open_proposals = [
            {"action_type": str(r["action_type"]), "count": int(r["count"])}
            for r in prop_rows
        ]

    return {
        "ready": True,
        "week_covered": _format_week_label(min_ts, max_ts),
        "available_weeks": available_weeks,
        "date_range": {"start": min_ts, "end": max_ts},
        "caveat": "Synthetic sample data",
        "north_star": {
            "metric": "NCMC share of successful gate transactions",
            "ncmc_successful_taps": ncmc_succ,
            "total_successful_taps": total_succ,
            "share_pct": north_star_pct,
            "target_near_term_pct": 15.0,
            "target_12m_pct": 30.0,
        },
        "campaign_gate": {
            "threshold_pct": 95.0,
            "ncmc_success_rate_pct": ncmc_succ_rate,
            "other_media_success_rate_pct": other_succ_rate,
            "status": gate_status,
            "gap_points": gap_points,
            "media_breakdown": media_breakdown,
        },
        "failure_modes": failure_modes,
        "complaints_by_theme": {
            "total": sum(c["count"] for c in complaints_by_theme),
            "items": complaints_by_theme,
        },
        "open_approval_proposals": {
            "total": sum(p["count"] for p in open_proposals),
            "by_type": open_proposals,
        },
    }


def render_scorecard_html(scorecard: Dict[str, Any], commentary: Optional[str] = None) -> str:
    """Render a standalone, inline-CSS, A4-printable HTML scorecard page (zero external assets)."""
    e = html.escape
    if not scorecard.get("ready"):
        return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"><title>SMRC NCMC Scorecard</title>
<style>body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Arial,sans-serif;padding:24px;color:#0f172a;background:#f8fafc;}}.box{{max-width:640px;margin:40px auto;background:#fff;border:1px solid #cbd5e1;border-radius:8px;padding:24px;}}</style>
</head><body><div class="box"><h2>SMRC Metro — NCMC Executive Scorecard</h2><p style="margin-top:8px;color:#475569;">{e(str(scorecard.get('week_covered', 'No transit data')))} — upload or seed an SMRC transit workbook to populate live scorecard metrics.</p></div></body></html>"""

    ns = scorecard.get("north_star", {})
    gate = scorecard.get("campaign_gate", {})
    modes = scorecard.get("failure_modes", [])
    complaints = (scorecard.get("complaints_by_theme") or {}).get("items", [])
    proposals = (scorecard.get("open_approval_proposals") or {}).get("by_type", [])
    total_props = (scorecard.get("open_approval_proposals") or {}).get("total", 0)
    total_comps = (scorecard.get("complaints_by_theme") or {}).get("total", 0)

    threshold_pct = gate.get("threshold_pct", 95.0)
    target_near = ns.get("target_near_term_pct", 15.0)
    target_12m = ns.get("target_12m_pct", 30.0)

    is_go = gate.get("status") == "GO"
    gate_bg = "#dcfce7" if is_go else "#fee2e2"
    gate_fg = "#166534" if is_go else "#991b1b"
    gate_note = f"Meets >= {threshold_pct}% threshold" if is_go else f"HOLD — {gate.get('gap_points', 0)} pts below {threshold_pct}% gate"

    media_rows_html = "".join(
        f"<tr><td><strong>{e(str(m['media_type']))}</strong></td><td>{m['taps']:,}</td>"
        f"<td>{m['successful_taps']:,}</td><td>{m['success_rate_pct']}%</td><td>{m['decline_rate_pct']}%</td></tr>"
        for m in gate.get("media_breakdown", [])
    )

    modes_rows_html = "".join(
        f"<tr><td>{e(m['mode'])}</td><td>{m['share_of_ncmc_taps_pct']}% ({m['cohort_taps']})</td>"
        f"<td><strong>{m['decline_count']}</strong></td><td>{e(m['owner'])}</td></tr>"
        for m in modes
    )

    complaints_html = "".join(
        f"<tr><td>{e(c['theme'])}</td><td>{e(c['owner'])}</td><td><strong>{c['count']}</strong></td></tr>"
        for c in complaints
    ) or "<tr><td colspan='3'>No complaints loaded</td></tr>"

    proposals_html = "".join(
        f"<tr><td><code>{e(p['action_type'])}</code></td><td><strong>{p['count']}</strong></td></tr>"
        for p in proposals
    ) or "<tr><td colspan='2'>No pending approval proposals</td></tr>"

    commentary_html = ""
    if commentary:
        commentary_html = f"""
        <div class="box commentary">
          <div class="lbl">AI-drafted commentary, check before sending</div>
          <p>{e(commentary)}</p>
        </div>
        """

    doc_title = f"SMRC NCMC Weekly MD Scorecard ({scorecard.get('week_covered', '')})"

    body_template = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>{e(doc_title)}</title>
<style>
  @page {{ size: A4; margin: 10mm; }}
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Arial, sans-serif; color: #0f172a; background: #f8fafc; padding: 16px; font-size: 12px; line-height: 1.4; }}
  .sheet {{ max-width: 780px; margin: 0 auto; background: #fff; border: 1px solid #cbd5e1; padding: 18px 22px; border-radius: 8px; }}
  .hdr {{ display: flex; justify-content: space-between; align-items: flex-start; border-bottom: 2px solid #0f172a; padding-bottom: 10px; margin-bottom: 12px; }}
  .hdr h1 {{ font-size: 18px; font-weight: 800; }}
  .meta {{ font-size: 11px; color: #475569; margin-top: 2px; }}
  .actions {{ display: flex; gap: 8px; }}
  .btn {{ display: inline-block; padding: 6px 11px; font-size: 11px; font-weight: 700; border-radius: 5px; text-decoration: none; cursor: pointer; border: 1px solid #2563eb; background: #2563eb; color: #fff; }}
  .btn.sec {{ background: #fff; color: #2563eb; }}
  .kpis {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; margin-bottom: 12px; }}
  .kpi {{ border: 1px solid #cbd5e1; border-radius: 6px; padding: 9px 11px; background: #f8fafc; }}
  .kpi .k {{ font-size: 10px; text-transform: uppercase; letter-spacing: 0.04em; color: #475569; font-weight: 700; }}
  .kpi .v {{ font-size: 20px; font-weight: 800; margin: 2px 0; }}
  .kpi .s {{ font-size: 10.5px; color: #475569; }}
  .badge {{ display: inline-block; padding: 2px 8px; border-radius: 999px; font-weight: 800; font-size: 12px; background: {gate_bg}; color: {gate_fg}; }}
  .box {{ border: 1px solid #e2e8f0; border-radius: 6px; padding: 10px 12px; margin-bottom: 10px; }}
  .box h2 {{ font-size: 12.5px; font-weight: 800; margin-bottom: 6px; text-transform: uppercase; letter-spacing: 0.03em; color: #1e293b; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 11px; }}
  th, td {{ text-align: left; padding: 5px 6px; border-bottom: 1px solid #e2e8f0; }}
  th {{ background: #f8fafc; font-weight: 700; color: #334155; }}
  .two-col {{ display: grid; grid-template-columns: 1.3fr 1fr; gap: 10px; }}
  .commentary {{ background: #fffbeb; border-color: #fde68a; }}
  .commentary .lbl {{ font-size: 10.5px; font-weight: 800; color: #92400e; text-transform: uppercase; margin-bottom: 4px; }}
  .ftr {{ display: flex; justify-content: space-between; font-size: 10px; color: #64748b; border-top: 1px solid #e2e8f0; padding-top: 8px; margin-top: 6px; }}
  @media print {{
    body {{ background: #fff; padding: 0; }}
    .sheet {{ border: none; padding: 0; max-width: none; }}
    .no-print {{ display: none !important; }}
  }}
</style>
</head>
<body>
<div class="sheet">
  <div class="hdr">
    <div>
      <h1>SMRC Metro — Weekly NCMC Executive Scorecard</h1>
      <div class="meta">Period covered: <strong>{e(str(scorecard.get('week_covered', '')))}</strong> &bull; {e(str(scorecard.get('caveat', 'Synthetic sample data')))}</div>
    </div>
    <div class="actions no-print">
      <a id="download-html-link" class="btn sec" download="smrc-ncmc-scorecard.html" href="#">Download HTML</a>
      <button type="button" class="btn" onclick="window.print()">Print / PDF</button>
    </div>
  </div>

  <div class="kpis">
    <div class="kpi">
      <div class="k">North Star (NCMC Share of Successful Taps)</div>
      <div class="v">{ns.get('share_pct', 0)}%</div>
      <div class="s">{ns.get('ncmc_successful_taps', 0):,} / {ns.get('total_successful_taps', 0):,} taps &bull; Target: {target_near:g}% &rarr; {target_12m:g}% (12m)</div>
    </div>
    <div class="kpi">
      <div class="k">NCMC vs Other Media Success</div>
      <div class="v">{gate.get('ncmc_success_rate_pct', 0)}%</div>
      <div class="s">Other media avg: {gate.get('other_media_success_rate_pct', 0)}%</div>
    </div>
    <div class="kpi">
      <div class="k">Campaign Gate (&ge; {threshold_pct:g}% Required)</div>
      <div class="v"><span class="badge">{e(str(gate.get('status', 'HOLD')))}</span></div>
      <div class="s">{e(gate_note)}</div>
    </div>
  </div>

  {commentary_html}

  <div class="box">
    <h2>Fare Media Performance</h2>
    <table>
      <thead><tr><th>Media Type</th><th>Total Taps</th><th>Successful</th><th>Success Rate</th><th>Decline Rate</th></tr></thead>
      <tbody>{media_rows_html}</tbody>
    </table>
  </div>

  <div class="box">
    <h2>Top 3 NCMC Failure Modes &amp; Owners</h2>
    <table>
      <thead><tr><th>Failure Mode</th><th>Share of NCMC Taps</th><th>Declines</th><th>Owner</th></tr></thead>
      <tbody>{modes_rows_html}</tbody>
    </table>
  </div>

  <div class="two-col">
    <div class="box">
      <h2>Complaints by Theme ({total_comps})</h2>
      <table>
        <thead><tr><th>Theme</th><th>Owner</th><th>Count</th></tr></thead>
        <tbody>{complaints_html}</tbody>
      </table>
    </div>
    <div class="box">
      <h2>Open Approval Proposals ({total_props})</h2>
      <table>
        <thead><tr><th>Proposal Type</th><th>Pending</th></tr></thead>
        <tbody>{proposals_html}</tbody>
      </table>
    </div>
  </div>

  <div class="ftr">
    <span>{e(str(scorecard.get('caveat', 'Synthetic sample data')))} &bull; Metrics computed from SQLite</span>
    <span>Governance: execution_locked = true (advisory proposals only)</span>
  </div>
</div>
<script>
  (function() {{
    var link = document.getElementById("download-html-link");
    if (link) {{
      var blob = new Blob([document.documentElement.outerHTML], {{ type: "text/html;charset=utf-8" }});
      link.href = URL.createObjectURL(blob);
    }}
  }})();
</script>
</body>
</html>"""
    return body_template
