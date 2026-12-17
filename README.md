# Felix — Transit & NCMC Decline Analyst (SMRC Metro)

[![Status](https://img.shields.io/badge/Status-Live_Demo-00C853?style=flat-square)](https://felix-payments-agent.onrender.com/)
[![Interface](https://img.shields.io/badge/Interface-Web_%7C_Slack_%7C_Teams-4A154B?style=flat-square)](https://payments-team-central.slack.com/archives/C0CGRRPPD99)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue?style=flat-square)](LICENSE)

> **Felix is an AI operations and incident analyst for Metro Transit (SMRC NCMC) and payment decline diagnostics. When fare-gate taps fail at metro stations, teams ask Felix why in the Web Console, Slack, or Microsoft Teams. Felix cleans raw gate exports, runs deterministic SQL checks on live tap records, pinpoints root causes across gate firmware, issuer banks, and pending top-ups in seconds, and drafts fixes for human approval.**

[🌐 Open Live Web App](https://felix-payments-agent.onrender.com/) &nbsp;•&nbsp; [💬 Test in Slack (`#payments-incidents`)](https://payments-team-central.slack.com/archives/C0CGRRPPD99)

---

## 🚇 Transit Use Case: SMRC Metro NCMC Adoption & Gate Reliability

Sagar Metro Rail Corporation (SMRC) wants to grow **NCMC (RuPay transit card)** share from **12.28% (baseline) → 15% → 30%** of successful metro rides and pass the **95% NCMC gate success rate** threshold before launching a full commuter campaign.

Today, **22.55% of NCMC taps fail** at the gates (vs **1.72%** across QR, SMRC Cards, and Tokens), blocking campaign launch. Felix solves this end-to-end for every transit team:
* **Metro Ops & AFC Engineers:** Spot faulty gate firmware (`READ_TIMEOUT` spikes), compare hourly peak vs off-peak drops, and draft governed vendor defect tickets.
* **Station Counter Staff:** Look up a card's last 4 characters to get a plain-English verdict, English/Hindi commuter scripts, escalation SLAs, and approval-locked counter actions.
* **Commuters:** Chat in English, Hindi, or Hinglish via the mobile-style Commuter Assistant (`get_card_status`, `lookup_decline_code`, `raise_case`).
* **Issuer Banks & Leadership:** Track bank-level first-tap activation failures (`SVC_NOT_CREATED`), route commuter complaints, and generate an A4-printable weekly **MD Scorecard** (`/transit/scorecard`).

---

## 💡 What Problem Felix Solves (In Simple Words)

Metro commuters tap four kinds of tickets at station gates: **NCMC** (RuPay bank transit cards), **QR (App)** tickets, **SMRC Cards**, and **Tokens**.

In the SMRC Blue Line sample data (3–9 Aug 2026), **22.55% of NCMC taps fail**, compared to only **1.72%** across QR, SMRC Cards, and Tokens combined. Those failures happen for three completely different reasons across three different teams:

1. **Gate reader firmware timeouts (`READ_TIMEOUT`)** — Older **Vendor B (`B-2.1`)** firmware times out at **12.71%** on NCMC cards vs ~**1.3%–1.4%** on `A-4.0` and `B-2.3`. *(Owner: AFC Vendor)*
2. **New cards failing on first tap (`SVC_NOT_CREATED`)** — **Godavari Bank** cards fail at **82.35%** on their first metro tap because the card's offline transit wallet was never activated. *(Owner: Issuer Bank)*
3. **Pending online recharges (`INSUFF_OFFLINE_BAL`)** — Commuters add money online, tap the gate before syncing the top-up onto the card chip, and get declined when chip balance is below the fare (**96.23%** decline rate when `Balance < Fare` and top-up is pending). *(Owner: Issuer Bank / Acquirer)*

Without Felix, operations teams spend hours cleaning messy Excel exports, writing SQL queries, sorting commuter complaints, and trying to figure out which bank or gate vendor owns the problem. Felix brings all of this into one place.

---

## ⚡ How Felix Works

```mermaid
flowchart LR
    A["1. Raw SMRC Workbook (.xlsx)\n5,035 gate taps + 90 complaints"] --> B["2. Auto-Clean & Load\nMerge NCMC variants, drop duplicates, fix dates & vendors"]
    B --> C["3. Deterministic SQL & Charts\nCompute exact rates across media, banks, firmware & hours"]
    C --> D["4. AI Diagnosis & Action Lock\nExplain root cause + draft human-approved ticket"]
```

1. **Cleans messy data automatically:** Merges naming variations (`RuPay NCMC`, `NCMC Card`, `ncmc`, `MCMC` → `NCMC`), drops duplicate transaction IDs, converts mixed date formats, backfills missing gate vendors, and converts `Y`/`N` flags to `1`/`0`.
2. **Calculates exact numbers in SQL/Python:** The AI never guesses percentages or counts. Every KPI, chart, and scorecard comes straight from SQLite queries over `gate_transactions`, `complaints`, and `decline_codes`.
3. **Protects personal data (Zero-PII):** Card references (`card_ref`) are blocked from direct AI SQL queries and replaced with temporary tokens like `{{CARD_REF_1}}` before any text goes to an LLM.
4. **Requires human approval:** Every vendor ticket or counter action is saved with `status = PENDING_HUMAN_APPROVAL` and `execution_locked = true`. Nothing changes in production automatically.

---

## 📊 Overview Dashboard (Transit Metrics & Charts)

The **Overview** page shows live transit health KPIs, a data-cleaning summary banner, an `.xlsx` workbook uploader, and **7 interactive Chart.js graphs + keyword breakdown table** computed from `gate_transactions` and `complaints`:

| # | Chart / Table on Overview Page | What It Shows |
| :--- | :--- | :--- |
| **1** | **Decline Rate by Media Type** | Compares `NCMC`, `QR (App)`, `SMRC Card`, and `Token` decline rates side by side. |
| **2** | **Declines by Code (Count)** | Ranks all decline codes (`INSUFF_OFFLINE_BAL`, `QR_EXPIRED`, `SVC_NOT_CREATED`, `READ_TIMEOUT`, `SMRC_LOW_BAL`, `TOKEN_INVALID`, `CARD_BLOCKED`) by volume. |
| **3** | **First-Tap `SVC_NOT_CREATED` Rate by Issuer Bank** | Shows which issuer bank's cards are missing their offline transit wallet on first metro tap. |
| **4** | **NCMC `READ_TIMEOUT` Rate by Gate Firmware** | Compares NCMC reader timeout rates across gate firmware versions (`B-2.1`, `A-4.0`, `B-2.3`). |
| **5** | **`INSUFF_OFFLINE_BAL` Rate: Top-Up Pending × Balance** | Crosses pending online top-ups (`Yes` / `No`) against chip balance (`Balance < Fare` vs `Balance >= Fare`). |
| **6** | **Decline Rate by Hour (All Media vs NCMC)** | Compares hourly decline rates across the day (`06:00`–`23:00`) for all media vs NCMC taps. |
| **7** | **Complaint Types by Keyword Count (Graph + Table)** | Groups commuter complaints by English/Hinglish keyword rules, showing counts, % share, owner, and top matched keywords. |

### Data Cleaning Rules (`app/transit/ingest.py`)

When you upload an `.xlsx` workbook (`POST /api/transit/upload`) or click **Reload Default SMRC Dataset** (`POST /api/transit/seed`), Felix automatically applies these cleaning steps:

* **Media-type cleanup:** `NCMC Card`, `ncmc`, `RuPay NCMC`, `RuPay-NCMC`, `MCMC` → `NCMC` (plus standardizing `QR (App)`, `SMRC Card`, `Token`).
* **Duplicate removal:** Drops duplicate `txn_id` rows (e.g., 35 duplicates removed out of 5,035 rows → **5,000 clean rows**).
* **Date & hour parsing:** Converts `DD/MM/YYYY HH:MM` slash timestamps into ISO-8601 and extracts the tap `hour`.
* **Vendor backfill:** Fills blank `gate_vendor` cells using the firmware prefix (`A-*` → `Vendor A`, `B-*` → `Vendor B`).
* **Flag conversion:** Converts `Y`/`N` strings in `first_transit_tap` and `online_topup_pending` to `1`/`0` (keeping blanks as `NULL` for non-NCMC media).

---

## 🚇 All Pages & Who Uses Them

| Page | Who It Is For | What You Can Do |
| :--- | :--- | :--- |
| **Overview** | Metro Ops & Leadership | View the 5 transit KPIs, data-cleaning summary, 6 diagnostic charts, upload `.xlsx` workbooks, and check Slack/Teams status. |
| **AI Investigation** | Ops Analysts & Engineers | Ask plain-English questions (e.g., *"Why are NCMC taps failing?"*) or run a full autonomous audit with live SQL tool logs. |
| **Findings** | Ops Leads & Admins | Review AI investigation findings and approve or reject governance proposals (`execution_locked = true`). |
| **Ops** | SMRC Metro Ops & AFC Engineers | Inspect per-gate health (red-shaded above 2x fleet decline rate), firmware latency (`median` & `p10`), hourly peak vs off-peak trend, automated `>= 3x` anomaly alerts, and draft vendor defect tickets. |
| **Station** | Station Counter & Gate Staff | Enter the last 4 characters of a commuter's card (`diagnose_card`) to see a plain-language verdict, English & Hindi commuter scripts, escalation SLA contacts, and approval-locked counter actions. |
| **Assistant** | Metro Commuters | Mobile-style chat in English, Hindi, or Hinglish using only 3 safe tools (`get_card_status`, `lookup_decline_code`, `raise_case` — no SQL tools exposed). |
| **Banks** | Issuer Bank Partners & SMRC Ops | View an own-cards-only NCMC scorecard vs all-bank averages, a tokenized decline feed, and single-click AI/keyword routing across all 90 commuter complaints. |
| **MD scorecard** | Managing Director & Board | View or print the standalone A4 weekly scorecard (`/transit/scorecard` & `/api/transit/scorecard`) tracking NCMC share (`12.3%` baseline → `15%` → `30%`), `GO`/`HOLD` `95%` campaign gate, top 3 failure modes, complaints, and open proposals. |
| **Zero-PII Shield** | Security & Compliance | Test live PII scrubbing/rehydration and inspect the SQL deny-list and privacy audit trail. |
| **Evaluation** | Product & Engineering | Benchmark AI investigation findings against isolated ground-truth files (`data/ground_truth_transit.json`). |
| **Enterprise Integrations** | IT & Platform Admins | Configure and audit Slack (`/api/slack/events`), Microsoft Teams (`/api/teams/messages`), and Common API (`/api/integration/message`) connections. |

---

## 🤖 Switching AI Models & Automatic Failover

Use the **Provider** and **Model** selector in the header (or `POST /api/config/model`) to switch models at any time:

* **Google Gemini:** `gemini-3.5-flash-lite` (default), `gemini-3.8-flash`, `gemini-2.5-flash`, `gemini-1.5-pro`
* **OpenAI ChatGPT:** `gpt-4o-mini`, `gpt-4o`, `gpt-4-turbo`
* **Claude Opus 5.5 (Anthropic):** `claude-opus-5-5` (enabled when `ANTHROPIC_API_KEY` is set in `.env` / Render)
* **Autonomous Local SQL Engine (`fallback`):** Deterministic offline engine that answers questions with zero external API keys.

When **Failover** is ON, Felix automatically falls back in order: `selected provider -> gemini -> openai -> anthropic -> deterministic fallback`, skipping any provider without an API key.

---

## 🛡️ Safety, Privacy & Synthetic Data Notice

* **Deterministic Numbers:** Every rate, count, quantile, and chart value comes from SQLite SQL queries and Python calculations (`app/monitor.py`, `app/transit/scorecard.py`, `app/issuer_scorecard.py`). LLMs only explain results, classify complaints, and draft text.
* **Human Approval Lock:** All vendor defect tickets, counter actions, and remediation proposals are stored in `action_proposals` (`app/security/approval.py`) with `status = PENDING_HUMAN_APPROVAL` and `execution_locked = 1`.
* **Zero-PII Privacy Vault:** `card_ref` and sensitive payment columns are blocked by the SQL deny-list and tokenized to `{{CARD_REF_n}}` in `app/privacy.py` before reaching any AI model.
* **Synthetic Sample Data:** The SMRC dataset (`data/raw/SMRC_Case_Study_Dataset.xlsx`, covering 3–9 Aug 2026) and escalation directory (`data/contacts.json`) are fictional synthetic sample data created for demonstration. All recommendations are advisory only.

---

## 🛠️ Quickstart: Run Locally in 2 Minutes

### Using Docker
```bash
git clone https://github.com/piyush07rai/felix-payments-agent.git
cd felix-payments-agent
docker compose up --build
```
Open [http://localhost:8000](http://localhost:8000) in your browser.

### Using Python
```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

On startup, Felix automatically initializes SQLite (`data/declines.db`) and cleans & loads `data/raw/SMRC_Case_Study_Dataset.xlsx` if the `gate_transactions` table is empty.

---

## 📄 License

Distributed under the Apache 2.0 License.
