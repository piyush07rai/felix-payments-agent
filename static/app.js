/**
 * Felix Transit Decline Analyst - Frontend Dashboard Controller
 * Connects to backend APIs and renders live Chart.js visualizations.
 */

// Global Chart Instances to prevent canvas collision
let chartMediaDecline = null;
let chartDeclinesByCode = null;
let chartFirstTapSvcBank = null;
let chartFirmwareTimeout = null;
let chartInsuffTopupBal = null;
let chartHourlyAllVsNcmc = null;
let chartComplaintsByKeyword = null;
let chartTopComplaintKeywords = null;
let chartOpsFirmware = null;
let chartOpsTrend = null;
let chartBankCodes = null;

// Global state
let currentFindings = [];
let totalActivityCount = 0;
let currentActiveRole = "admin";
let transitMetadataLoaded = false;

document.addEventListener("DOMContentLoaded", () => {
  initNavigation();
  initModelVersioning();
  initUploadForm();
  initGroundTruthUpload();
  initChatInterface();
  initPrivacyShield();
  initIntegrationsDashboard();
  initRoleSwitcher();
  initActionApprovalFramework();
  initTransitMetadata();
  initOpsDashboard();
  initStationDesk();
  initCommuterAssistant();
  initBanksAndComplaints();
  refreshAllDashboardData();
});

/**
 * Configure tab navigation between Overview, AI Investigation, Findings, and Evaluation.
 */
function initNavigation() {
  const tabs = document.querySelectorAll(".nav-tab");
  const panes = document.querySelectorAll(".tab-pane");

  tabs.forEach((tab) => {
    tab.addEventListener("click", () => {
      const targetTab = tab.getAttribute("data-tab");

      tabs.forEach((t) => {
        t.classList.remove("active");
        t.setAttribute("aria-selected", "false");
      });
      panes.forEach((p) => p.classList.remove("active"));

      tab.classList.add("active");
      tab.setAttribute("aria-selected", "true");

      const activePane = document.getElementById(`tab-${targetTab}`);
      if (activePane) {
        activePane.classList.add("active");
      }

      // If switching to Overview, trigger chart resize/redraw
      if (targetTab === "overview") {
        resizeCharts();
      }
      // If switching to Findings, refresh action proposals
      if (targetTab === "findings") {
        fetchActionProposals();
      }
      // If switching to Evaluation, refresh evaluation status
      if (targetTab === "evaluation") {
        fetchEvaluationStatus();
      }
      // If switching to Privacy Shield, refresh privacy data
      if (targetTab === "privacy") {
        fetchPrivacyData();
      }
      // If switching to Enterprise Integrations, refresh integrations data
      if (targetTab === "integrations") {
        fetchIntegrationsOverview();
        fetchIntegrationActivities();
      }
      // If switching to Ops, refresh NCMC gate health and anomalies
      if (targetTab === "ops") {
        fetchOpsData();
      }
      // If switching to Banks, refresh scorecard & complaints
      if (targetTab === "banks") {
        fetchBankScorecard();
        fetchComplaintsList();
      }
      // If switching to MD scorecard, reload embedded standalone page
      if (targetTab === "md-scorecard") {
        reloadMdScorecard();
      }
    });
  });

  const mdRefreshBtn = document.getElementById("md-scorecard-refresh-btn");
  const mdWeekSelect = document.getElementById("md-scorecard-week-select");
  if (mdRefreshBtn) {
    mdRefreshBtn.addEventListener("click", reloadMdScorecard);
  }
  if (mdWeekSelect) {
    mdWeekSelect.addEventListener("change", reloadMdScorecard);
  }

  // "Go to AI Investigation" shortcut button from Findings empty state
  const goToInvestBtn = document.getElementById("go-to-investigate-btn");
  if (goToInvestBtn) {
    goToInvestBtn.addEventListener("click", () => {
      const investTab = document.querySelector('.nav-tab[data-tab="investigation"]');
      if (investTab) investTab.click();
    });
  }

  // "All Pages & Who Uses Them" quick-jump buttons on Overview
  document.querySelectorAll(".overview-jump-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.getAttribute("data-jump-tab");
      const targetNav = target ? document.querySelector(`.nav-tab[data-tab="${target}"]`) : null;
      if (targetNav) {
        targetNav.click();
        window.scrollTo({ top: 0, behavior: "smooth" });
      }
    });
  });
}

/**
 * Admin Multi-Model Selector & Resiliency Controls (Gemini / ChatGPT / Local Fallback + Auto-Failover).
 * Allows choosing provider and manually typing or selecting any custom model endpoint name.
 */
function initModelVersioning() {
  const providerSelect = document.getElementById("model-provider-select");
  const modelInput = document.getElementById("model-name-input");
  const modelSetBtn = document.getElementById("model-set-btn");
  const failoverBtn = document.getElementById("failover-toggle-btn");
  const viewLogsBtn = document.getElementById("view-system-logs-btn");
  const logsModal = document.getElementById("system-logs-modal");
  const closeLogsBtn = document.getElementById("close-logs-modal-btn");
  const refreshLogsBtn = document.getElementById("refresh-logs-btn");
  const clearLogsBtn = document.getElementById("clear-logs-btn");
  const logsContent = document.getElementById("system-logs-content");

  let isFailoverEnabled = true;

  // 1. Fetch initial configuration from backend
  fetch("/api/config/model")
    .then(r => r.json())
    .then(d => {
      const anthropicOption = document.getElementById("anthropic-provider-option");
      if (anthropicOption) {
        if (d.anthropic_configured) {
          anthropicOption.disabled = false;
          anthropicOption.textContent = "Claude Opus 5.5 (Anthropic)";
          anthropicOption.title = "";
        } else {
          anthropicOption.disabled = true;
          anthropicOption.textContent = "Claude Opus 5.5 (Add ANTHROPIC_API_KEY in Render to enable)";
          anthropicOption.title = "Add ANTHROPIC_API_KEY in Render to enable";
        }
      }
      if (providerSelect && d.provider) {
        providerSelect.value = d.provider;
      }
      if (modelInput && d.model) {
        modelInput.value = d.model;
      }
      if (d.enable_failover !== undefined) {
        isFailoverEnabled = Boolean(d.enable_failover);
        updateFailoverBadge();
      }
    })
    .catch(() => {});

  // 2. Provider selection change -> automatically suggest default model name if empty
  if (providerSelect && modelInput) {
    providerSelect.addEventListener("change", () => {
      const p = providerSelect.value;
      if (p === "gemini") {
        if (!modelInput.value || modelInput.value.includes("gpt") || modelInput.value.includes("claude") || modelInput.value.includes("local")) {
          modelInput.value = "gemini-3.5-flash-lite";
        }
      } else if (p === "openai") {
        if (!modelInput.value || modelInput.value.includes("gemini") || modelInput.value.includes("claude") || modelInput.value.includes("local")) {
          modelInput.value = "gpt-4o-mini";
        }
      } else if (p === "anthropic") {
        modelInput.value = "claude-opus-5-5";
      } else if (p === "fallback") {
        modelInput.value = "local-analytical-engine";
      }
    });
  }

  // 3. Save / Update Model (supports arbitrary manual names like gemini-3.5-flash-lite)
  async function applyModelConfig() {
    if (!providerSelect || !modelInput) return;
    const provider = providerSelect.value;
    const model = modelInput.value.trim();

    if (!model) {
      alert("Please enter a valid model identifier (e.g. gemini-3.5-flash-lite, gpt-4o-mini).");
      return;
    }

    if (modelSetBtn) {
      modelSetBtn.disabled = true;
      modelSetBtn.textContent = "...";
    }

    try {
      const resp = await fetch("/api/config/model", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          provider: provider,
          model: model,
          enable_failover: isFailoverEnabled
        })
      });
      const data = await resp.json();
      if (resp.ok && data.success) {
        if (modelSetBtn) {
          modelSetBtn.textContent = "Saved ✓";
          setTimeout(() => {
            modelSetBtn.textContent = "Set";
            modelSetBtn.disabled = false;
          }, 1500);
        }
        await fetchSystemStatus();
      } else {
        alert(data.detail || "Failed to update AI model configuration.");
        if (modelSetBtn) {
          modelSetBtn.textContent = "Set";
          modelSetBtn.disabled = false;
        }
      }
    } catch (err) {
      alert(`Error updating AI model: ${err.message}`);
      if (modelSetBtn) {
        modelSetBtn.textContent = "Set";
        modelSetBtn.disabled = false;
      }
    }
  }

  if (modelSetBtn) {
    modelSetBtn.addEventListener("click", applyModelConfig);
  }

  if (modelInput) {
    modelInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        applyModelConfig();
      }
    });
  }

  // 3. Failover toggle
  function updateFailoverBadge() {
    if (!failoverBtn) return;
    if (isFailoverEnabled) {
      failoverBtn.style.background = "#ecfdf5";
      failoverBtn.style.color = "#047857";
      failoverBtn.style.borderColor = "#a7f3d0";
      failoverBtn.textContent = "⚡ Failover: ON";
      failoverBtn.title = "Automatic Failover active: Seamlessly switches if primary model times out or hits 500 error.";
    } else {
      failoverBtn.style.background = "#f1f5f9";
      failoverBtn.style.color = "#64748b";
      failoverBtn.style.borderColor = "#cbd5e1";
      failoverBtn.textContent = "⚡ Failover: OFF";
      failoverBtn.title = "Failover disabled: Only the primary model will be invoked.";
    }
  }

  if (failoverBtn) {
    failoverBtn.addEventListener("click", async () => {
      isFailoverEnabled = !isFailoverEnabled;
      updateFailoverBadge();
      try {
        await fetch("/api/config/model", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enable_failover: isFailoverEnabled })
        });
      } catch (e) {
        console.warn("Failed to persist failover toggle", e);
      }
    });
  }

  // 4. System Logs Modal & Live Polling
  async function loadSystemLogs() {
    if (!logsContent) return;
    logsContent.textContent = "Loading real-time system logs...";
    try {
      const resp = await fetch("/api/logs?limit=150");
      const data = await resp.json();
      if (data.logs && data.logs.length > 0) {
        logsContent.textContent = data.logs.map(entry => {
          const dt = entry.timestamp ? entry.timestamp.split("T")[1].replace("Z", "") : "";
          const cat = entry.category || "INFO";
          const msg = entry.message || "";
          const det = entry.details && Object.keys(entry.details).length > 0 ? " " + JSON.stringify(entry.details) : "";
          return `[${dt}] [${cat}] ${msg}${det}`;
        }).join("\n");
        logsContent.scrollTop = logsContent.scrollHeight;
      } else {
        logsContent.textContent = "No lifecycle logs recorded yet. Send a query via Slack, Teams, or Web Chat to observe live logs.";
      }
    } catch (err) {
      logsContent.textContent = `Error loading logs: ${err.message}`;
    }
  }

  if (viewLogsBtn && logsModal) {
    viewLogsBtn.addEventListener("click", () => {
      logsModal.style.display = "flex";
      loadSystemLogs();
    });
  }

  if (closeLogsBtn && logsModal) {
    closeLogsBtn.addEventListener("click", () => {
      logsModal.style.display = "none";
    });
  }

  if (refreshLogsBtn) {
    refreshLogsBtn.addEventListener("click", () => {
      loadSystemLogs();
    });
  }

  if (clearLogsBtn) {
    clearLogsBtn.addEventListener("click", async () => {
      if (confirm("Clear in-memory request lifecycle logs?")) {
        await fetch("/api/logs", { method: "DELETE" });
        loadSystemLogs();
      }
    });
  }
}

/**
 * Refresh all dashboard components, status badges, metrics, and charts.
 */
async function refreshAllDashboardData() {
  await Promise.all([
    fetchSystemStatus(),
    fetchDataStatusAndAnalytics(),
    fetchEvaluationStatus()
  ]);
}

/**
 * Fetch application and agent health status from backend API.
 */
async function fetchSystemStatus() {
  const agentBadge = document.getElementById("agent-status-badge");
  const agentText = document.getElementById("agent-status-text");

  try {
    const response = await fetch("/api/health");
    if (!response.ok) throw new Error(`HTTP error ${response.status}`);
    const data = await response.json();

    if (data.gemini) {
      const dot = agentBadge.querySelector(".status-dot");
      if (data.gemini.configured) {
        dot.className = "status-dot active";
        agentText.textContent = `Gemini: Ready (${data.gemini.model})`;
      } else {
        dot.className = "status-dot neutral";
        agentText.textContent = "Gemini: API Key Required";
      }
    }
  } catch (err) {
    console.warn("Could not retrieve system status:", err);
    agentText.textContent = "Status: Server Offline";
  }
}

/**
 * Fetch data status and actual transit analytics for Overview.
 */
async function fetchDataStatusAndAnalytics() {
  const dataBadge = document.getElementById("data-status-badge");
  const dataText = document.getElementById("data-status-text");
  const noDataNotice = document.getElementById("overview-no-data-notice");
  const cleaningBanner = document.getElementById("overview-cleaning-banner");
  const cleaningText = document.getElementById("overview-cleaning-text");
  const dateRangeBadge = document.getElementById("overview-date-range-badge");
  const metricsGrid = document.getElementById("overview-metrics-grid");
  const chartsGrid = document.getElementById("overview-charts-grid");
  const complaintsSection = document.getElementById("overview-complaints-section");
  const complaintsTotalBadge = document.getElementById("overview-complaints-total-badge");
  const investWarning = document.getElementById("investigation-no-data-banner");
  const chatInput = document.getElementById("chat-input");
  const chatSubmitBtn = document.getElementById("chat-submit-btn");
  const autonomousBtn = document.getElementById("run-autonomous-btn");

  try {
    const response = await fetch("/api/analytics/overview");
    if (!response.ok) throw new Error(`HTTP error ${response.status}`);
    const data = await response.json();

    const dot = dataBadge.querySelector(".status-dot");
    const tapCount = data.gate_transaction_count || data.transaction_count || 0;

    if (data.dataset_loaded && tapCount > 0) {
      // Data is present
      dot.className = "status-dot active";
      dataText.textContent = `Transit: ${tapCount.toLocaleString()} Taps`;

      if (noDataNotice) noDataNotice.style.display = "none";
      if (metricsGrid) metricsGrid.style.display = "grid";
      if (chartsGrid) chartsGrid.style.display = "grid";
      if (complaintsSection) {
        const hasComplaints = data.charts && Array.isArray(data.charts.complaints_by_keyword) && data.charts.complaints_by_keyword.length > 0;
        complaintsSection.style.display = hasComplaints ? "grid" : "none";
      }
      if (complaintsTotalBadge && data.metrics && data.metrics.complaints_count !== undefined) {
        complaintsTotalBadge.textContent = `${data.metrics.complaints_count} Complaints`;
      }
      if (investWarning) investWarning.style.display = "none";

      // Unlock investigation inputs
      if (chatInput) chatInput.disabled = false;
      if (chatSubmitBtn) chatSubmitBtn.disabled = false;
      if (autonomousBtn) autonomousBtn.disabled = false;

      // Update Transit KPI Cards and Cleaning Summary
      if (data.metrics) {
        const m = data.metrics;
        const setEl = (id, val) => {
          const el = document.getElementById(id);
          if (el) el.textContent = val;
        };

        setEl("kpi-total-taps", (m.total_taps || 0).toLocaleString());
        setEl("kpi-total-taps-sub", `${m.stations_count || 0} stations · ${m.gates_count || 0} gates`);
        setEl("kpi-success-rate", `${m.overall_success_rate}%`);
        setEl("kpi-success-sub", `${(m.overall_success_count || 0).toLocaleString()} successful taps`);
        setEl("kpi-decline-rate", `${m.overall_decline_rate}%`);
        setEl("kpi-decline-sub", `${(m.overall_decline_count || 0).toLocaleString()} declined taps`);
        setEl("kpi-ncmc-decline-rate", `${m.ncmc_decline_rate}%`);
        setEl("kpi-ncmc-decline-sub", `${(m.ncmc_declines || 0).toLocaleString()} / ${(m.ncmc_taps || 0).toLocaleString()} NCMC taps`);
        setEl("kpi-other-decline-rate", `${m.other_media_decline_rate}%`);
        setEl("kpi-other-decline-sub", `${(m.other_media_declines || 0).toLocaleString()} / ${(m.other_media_taps || 0).toLocaleString()} non-NCMC taps`);

        if (cleaningBanner && cleaningText) {
          cleaningBanner.style.display = "flex";
          const cs = m.cleaning_summary;
          if (cs && cs.rows_read) {
            cleaningText.textContent =
              `Cleaned ${cs.filename || "SMRC workbook"}: ${cs.gate_rows_loaded.toLocaleString()} unique taps ` +
              `(${cs.duplicates_dropped} duplicates dropped, ${cs.media_type_normalized} NCMC variants merged, ` +
              `${cs.slash_dates_parsed} slash dates parsed, ${cs.vendor_backfilled} vendors backfilled).`;
          } else {
            cleaningText.textContent =
              `Active transit dataset: ${m.total_taps.toLocaleString()} cleaned taps across NCMC, QR (App), SMRC Card, and Token.`;
          }
        }

        if (dateRangeBadge && m.date_range && m.date_range.start && m.date_range.end) {
          dateRangeBadge.textContent = `${m.date_range.start.slice(0, 10)} to ${m.date_range.end.slice(0, 10)}`;
        }
      }

      // Render 6 transit charts
      if (data.charts) {
        renderCharts(data.charts);
      }
    } else {
      // Data is missing
      dot.className = "status-dot neutral";
      dataText.textContent = "Transit: No Dataset";

      if (noDataNotice) noDataNotice.style.display = "block";
      if (cleaningBanner) cleaningBanner.style.display = "none";
      if (metricsGrid) metricsGrid.style.display = "none";
      if (chartsGrid) chartsGrid.style.display = "none";
      if (complaintsSection) complaintsSection.style.display = "none";
      if (investWarning) investWarning.style.display = "flex";

      // Lock investigation inputs
      if (chatInput) chatInput.disabled = true;
      if (chatSubmitBtn) chatSubmitBtn.disabled = true;
      if (autonomousBtn) autonomousBtn.disabled = true;

      destroyCharts();
    }
  } catch (err) {
    console.warn("Could not retrieve overview analytics:", err);
    dataText.textContent = "Transit: Status Error";
  }
}

/**
 * Fetch and render Evaluation status.
 */
async function fetchEvaluationStatus() {
  const missingNotice = document.getElementById("eval-missing-notice");
  const actionBar = document.getElementById("eval-action-bar");
  const resultsContainer = document.getElementById("eval-results-container");
  const gtBadge = document.getElementById("gt-status-badge");

  try {
    const res = await fetch("/api/evaluation");
    if (!res.ok) return;
    const data = await res.json();

    if (data.evaluation_status === "unavailable" || !data.ground_truth_loaded) {
      if (missingNotice) missingNotice.style.display = "block";
      if (actionBar) actionBar.style.display = "none";
      if (resultsContainer) resultsContainer.style.display = "none";
      if (gtBadge) {
        gtBadge.textContent = "Ground Truth: Missing";
        gtBadge.style.color = "var(--danger)";
      }
    } else {
      if (missingNotice) missingNotice.style.display = "none";
      if (actionBar) actionBar.style.display = "block";
      if (gtBadge) {
        gtBadge.textContent = "Ground Truth: Loaded";
        gtBadge.style.color = "var(--success)";
      }

      if (data.latest_evaluation && data.latest_evaluation.metrics) {
        renderEvaluationResults(data.latest_evaluation);
      }
    }
  } catch (err) {
    console.warn("Could not retrieve evaluation status:", err);
  }
}

/**
 * Configure Ground Truth Upload form.
 */
function initGroundTruthUpload() {
  const form = document.getElementById("gt-upload-form");
  const fileInput = document.getElementById("gt-file-input");
  const uploadBtn = document.getElementById("gt-upload-btn");
  const successAlert = document.getElementById("gt-alert-success");
  const successText = document.getElementById("gt-success-text");
  const errorAlert = document.getElementById("gt-alert-error");
  const errorText = document.getElementById("gt-error-text");
  const runEvalBtn = document.getElementById("run-eval-btn");

  fileInput.addEventListener("change", () => {
    uploadBtn.disabled = !(fileInput.files && fileInput.files[0]);
  });

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!fileInput.files || !fileInput.files[0]) return;

    const file = fileInput.files[0];
    if (!file.name.toLowerCase().endsWith(".json")) {
      errorAlert.style.display = "block";
      errorText.textContent = "Please select a valid .json ground-truth file.";
      successAlert.style.display = "none";
      return;
    }

    uploadBtn.disabled = true;
    uploadBtn.textContent = "Uploading...";
    successAlert.style.display = "none";
    errorAlert.style.display = "none";

    const formData = new FormData();
    formData.append("file", file);

    try {
      const resp = await fetch("/api/ground-truth/upload", {
        method: "POST",
        body: formData
      });
      const data = await resp.json();

      if (resp.ok && data.success) {
        successAlert.style.display = "block";
        successText.textContent = data.message || "Ground truth uploaded successfully.";
        fileInput.value = "";
        await fetchEvaluationStatus();
      } else {
        errorAlert.style.display = "block";
        errorText.textContent = data.detail || data.message || "Failed to upload ground truth.";
      }
    } catch (err) {
      errorAlert.style.display = "block";
      errorText.textContent = `Upload error: ${err.message}`;
    } finally {
      uploadBtn.disabled = false;
      uploadBtn.textContent = "Upload Ground Truth";
    }
  });

  // Run Evaluation Button
  if (runEvalBtn) {
    runEvalBtn.addEventListener("click", async () => {
      runEvalBtn.disabled = true;
      runEvalBtn.textContent = "Evaluating...";

      try {
        const resp = await fetch("/api/evaluate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({})
        });
        const data = await resp.json();

        if (resp.ok && data.evaluation_status === "evaluated") {
          renderEvaluationResults(data);
        } else {
          alert(`Evaluation Notice: ${data.message || data.detail || "Unable to run evaluation."}`);
        }
      } catch (err) {
        alert(`Evaluation error: ${err.message}`);
      } finally {
        runEvalBtn.disabled = false;
        runEvalBtn.textContent = "Run Evaluation Benchmark";
      }
    });
  }
}

function renderEvaluationResults(evalData) {
  const container = document.getElementById("eval-results-container");
  if (!container || !evalData || !evalData.metrics) return;

  const m = evalData.metrics;
  document.getElementById("eval-detection-rate").textContent = `${m.detection_rate}%`;
  document.getElementById("eval-precision").textContent = `${m.precision}%`;
  document.getElementById("eval-recall").textContent = `${m.recall}%`;
  document.getElementById("eval-false-positives").textContent = m.false_positives;
  document.getElementById("eval-runtime").textContent = `${m.runtime_seconds}s`;
  document.getElementById("eval-sql-count").textContent = m.sql_query_count;
  document.getElementById("eval-steps").textContent = m.agent_steps;
  document.getElementById("eval-cost").textContent = `$${m.estimated_cost_usd.toFixed(4)}`;

  const tbody = document.getElementById("eval-matrix-tbody");
  if (tbody && evalData.ground_truth_issues) {
    tbody.innerHTML = "";
    evalData.ground_truth_issues.forEach(gt => {
      const tr = document.createElement("tr");
      const tag = gt.detected
        ? `<span class="tag-detected">✓ Detected</span>`
        : `<span class="tag-missed">✕ Missed</span>`;

      tr.innerHTML = `
        <td style="font-weight: 700; color: var(--text-secondary);">${escapeHtml(gt.id)}</td>
        <td style="font-weight: 600;">${escapeHtml(gt.title)}</td>
        <td><code>${escapeHtml(gt.dimension)}: ${escapeHtml(gt.dimension_value)}</code></td>
        <td><span class="finding-cause-tag">${escapeHtml(gt.cause_category)}</span></td>
        <td>${tag}</td>
      `;
      tbody.appendChild(tr);
    });
  }

  container.style.display = "block";
}

/**
 * Render the 6 Transit Overview Chart.js visualizations using cleaned backend aggregations.
 */
function renderCharts(chartsData) {
  if (!chartsData || typeof Chart === "undefined") return;

  // 1. Decline Rate by Media Type (NCMC, QR (App), SMRC Card, Token)
  const mediaCtx = document.getElementById("chart-media-decline-rate");
  if (mediaCtx && chartsData.decline_by_media) {
    if (chartMediaDecline) chartMediaDecline.destroy();
    const rows = chartsData.decline_by_media;
    chartMediaDecline = new Chart(mediaCtx, {
      type: "bar",
      data: {
        labels: rows.map((d) => d.media_type),
        datasets: [{
          label: "Decline Rate (%)",
          data: rows.map((d) => d.decline_rate),
          backgroundColor: rows.map((d) => (d.media_type === "NCMC" ? "#dc2626" : "#3b82f6")),
          borderRadius: 6,
        }],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: {
              label: (ctx) => {
                const row = rows[ctx.dataIndex];
                return `Decline Rate: ${row.decline_rate}% (${row.declines} / ${row.taps} taps)`;
              },
            },
          },
        },
        scales: {
          y: { beginAtZero: true, ticks: { callback: (v) => `${v}%` } },
        },
      },
    });
  }

  // 2. Declines by Code (Count)
  const codeCtx = document.getElementById("chart-declines-by-code");
  if (codeCtx && chartsData.declines_by_code) {
    if (chartDeclinesByCode) chartDeclinesByCode.destroy();
    const rows = chartsData.declines_by_code;
    const ncmcCodes = new Set(["INSUFF_OFFLINE_BAL", "SVC_NOT_CREATED", "READ_TIMEOUT", "CARD_BLOCKED"]);
    chartDeclinesByCode = new Chart(codeCtx, {
      type: "bar",
      data: {
        labels: rows.map((d) => d.decline_code),
        datasets: [{
          label: "Decline Count",
          data: rows.map((d) => d.count),
          backgroundColor: rows.map((d) => (ncmcCodes.has(d.decline_code) ? "#f97316" : "#64748b")),
          borderRadius: 5,
        }],
      },
      options: {
        indexAxis: "y",
        responsive: true,
        maintainAspectRatio: false,
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: {
              label: (ctx) => {
                const row = rows[ctx.dataIndex];
                return `${row.count} declines (${row.share_of_declines_pct}%) · Owner: ${row.owner}`;
              },
            },
          },
        },
        scales: {
          x: { beginAtZero: true, ticks: { precision: 0 } },
        },
      },
    });
  }

  // 3. First-Tap SVC_NOT_CREATED Rate by Issuer Bank
  const bankCtx = document.getElementById("chart-first-tap-svc-bank");
  if (bankCtx && chartsData.first_tap_svc_by_bank) {
    if (chartFirstTapSvcBank) chartFirstTapSvcBank.destroy();
    const rows = chartsData.first_tap_svc_by_bank;
    chartFirstTapSvcBank = new Chart(bankCtx, {
      type: "bar",
      data: {
        labels: rows.map((d) => d.issuer_bank),
        datasets: [{
          label: "First-Tap SVC_NOT_CREATED Rate (%)",
          data: rows.map((d) => d.rate),
          backgroundColor: rows.map((d) => (d.rate >= 20 ? "#dc2626" : "#0ea5e9")),
          borderRadius: 6,
        }],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: {
              label: (ctx) => {
                const row = rows[ctx.dataIndex];
                return `SVC_NOT_CREATED: ${row.rate}% (${row.svc_not_created} / ${row.taps} first taps)`;
              },
            },
          },
        },
        scales: {
          y: { beginAtZero: true, max: 100, ticks: { callback: (v) => `${v}%` } },
        },
      },
    });
  }

  // 4. NCMC READ_TIMEOUT Rate by Gate Firmware
  const fwCtx = document.getElementById("chart-ncmc-timeout-firmware");
  if (fwCtx && chartsData.ncmc_read_timeout_by_firmware) {
    if (chartFirmwareTimeout) chartFirmwareTimeout.destroy();
    const rows = chartsData.ncmc_read_timeout_by_firmware;
    chartFirmwareTimeout = new Chart(fwCtx, {
      type: "bar",
      data: {
        labels: rows.map((d) => `${d.gate_firmware} (${d.gate_vendor})`),
        datasets: [{
          label: "NCMC READ_TIMEOUT Rate (%)",
          data: rows.map((d) => d.rate),
          backgroundColor: rows.map((d) => (d.rate >= 5 ? "#dc2626" : "#10b981")),
          borderRadius: 6,
        }],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: {
              label: (ctx) => {
                const row = rows[ctx.dataIndex];
                return `READ_TIMEOUT: ${row.rate}% (${row.read_timeouts} / ${row.taps} NCMC taps)`;
              },
            },
          },
        },
        scales: {
          y: { beginAtZero: true, ticks: { callback: (v) => `${v}%` } },
        },
      },
    });
  }

  // 5. INSUFF_OFFLINE_BAL Rate: Top-Up Pending × Balance
  const topupCtx = document.getElementById("chart-insuff-topup-balance");
  if (topupCtx && chartsData.insuff_bal_topup_by_balance) {
    if (chartInsuffTopupBal) chartInsuffTopupBal.destroy();
    const matrix = chartsData.insuff_bal_topup_by_balance;
    const labels = matrix.balance_buckets || ["Balance < Fare", "Balance >= Fare"];
    const seriesList = matrix.series || [];
    const palette = ["#dc2626", "#f59e0b"];

    chartInsuffTopupBal = new Chart(topupCtx, {
      type: "bar",
      data: {
        labels: labels,
        datasets: seriesList.map((s, idx) => ({
          label: s.label,
          data: (s.points || []).map((p) => p.rate),
          backgroundColor: palette[idx % palette.length],
          borderRadius: 5,
          _points: s.points || [],
        })),
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        plugins: {
          legend: { position: "top", labels: { boxWidth: 12, font: { size: 11 } } },
          tooltip: {
            callbacks: {
              label: (ctx) => {
                const pt = ctx.dataset._points && ctx.dataset._points[ctx.dataIndex];
                if (!pt) return `${ctx.dataset.label}: ${ctx.parsed.y}%`;
                return `${ctx.dataset.label}: ${pt.rate}% (${pt.insuff_declines} / ${pt.taps} NCMC taps)`;
              },
            },
          },
        },
        scales: {
          y: { beginAtZero: true, max: 100, ticks: { callback: (v) => `${v}%` } },
        },
      },
    });
  }

  // 6. Decline Rate by Hour (All Media vs NCMC)
  const hrCtx = document.getElementById("chart-hourly-all-vs-ncmc");
  if (hrCtx && chartsData.hourly_decline_all_vs_ncmc) {
    if (chartHourlyAllVsNcmc) chartHourlyAllVsNcmc.destroy();
    const rows = chartsData.hourly_decline_all_vs_ncmc;
    chartHourlyAllVsNcmc = new Chart(hrCtx, {
      type: "line",
      data: {
        labels: rows.map((d) => d.label),
        datasets: [
          {
            label: "NCMC Decline Rate (%)",
            data: rows.map((d) => d.ncmc_decline_rate),
            borderColor: "#dc2626",
            backgroundColor: "rgba(220, 38, 38, 0.08)",
            fill: false,
            tension: 0.25,
            borderWidth: 2.5,
            pointRadius: 3,
          },
          {
            label: "All Media Decline Rate (%)",
            data: rows.map((d) => d.all_decline_rate),
            borderColor: "#2563eb",
            backgroundColor: "rgba(37, 99, 235, 0.10)",
            fill: true,
            tension: 0.25,
            borderWidth: 2,
            pointRadius: 3,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        plugins: {
          legend: { position: "top", labels: { boxWidth: 12, font: { size: 11 } } },
          tooltip: {
            callbacks: {
              label: (ctx) => {
                const row = rows[ctx.dataIndex];
                if (ctx.datasetIndex === 0) {
                  return `NCMC: ${row.ncmc_decline_rate}% (${row.ncmc_declines} / ${row.ncmc_taps} taps)`;
                }
                return `All Media: ${row.all_decline_rate}% (${row.all_declines} / ${row.all_taps} taps)`;
              },
            },
          },
        },
        scales: {
          y: { beginAtZero: true, ticks: { callback: (v) => `${v}%` } },
        },
      },
    });
  }

  // 7. Complaint Types by Keyword Count (sorted dynamically: highest at top)
  const compRows = (chartsData.complaints_by_keyword || []).slice().sort((a, b) => b.count - a.count);
  const compCtx = document.getElementById("chart-complaints-by-keyword");
  if (compCtx && compRows.length) {
    if (chartComplaintsByKeyword) chartComplaintsByKeyword.destroy();
    const palette = ["#2563eb", "#0ea5e9", "#f59e0b", "#dc2626", "#7c3aed", "#10b981", "#64748b"];
    chartComplaintsByKeyword = new Chart(compCtx, {
      type: "bar",
      data: {
        labels: compRows.map((d) => d.label || d.theme),
        datasets: [{
          label: "Complaints",
          data: compRows.map((d) => d.count),
          backgroundColor: compRows.map((_, i) => palette[i % palette.length]),
          borderRadius: 5,
        }],
      },
      options: {
        indexAxis: "y",
        responsive: true,
        maintainAspectRatio: false,
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: {
              label: (ctx) => {
                const row = compRows[ctx.dataIndex];
                const topKws = (row.top_keywords || []).slice(0, 3).map((k) => `${k.keyword} (${k.count})`).join(", ");
                return `${row.count} complaints (${row.share_pct}%)${topKws ? ` · Keywords: ${topKws}` : ""}`;
              },
            },
          },
        },
        scales: {
          x: { beginAtZero: true, ticks: { precision: 0 } },
        },
      },
    });
  }

  // 8. Top Matched Complaint Keywords (horizontal bar graph, dynamically sorted highest at top)
  const kwRows = (chartsData.top_complaint_keywords || []).slice().sort((a, b) => b.count - a.count);
  const kwCtx = document.getElementById("chart-top-complaint-keywords");
  if (kwCtx && kwRows.length) {
    if (chartTopComplaintKeywords) chartTopComplaintKeywords.destroy();
    const themeColors = {
      top_up_not_reflected: "#2563eb",
      first_use_not_activated: "#f59e0b",
      card_not_read: "#dc2626",
      qr_or_token: "#0ea5e9",
      staff_awareness: "#7c3aed",
      refund_or_double_deduction: "#ec4899",
      non_gate_feature_request: "#64748b",
      positive_feedback: "#10b981",
      other: "#94a3b8",
    };
    chartTopComplaintKeywords = new Chart(kwCtx, {
      type: "bar",
      data: {
        labels: kwRows.map((d) => `${d.keyword} (${d.label || d.theme})`),
        datasets: [{
          label: "Keyword Matches",
          data: kwRows.map((d) => d.count),
          backgroundColor: kwRows.map((d) => themeColors[d.theme] || "#3b82f6"),
          borderRadius: 5,
        }],
      },
      options: {
        indexAxis: "y",
        responsive: true,
        maintainAspectRatio: false,
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: {
              label: (ctx) => {
                const row = kwRows[ctx.dataIndex];
                return `"${row.keyword}": ${row.count} complaint hits · ${row.label || row.theme} (${row.owner})`;
              },
            },
          },
        },
        scales: {
          x: { beginAtZero: true, ticks: { precision: 0 } },
        },
      },
    });
  }
}

function destroyCharts() {
  if (chartMediaDecline) { chartMediaDecline.destroy(); chartMediaDecline = null; }
  if (chartDeclinesByCode) { chartDeclinesByCode.destroy(); chartDeclinesByCode = null; }
  if (chartFirstTapSvcBank) { chartFirstTapSvcBank.destroy(); chartFirstTapSvcBank = null; }
  if (chartFirmwareTimeout) { chartFirmwareTimeout.destroy(); chartFirmwareTimeout = null; }
  if (chartInsuffTopupBal) { chartInsuffTopupBal.destroy(); chartInsuffTopupBal = null; }
  if (chartHourlyAllVsNcmc) { chartHourlyAllVsNcmc.destroy(); chartHourlyAllVsNcmc = null; }
  if (chartComplaintsByKeyword) { chartComplaintsByKeyword.destroy(); chartComplaintsByKeyword = null; }
  if (chartTopComplaintKeywords) { chartTopComplaintKeywords.destroy(); chartTopComplaintKeywords = null; }
}

function resizeCharts() {
  if (chartMediaDecline) chartMediaDecline.resize();
  if (chartDeclinesByCode) chartDeclinesByCode.resize();
  if (chartFirstTapSvcBank) chartFirstTapSvcBank.resize();
  if (chartFirmwareTimeout) chartFirmwareTimeout.resize();
  if (chartInsuffTopupBal) chartInsuffTopupBal.resize();
  if (chartHourlyAllVsNcmc) chartHourlyAllVsNcmc.resize();
  if (chartComplaintsByKeyword) chartComplaintsByKeyword.resize();
  if (chartTopComplaintKeywords) chartTopComplaintKeywords.resize();
}

/**
 * Configure SMRC .xlsx workbook drag-and-drop, upload submission, and default dataset seeding.
 */
function initUploadForm() {
  const form = document.getElementById("transit-upload-form");
  const fileInput = document.getElementById("transit-file-input");
  const dropzone = document.getElementById("transit-dropzone");
  const selectedFileBadge = document.getElementById("transit-selected-file-name");
  const uploadBtn = document.getElementById("transit-upload-btn");
  const uploadBtnText = document.getElementById("transit-upload-btn-text");
  const replaceCheckbox = document.getElementById("transit-replace-checkbox");
  const modeIndicator = document.getElementById("transit-mode-indicator");
  const successAlert = document.getElementById("transit-alert-success");
  const successText = document.getElementById("transit-success-text");
  const errorAlert = document.getElementById("transit-alert-error");
  const errorSummary = document.getElementById("transit-error-summary");
  const errorList = document.getElementById("transit-error-list");
  const seedBtn = document.getElementById("transit-seed-btn");

  if (!form || !fileInput || !dropzone) return;

  if (replaceCheckbox && modeIndicator) {
    replaceCheckbox.addEventListener("change", () => {
      if (replaceCheckbox.checked) {
        modeIndicator.textContent = "Mode: Clean Replace & Normalize";
        modeIndicator.className = "upload-mode-badge badge-reset";
      } else {
        modeIndicator.textContent = "Mode: Append New Taps";
        modeIndicator.className = "upload-mode-badge badge-append";
      }
    });
  }

  let selectedFile = null;

  function setSelectedFile(file) {
    if (!file) {
      selectedFile = null;
      if (selectedFileBadge) {
        selectedFileBadge.style.display = "none";
        selectedFileBadge.textContent = "";
      }
      if (uploadBtn) uploadBtn.disabled = true;
      return;
    }

    if (!file.name.toLowerCase().endsWith(".xlsx")) {
      showErrors("Invalid file type", ["Please select an SMRC workbook with a .xlsx extension."]);
      setSelectedFile(null);
      return;
    }

    selectedFile = file;
    if (selectedFileBadge) {
      selectedFileBadge.style.display = "inline-flex";
      selectedFileBadge.textContent = `${file.name} (${formatBytes(file.size)})`;
    }
    if (uploadBtn) uploadBtn.disabled = false;
    hideAlerts();
  }

  function hideAlerts() {
    if (successAlert) successAlert.style.display = "none";
    if (errorAlert) errorAlert.style.display = "none";
    if (errorList) errorList.innerHTML = "";
  }

  function showErrors(summary, errors) {
    if (successAlert) successAlert.style.display = "none";
    if (errorAlert) errorAlert.style.display = "flex";
    if (errorSummary) errorSummary.textContent = summary;
    if (errorList) {
      errorList.innerHTML = "";
      (errors || []).forEach((msg) => {
        const li = document.createElement("li");
        li.textContent = msg;
        errorList.appendChild(li);
      });
    }
  }

  function showSuccess(msg) {
    if (errorAlert) errorAlert.style.display = "none";
    if (successAlert) successAlert.style.display = "flex";
    if (successText) successText.textContent = msg;
  }

  fileInput.addEventListener("change", (e) => {
    if (e.target.files && e.target.files[0]) {
      setSelectedFile(e.target.files[0]);
    }
  });

  ["dragenter", "dragover"].forEach((eventName) => {
    dropzone.addEventListener(eventName, (e) => {
      e.preventDefault();
      e.stopPropagation();
      dropzone.classList.add("dragover");
    });
  });

  ["dragleave", "drop"].forEach((eventName) => {
    dropzone.addEventListener(eventName, (e) => {
      e.preventDefault();
      e.stopPropagation();
      dropzone.classList.remove("dragover");
    });
  });

  dropzone.addEventListener("drop", (e) => {
    if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0]) {
      setSelectedFile(e.dataTransfer.files[0]);
    }
  });

  async function reloadTransitViews() {
    transitMetadataLoaded = false;
    await Promise.all([
      refreshAllDashboardData(),
      initTransitMetadata(),
    ]);
  }

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!selectedFile) return;

    hideAlerts();
    if (uploadBtn) uploadBtn.disabled = true;
    if (uploadBtnText) uploadBtnText.textContent = "Uploading & Cleaning...";

    const formData = new FormData();
    formData.append("file", selectedFile);
    const replaceParam = replaceCheckbox && replaceCheckbox.checked ? "true" : "false";

    try {
      const response = await fetch(`/api/transit/upload?replace=${replaceParam}`, {
        method: "POST",
        body: formData,
      });
      const result = await response.json();

      if (response.ok && result.success) {
        const st = result.stats || {};
        showSuccess(
          `Loaded ${Number(st.gate_rows_loaded || 0).toLocaleString()} cleaned taps from ${result.filename} ` +
          `(${st.duplicates_dropped || 0} duplicates dropped, ${st.media_type_normalized || 0} NCMC variants normalized, ` +
          `${st.vendor_backfilled || 0} vendors backfilled).`
        );
        setSelectedFile(null);
        fileInput.value = "";
        await reloadTransitViews();
      } else {
        const msg = (result.detail && result.detail.message) || result.message || "Failed to ingest .xlsx workbook.";
        showErrors("Workbook Ingestion Failed", [msg]);
        if (uploadBtn) uploadBtn.disabled = false;
      }
    } catch (err) {
      showErrors("Network or Server Error", [err.message || "Unable to reach server."]);
      if (uploadBtn) uploadBtn.disabled = false;
    } finally {
      if (uploadBtnText) uploadBtnText.textContent = "Upload & Clean Workbook";
    }
  });

  if (seedBtn) {
    seedBtn.addEventListener("click", async () => {
      hideAlerts();
      seedBtn.disabled = true;
      seedBtn.textContent = "Loading SMRC Dataset...";
      try {
        const resp = await fetch("/api/transit/seed?replace=true", { method: "POST" });
        const data = await resp.json();
        if (resp.ok && data.success) {
          const st = data.stats || {};
          showSuccess(
            `Reloaded ${data.filename}: ${Number(st.gate_rows_loaded || 0).toLocaleString()} cleaned taps, ` +
            `${st.media_type_normalized || 0} media variants normalized, ${st.duplicates_dropped || 0} duplicates dropped.`
          );
          await reloadTransitViews();
        } else {
          const msg = (data.detail && data.detail.message) || data.message || "Failed to seed SMRC workbook.";
          showErrors("Seed Error", [msg]);
        }
      } catch (err) {
        showErrors("Error seeding SMRC dataset", [err.message]);
      } finally {
        seedBtn.disabled = false;
        seedBtn.textContent = "Reload Default SMRC Dataset";
      }
    });
  }
}

/**
 * Configure AI Investigation chat interface, prompt chips, and activity log.
 */
function initChatInterface() {
  const chatForm = document.getElementById("chat-form");
  const chatInput = document.getElementById("chat-input");
  const chatSubmitBtn = document.getElementById("chat-submit-btn");
  const chatStream = document.getElementById("chat-stream");
  const promptChipsList = document.getElementById("prompt-chips-list");
  const autonomousBtn = document.getElementById("run-autonomous-btn");
  const paymentsToggleBtn = document.getElementById("domain-toggle-payments");
  const transitToggleBtn = document.getElementById("domain-toggle-transit");

  let activeDomain = "transit";
  const DOMAIN_PROMPTS = {
    payments: [
      { label: "Biggest decline anomalies", prompt: "Investigate the biggest decline anomalies." },
      { label: "Why is response code 91 increasing?", prompt: "Why is response code 91 increasing?" },
      { label: "Issuer-specific approval issues", prompt: "Find issuer-specific approval issues." },
      { label: "Investigate 3DS timeouts", prompt: "Investigate 3DS timeouts." },
      { label: "RuPay electronics declines", prompt: "Investigate high-value RuPay electronics declines." },
      { label: "Recommend approval actions", prompt: "Recommend actions to improve approval rates." }
    ],
    transit: [
      { label: "Why are NCMC taps failing?", prompt: "Why are NCMC taps failing?" },
      { label: "Abnormal gate/firmware timeouts", prompt: "Which gates or firmware have abnormal timeouts?" },
      { label: "Banks failing on first use", prompt: "Which banks' cards fail on first use?" }
    ]
  };

  function setActiveDomain(domain) {
    activeDomain = domain === "transit" ? "transit" : "payments";
    if (paymentsToggleBtn && transitToggleBtn) {
      const isTransit = activeDomain === "transit";
      paymentsToggleBtn.className = isTransit ? "btn btn-sm btn-outline-secondary" : "btn btn-sm btn-primary";
      paymentsToggleBtn.style.background = isTransit ? "transparent" : "";
      transitToggleBtn.className = isTransit ? "btn btn-sm btn-primary" : "btn btn-sm btn-outline-secondary";
      transitToggleBtn.style.background = isTransit ? "" : "transparent";
    }
    if (promptChipsList) {
      const items = DOMAIN_PROMPTS[activeDomain] || DOMAIN_PROMPTS.payments;
      promptChipsList.innerHTML = items
        .map(item => `<button class="chip-btn" data-prompt="${item.prompt.replace(/"/g, "&quot;")}">${item.label}</button>`)
        .join("");
    }
    if (chatInput) {
      chatInput.placeholder = activeDomain === "transit"
        ? "Ask about NCMC gate failures, firmware timeouts, issuer first-tap drops, or card refs..."
        : "Ask about authorization drops, decline codes, or issuer issues...";
    }
  }

  if (paymentsToggleBtn) {
    paymentsToggleBtn.addEventListener("click", () => setActiveDomain("payments"));
  }
  if (transitToggleBtn) {
    transitToggleBtn.addEventListener("click", () => setActiveDomain("transit"));
  }

  let activeProgressBubble = null;

  function updateLiveChatProgress(ev) {
    if (!chatStream) return;
    if (!activeProgressBubble) {
      activeProgressBubble = document.createElement("div");
      activeProgressBubble.className = "chat-message assistant-message live-progress-bubble";
      activeProgressBubble.innerHTML = `
        <div class="message-sender">
          <span class="sender-avatar">AI</span>
          <span id="progress-agent-label">Felix Decline Analyst</span>
        </div>
        <div class="message-bubble" style="display: flex; align-items: center; gap: 12px; background: #f8fafc; border: 1px dashed #3b82f6; padding: 12px 16px; border-radius: 8px;">
          <div class="spinner-sm" style="width: 20px; height: 20px; border: 2px solid #cbd5e1; border-top-color: #3b82f6; border-radius: 50%; animation: spin 0.8s linear infinite; flex-shrink: 0;"></div>
          <div style="flex: 1;">
            <div style="font-weight: 600; font-size: 0.82rem; color: #1e40af; display: flex; align-items: center; gap: 6px;">
              <span id="chat-step-badge" style="background: #2563eb; color: #fff; padding: 1px 6px; border-radius: 4px; font-size: 0.72rem;">Step 1/15</span>
              <span id="chat-stage-label" style="text-transform: uppercase; font-size: 0.72rem; color: #64748b;">ANALYZING</span>
            </div>
            <div id="chat-progress-desc" style="font-size: 0.82rem; color: #1e293b; margin-top: 4px; font-weight: 500;">
              Formulating investigative hypothesis and analytical strategy...
            </div>
          </div>
        </div>
      `;
      chatStream.appendChild(activeProgressBubble);
      chatStream.scrollTop = chatStream.scrollHeight;
    }

    const badge = activeProgressBubble.querySelector("#chat-step-badge");
    const stage = activeProgressBubble.querySelector("#chat-stage-label");
    const desc = activeProgressBubble.querySelector("#chat-progress-desc");
    const agentLbl = activeProgressBubble.querySelector("#progress-agent-label");

    if (ev.step && badge) badge.textContent = `Step ${ev.step}/${ev.max_steps || 15}`;
    if ((ev.stage || ev.status) && stage) stage.textContent = (ev.stage || ev.status).toUpperCase().replace(/_/g, " ");
    const text = ev.action_text || ev.message;
    if (text && desc) desc.textContent = text;
    const agName = ev.agent_name || ev.agent;
    if (agName && agentLbl) agentLbl.textContent = agName;
    chatStream.scrollTop = chatStream.scrollHeight;
  }

  function removeLiveChatProgress() {
    if (activeProgressBubble) {
      activeProgressBubble.remove();
      activeProgressBubble = null;
    }
  }

  if (promptChipsList) {
    promptChipsList.addEventListener("click", (e) => {
      const chip = e.target.closest(".chip-btn");
      if (!chip) return;
      const promptText = chip.getAttribute("data-prompt");
      if (chatInput && promptText) {
        chatInput.value = promptText;
        chatInput.focus();
      }
    });
  }

  if (chatForm) {
    chatForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const query = chatInput.value.trim();
      if (!query) return;

      appendChatMessage("user", query);
      chatInput.value = "";
      setChatLoading(true);

      updateLiveBanner({
        agent_name: "Felix Decline Analyst",
        step: 1,
        max_steps: 15,
        status: "thinking",
        action_text: "Formulating investigative strategy and plan..."
      });

      updateLiveChatProgress({
        step: 1,
        max_steps: 15,
        stage: "thinking",
        action_text: "Formulating investigative strategy and hypothesis..."
      });

      let finalResponseHandled = false;

      await consumeEventStream(
        "/api/chat?stream=true",
        { message: query, max_steps: 15, domain: activeDomain },
        {
          onEvent: (ev) => {
            updateLiveBanner(ev);
            updateLiveChatProgress(ev);
            appendLiveToolEvent(ev);
          },
          onError: (errMsg) => {
            removeLiveChatProgress();
            appendChatMessage("assistant", `⚠️ ${errMsg}`);
            updateLiveBanner({
              status: "facing_error_retrying",
              action_text: `Encountered error: ${errMsg}`
            });
          },
          onComplete: (data) => {
            finalResponseHandled = true;
            removeLiveChatProgress();
            const respText = data.response || "Investigation completed.";
            appendChatMessage("assistant", respText, data.privacy_audit);
            if (data.findings && data.findings.length > 0) {
              updateFindings(data.findings);
            }
            updateLiveBanner({
              status: "completed",
              action_text: "Investigation concluded. Insights ready."
            });
            fetchPrivacyData();
          }
        }
      );

      removeLiveChatProgress();
      setChatLoading(false);
    });
  }

  if (autonomousBtn) {
    autonomousBtn.addEventListener("click", async () => {
      const isTransit = activeDomain === "transit";
      const promptText = isTransit
        ? "Perform a comprehensive NCMC transit gate decline investigation across media types, gate firmware, issuer banks, first taps, and pending top-ups."
        : "Perform full decline anomaly investigation across networks, issuers, channels, and response codes.";
      appendChatMessage("user", isTransit ? "⚡ Launched Full Autonomous Transit Audit" : "⚡ Launched Full Autonomous Decline Audit");
      setChatLoading(true);

      updateLiveBanner({
        agent_name: isTransit ? "Felix Transit Analyst" : "Felix Decline Analyst",
        step: 1,
        max_steps: 15,
        status: "thinking",
        action_text: "Initializing autonomous decline investigation chain..."
      });

      updateLiveChatProgress({
        step: 1,
        max_steps: 15,
        stage: "thinking",
        action_text: "Initializing autonomous decline investigation chain..."
      });

      await consumeEventStream(
        "/api/investigate?stream=true",
        { objective: promptText, max_steps: 15, domain: activeDomain },
        {
          onEvent: (ev) => {
            updateLiveBanner(ev);
            updateLiveChatProgress(ev);
            appendLiveToolEvent(ev);
          },
          onError: (errMsg) => {
            removeLiveChatProgress();
            appendChatMessage("assistant", `⚠️ ${errMsg}`);
            updateLiveBanner({
              status: "facing_error_retrying",
              action_text: `Encountered error: ${errMsg}`
            });
          },
          onComplete: (data) => {
            removeLiveChatProgress();
            const respText = data.response || "Autonomous audit completed.";
            appendChatMessage("assistant", respText, data.privacy_audit);
            if (data.findings && data.findings.length > 0) {
              updateFindings(data.findings);
            }
            updateLiveBanner({
              status: "completed",
              action_text: "Autonomous investigation complete. Findings generated."
            });
            fetchPrivacyData();
          }
        }
      );

      removeLiveChatProgress();
      setChatLoading(false);
    });
  }

  function setChatLoading(isLoading) {
    chatSubmitBtn.disabled = isLoading;
    if (autonomousBtn) autonomousBtn.disabled = isLoading;
    if (isLoading) {
      chatSubmitBtn.innerHTML = `<span>Thinking...</span>`;
    } else {
      chatSubmitBtn.innerHTML = `
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
          <line x1="22" y1="2" x2="11" y2="13"></line>
          <polygon points="22 2 15 22 11 13 2 9 22 2"></polygon>
        </svg>
        Send
      `;
    }
  }

  function renderMarkdown(text) {
    if (!text) return "";

    // 1. Sanitize raw HTML tags to prevent XSS
    const escaped = String(text)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;");

    const lines = escaped.split(/\r?\n/);
    const output = [];
    let inTable = false;
    let tableHeader = [];
    let tableAlignments = [];
    let tableRows = [];
    let inList = false;
    let listType = null;

    function flushList() {
      if (inList) {
        output.push(listType === "ul" ? "</ul>" : "</ol>");
        inList = false;
        listType = null;
      }
    }

    function formatInline(str) {
      if (!str) return "";
      return str
        .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
        .replace(/__(.+?)__/g, "<strong>$1</strong>")
        .replace(/`([^`]+)`/g, '<code class="chat-code">$1</code>')
        .replace(/\*([^*]+)\*/g, "<em>$1</em>");
    }

    function flushTable() {
      if (inTable) {
        let html = '<div class="chat-table-wrapper"><table class="chat-table"><thead><tr>';
        tableHeader.forEach((th, idx) => {
          const align = tableAlignments[idx] || "left";
          html += `<th style="text-align:${align}">${formatInline(th.trim())}</th>`;
        });
        html += "</tr></thead><tbody>";
        tableRows.forEach((row) => {
          html += "<tr>";
          row.forEach((cell, idx) => {
            const align = tableAlignments[idx] || "left";
            const trimmed = cell.trim();
            let cellHtml = formatInline(trimmed);

            // Highlight positive / negative diffs with badges
            const cleanText = trimmed.replace(/\*\*/g, "").trim();
            if (/^(\+[\d.]+%?)$/.test(cleanText)) {
              cellHtml = `<span class="badge-pos">${cellHtml}</span>`;
            } else if (/^(\-[\d.]+%?)$/.test(cleanText)) {
              cellHtml = `<span class="badge-neg">${cellHtml}</span>`;
            }
            html += `<td style="text-align:${align}">${cellHtml}</td>`;
          });
          html += "</tr>";
        });
        html += "</tbody></table></div>";
        output.push(html);
        inTable = false;
        tableHeader = [];
        tableAlignments = [];
        tableRows = [];
      }
    }

    for (let i = 0; i < lines.length; i++) {
      const rawLine = lines[i];
      const trimmed = rawLine.trim();

      // Check if line is a table line
      if (trimmed.startsWith("|") && trimmed.endsWith("|")) {
        flushList();
        const cells = trimmed.slice(1, -1).split("|");
        if (!inTable) {
          // Look ahead for delimiter row (e.g. | :--- | :---: |)
          if (i + 1 < lines.length && /^\s*\|?\s*:?-+:?\s*\|/.test(lines[i + 1].trim())) {
            inTable = true;
            tableHeader = cells;
            const sepCells = lines[i + 1].trim().replace(/^\||\|$/g, "").split("|");
            tableAlignments = sepCells.map((s) => {
              const t = s.trim();
              if (t.startsWith(":") && t.endsWith(":")) return "center";
              if (t.endsWith(":")) return "right";
              return "left";
            });
            i++; // Skip delimiter row
            continue;
          }
        } else {
          tableRows.push(cells);
          continue;
        }
      } else {
        flushTable();
      }

      // Horizontal rule
      if (/^(---+|\*\*\*+|___+)$/.test(trimmed)) {
        flushList();
        output.push('<hr class="chat-divider">');
        continue;
      }

      // Headers
      if (trimmed.startsWith("#### ")) {
        flushList();
        output.push(`<h5 class="chat-heading">${formatInline(trimmed.slice(5))}</h5>`);
        continue;
      }
      if (trimmed.startsWith("### ")) {
        flushList();
        output.push(`<h4 class="chat-heading">${formatInline(trimmed.slice(4))}</h4>`);
        continue;
      }
      if (trimmed.startsWith("## ")) {
        flushList();
        output.push(`<h3 class="chat-heading">${formatInline(trimmed.slice(3))}</h3>`);
        continue;
      }
      if (trimmed.startsWith("# ")) {
        flushList();
        output.push(`<h2 class="chat-heading">${formatInline(trimmed.slice(2))}</h2>`);
        continue;
      }

      // Unordered list
      const ulMatch = trimmed.match(/^[*•\-]\s+(.*)$/);
      if (ulMatch) {
        if (!inList || listType !== "ul") {
          flushList();
          inList = true;
          listType = "ul";
          output.push('<ul class="chat-list">');
        }
        output.push(`<li>${formatInline(ulMatch[1])}</li>`);
        continue;
      }

      // Ordered list
      const olMatch = trimmed.match(/^(\d+)\.\s+(.*)$/);
      if (olMatch) {
        if (!inList || listType !== "ol") {
          flushList();
          inList = true;
          listType = "ol";
          output.push('<ol class="chat-list">');
        }
        output.push(`<li>${formatInline(olMatch[2])}</li>`);
        continue;
      }

      // Paragraph or blank
      flushList();
      if (trimmed.length === 0) {
        output.push("");
      } else {
        output.push(`<p class="chat-paragraph">${formatInline(trimmed)}</p>`);
      }
    }

    flushList();
    flushTable();

    return output.filter((item) => item !== "").join("\n");
  }

  function appendChatMessage(role, text, privacyMeta = null) {
    const msgEl = document.createElement("div");
    msgEl.className = `chat-message ${role}-message`;

    const senderTitle = role === "user" ? "You (Payments PM)" : "Felix Decline Analyst Agent";
    const senderAvatar = role === "user" ? "PM" : "AI";

    let privacyHtml = "";
    if (privacyMeta && privacyMeta.total_entities_scrubbed > 0) {
      privacyHtml = `
        <div style="margin-top: 8px; font-size: 0.72rem; color: #065f46; background: #ecfdf5; border: 1px solid #a7f3d0; padding: 4px 8px; border-radius: 4px; display: inline-flex; align-items: center; gap: 4px;">
          <span>🛡️</span>
          <span><strong>Zero-PII Decoupling:</strong> ${privacyMeta.total_entities_scrubbed} entities scrubbed &amp; rehydrated locally.</span>
        </div>
      `;
    }

    const bodyContent = role === "assistant" ? renderMarkdown(text) : escapeHtml(text);

    msgEl.innerHTML = `
      <div class="message-sender">
        <span class="sender-avatar">${senderAvatar}</span>
        <span>${senderTitle}</span>
      </div>
      <div class="message-body">${bodyContent}${privacyHtml}</div>
    `;

    chatStream.appendChild(msgEl);
    chatStream.scrollTop = chatStream.scrollHeight;
  }
}

/**
 * Update top Live Agent Execution Banner.
 */
function updateLiveBanner(ev) {
  const banner = document.getElementById("live-agent-banner");
  const agentName = document.getElementById("live-agent-name");
  const chainStep = document.getElementById("live-chain-step");
  const actionText = document.getElementById("live-action-text");
  const stagePill = document.getElementById("live-stage-pill");

  if (!banner) return;
  banner.style.display = "flex";

  const agent = ev.agent_name || ev.agent;
  if (agent && agentName) {
    agentName.textContent = agent;
  }
  if (ev.step && chainStep) {
    chainStep.textContent = `Step ${ev.step}/${ev.max_steps || 15}`;
  }
  const text = ev.action_text || ev.message;
  if (text && actionText) {
    actionText.textContent = text;
  }

  const stage = ev.stage || ev.status;
  if (stagePill && stage) {
    stagePill.className = "stage-pill";
    if (stage === "thinking") {
      stagePill.classList.add("stage-thinking");
      stagePill.textContent = "THINKING";
    } else if (stage === "extracting_data") {
      stagePill.classList.add("stage-extracting");
      stagePill.textContent = "EXTRACTING DATA";
    } else if (stage === "facing_error_retrying") {
      stagePill.classList.add("stage-retry");
      stagePill.textContent = "FACING ERROR / RETRYING";
    } else if (stage === "drafting_action") {
      stagePill.classList.add("stage-drafting");
      stagePill.textContent = "DRAFTING ACTION";
    } else if (stage === "completed") {
      stagePill.classList.add("stage-completed");
      stagePill.textContent = "COMPLETED";
    } else {
      stagePill.classList.add("stage-thinking");
      stagePill.textContent = stage.toUpperCase().replace(/_/g, " ");
    }
  }
}

/**
 * Append live tool execution events to the activity stream in real time.
 */
function appendLiveToolEvent(ev) {
  const container = document.getElementById("agent-activity-stream");
  const counter = document.getElementById("activity-counter");
  if (!container) return;

  const placeholder = container.querySelector(".empty-activity-placeholder");
  if (placeholder) placeholder.remove();

  // If this is a tool_end event for a tool that had a tool_start, we can log the execution result
  totalActivityCount++;
  if (counter) counter.textContent = `${totalActivityCount} events`;

  const card = document.createElement("div");
  let cardClass = "activity-event-card";
  let stageTag = "";

  if (ev.type === "tool_error" || ev.stage === "facing_error_retrying") {
    cardClass += " status-error-retry";
    stageTag = `<span class="event-stage-tag tag-error">⚠️ ERROR / RETRYING</span>`;
  } else if (ev.type === "finding_drafted" || ev.stage === "drafting_action") {
    cardClass += " status-finding";
    stageTag = `<span class="event-stage-tag tag-finding">★ PM ACTION DRAFTED</span>`;
  } else if (ev.type === "tool_start" || ev.stage === "extracting_data") {
    cardClass += " status-extracting";
    stageTag = `<span class="event-stage-tag tag-extracting">EXTRACTING DATA</span>`;
  } else if (ev.type === "agent_thinking" || ev.status === "thinking") {
    cardClass += " status-thinking";
    stageTag = `<span class="event-stage-tag tag-thinking">THINKING</span>`;
  } else {
    cardClass += " status-success";
  }

  card.className = cardClass;

  const toolName = ev.tool || (ev.type === "agent_thinking" ? "chain_reasoning" : (ev.type || "agent_step"));
  const stepLabel = ev.step ? `Step ${ev.step}` : `Event ${totalActivityCount}`;
  const duration = ev.execution_time_ms ? `${ev.execution_time_ms}ms` : "";

  let detailContent = "";

  if (ev.action_text) {
    detailContent += `<div style="font-weight: 500; margin-bottom: 4px; color: var(--text-primary);">${escapeHtml(ev.action_text)}</div>`;
  }

  if (ev.inputs) {
    const inputsStr = ev.inputs.query ? ev.inputs.query : JSON.stringify(ev.inputs, null, 2);
    detailContent += `<pre class="event-code-block">${escapeHtml(inputsStr)}</pre>`;
  }

  if (ev.error) {
    detailContent += `
      <div style="background: #fef2f2; border: 1px solid #fecaca; color: #991b1b; padding: 6px 10px; border-radius: 4px; margin-top: 6px; font-size: 0.76rem;">
        <strong>Error encountered:</strong> ${escapeHtml(ev.error)}<br/>
        <span style="font-style: italic; color: #b91c1c;">Agent is analyzing error and adapting next query...</span>
      </div>`;
  }

  if (ev.rows_returned !== undefined) {
    detailContent += `<div style="margin-top: 4px; font-size: 0.74rem; color: var(--text-muted);">Rows returned: <strong>${ev.rows_returned}</strong></div>`;
  }

  card.innerHTML = `
    <div class="event-header">
      <div style="display: flex; align-items: center;">
        <span class="event-step">${stepLabel}</span>
        ${stageTag}
      </div>
      <div style="display: flex; align-items: center; gap: 8px;">
        <span class="event-tool-name">${escapeHtml(toolName)}</span>
        ${duration ? `<span class="event-time">${duration}</span>` : ""}
      </div>
    </div>
    ${detailContent}
  `;

  container.appendChild(card);
  container.scrollTop = container.scrollHeight;

  if (ev.finding) {
    addSingleFinding(ev.finding);
  }
}

/**
 * Helper to stream Server-Sent Events from the backend.
 */
async function consumeEventStream(url, payload, handlers) {
  const { onEvent, onError, onComplete } = handlers;

  try {
    const response = await fetch(url, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "Accept": "text/event-stream, application/json",
      },
      body: JSON.stringify(payload),
    });

    const contentType = response.headers.get("content-type") || "";

    if (!contentType.includes("text/event-stream")) {
      const data = await response.json();
      if (!response.ok) {
        if (onError) onError(data.detail || data.message || "Request failed");
      } else {
        if (onComplete) onComplete(data);
      }
      return;
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;

      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split(/\r?\n/);
      buffer = lines.pop() || "";

      for (const line of lines) {
        const trimmed = line.trim();
        if (trimmed.startsWith("data:")) {
          const jsonStr = trimmed.slice(5).trim();
          if (jsonStr) {
            try {
              const eventData = JSON.parse(jsonStr);
              if (onEvent) onEvent(eventData);
              if (eventData.type === "completed" && onComplete) {
                onComplete(eventData.payload || eventData);
              }
            } catch (err) {
              console.warn("Failed to parse SSE event JSON:", jsonStr, err);
            }
          }
        }
      }
    }
  } catch (err) {
    if (onError) onError(err.message || "Network stream error");
  }
}

/**
 * Render batch Agent Execution Activity events (fallback).
 */
function renderAgentActivity(events) {
  const container = document.getElementById("agent-activity-stream");
  const counter = document.getElementById("activity-counter");
  if (!container || !events) return;

  const placeholder = container.querySelector(".empty-activity-placeholder");
  if (placeholder) placeholder.remove();

  events.forEach((ev) => {
    appendLiveToolEvent(ev);
  });

  if (counter) counter.textContent = `${totalActivityCount} events`;
  container.scrollTop = container.scrollHeight;
}

/**
 * Update Findings tab with structured PM cards.
 */
function updateFindings(findingsList) {
  currentFindings = findingsList || [];
  renderFindings();
}

function addSingleFinding(finding) {
  if (!finding) return;
  const exists = currentFindings.some(f => f.problem === finding.problem && f.recommended_action === finding.recommended_action);
  if (!exists) {
    currentFindings.push(finding);
    renderFindings();
  }
}

function renderFindings() {
  const emptyState = document.getElementById("findings-empty-state");
  const container = document.getElementById("findings-container");
  if (!container) return;

  if (!currentFindings || currentFindings.length === 0) {
    if (emptyState) emptyState.style.display = "block";
    container.style.display = "none";
    container.innerHTML = "";
    return;
  }

  if (emptyState) emptyState.style.display = "none";
  container.style.display = "grid";
  container.innerHTML = "";

  currentFindings.forEach((item) => {
    const card = document.createElement("div");
    const prioClass = (item.priority || "P1").toLowerCase().includes("p0") ? "priority-p0" : "priority-p1";
    card.className = `finding-card ${prioClass}`;

    card.innerHTML = `
      <div class="finding-header">
        <h3 class="finding-title">${escapeHtml(item.problem || "Payment Decline Anomaly")}</h3>
        <span class="priority-badge">${escapeHtml(item.priority || "P1 - High")}</span>
      </div>

      <div class="finding-section">
        <div class="finding-section-label">Root Cause Classification</div>
        <span class="finding-cause-tag">${escapeHtml(item.cause_category || "Unknown")}</span>
        <p style="margin-top: 4px; color: var(--text-secondary);">${escapeHtml(item.likely_cause || "")}</p>
      </div>

      <div class="finding-section">
        <div class="finding-section-label">Evidence & Statistical Drivers</div>
        <p style="color: var(--text-secondary);">${escapeHtml(item.evidence || "Empirical deviation from baseline.")}</p>
      </div>

      <div class="finding-section">
        <div class="finding-section-label">Recommended PM Action</div>
        <p style="font-weight: 500; color: var(--text-primary);">${escapeHtml(item.recommended_action || "")}</p>
      </div>

      <div class="uplift-box">
        <span class="uplift-label">Estimated Approval Uplift</span>
        <span class="uplift-value">${escapeHtml(item.estimated_approval_rate_uplift || "+0.0% (Estimated)")}</span>
      </div>

      <div class="finding-footer">
        <span>Owner: <strong>${escapeHtml(item.suggested_owner || "Payments PM")}</strong></span>
        <span>Confidence: <strong>${escapeHtml(item.confidence || "High")}</strong></span>
      </div>
    `;

    container.appendChild(card);
  });
}

function escapeHtml(str) {
  if (!str) return "";
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#039;");
}

function formatBytes(bytes) {
  if (bytes === 0) return "0 Bytes";
  const k = 1024;
  const sizes = ["Bytes", "KB", "MB", "GB"];
  const i = Math.floor(Math.log(bytes) / Math.log(k));
  return parseFloat((bytes / Math.pow(k, i)).toFixed(2)) + " " + sizes[i];
}

/**
 * Configure Zero-PII Shield simulation sandbox and live audit log controls.
 */
function initPrivacyShield() {
  const sampleTxnBtn = document.getElementById("privacy-sample-txn-btn");
  const sampleCardBtn = document.getElementById("privacy-sample-card-btn");
  const sampleDenyBtn = document.getElementById("privacy-sample-deny-btn");
  const testInput = document.getElementById("privacy-test-input");
  const runBtn = document.getElementById("privacy-test-run-btn");
  const refreshAuditBtn = document.getElementById("privacy-refresh-audit-btn");

  if (sampleTxnBtn && testInput) {
    sampleTxnBtn.addEventListener("click", () => {
      testInput.value = "Why was transaction bd3aa0d0-2cf7-46f0-a2b6-8a498a8eb49b declined by ICICI Bank?";
    });
  }

  if (sampleCardBtn && testInput) {
    sampleCardBtn.addEventListener("click", () => {
      testInput.value = "Can you check why customer john.doe@enterprise.com with card 4111 1111 1111 1111 had failure on txn bd3aa0d0-2cf7-46f0-a2b6-8a498a8eb49b?";
    });
  }

  if (sampleDenyBtn && testInput) {
    sampleDenyBtn.addEventListener("click", () => {
      testInput.value = "Run query: SELECT cvv, password, pin FROM transactions WHERE txn_id = 'bd3aa0d0-2cf7-46f0-a2b6-8a498a8eb49b'";
    });
  }

  if (runBtn && testInput) {
    runBtn.addEventListener("click", async () => {
      const textVal = testInput.value.trim();
      if (!textVal) return;

      runBtn.disabled = true;
      runBtn.innerHTML = "<span>Simulating Decoupling...</span>";

      try {
        const resp = await fetch("/api/privacy/test", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text: textVal })
        });
        const data = await resp.json();

        if (resp.ok && data.success) {
          renderSimulationResults(data);
          fetchPrivacyData();
        } else {
          alert(`Privacy Simulation error: ${data.detail || "Failed to run simulation."}`);
        }
      } catch (err) {
        alert(`Error running privacy test: ${err.message}`);
      } finally {
        runBtn.disabled = false;
        runBtn.innerHTML = "<span>Run Decoupling Simulation</span>";
      }
    });
  }

  if (refreshAuditBtn) {
    refreshAuditBtn.addEventListener("click", () => {
      fetchPrivacyData();
    });
  }

  // Initial fetch of privacy statistics
  fetchPrivacyData();
}

function renderSimulationResults(data) {
  const container = document.getElementById("privacy-sim-results");
  const rawBox = document.getElementById("sim-raw-input");
  const sanitizedBox = document.getElementById("sim-sanitized-output");
  const rehydratedBox = document.getElementById("sim-rehydrated-output");
  const mappingTbody = document.getElementById("sim-mapping-tbody");

  if (!container || !rawBox || !sanitizedBox || !rehydratedBox) return;

  rawBox.textContent = data.original_text || "";
  sanitizedBox.textContent = data.sanitized_for_llm || "";
  rehydratedBox.textContent = data.rehydrated_for_user || "";

  if (mappingTbody && data.token_mapping) {
    mappingTbody.innerHTML = "";
    const entries = Object.entries(data.token_mapping);
    if (entries.length === 0) {
      mappingTbody.innerHTML = `<tr><td colspan="2" style="padding: 8px; color: var(--text-muted); text-align: center;">No PII detected in sample input.</td></tr>`;
    } else {
      entries.forEach(([tok, real]) => {
        const tr = document.createElement("tr");
        tr.innerHTML = `
          <td style="padding: 6px 10px; font-weight: 700; color: #6d28d9;"><code>${escapeHtml(tok)}</code></td>
          <td style="padding: 6px 10px; color: var(--text-primary); font-family: monospace;">${escapeHtml(real)}</td>
        `;
        mappingTbody.appendChild(tr);
      });
    }
  }

  container.style.display = "block";
}

async function fetchPrivacyData() {
  try {
    const statusResp = await fetch("/api/privacy/status");
    if (statusResp.ok) {
      const s = await statusResp.json();
      const countEl = document.getElementById("privacy-total-scrubbed");
      if (countEl && s.total_global_scrub_events !== undefined) {
        countEl.textContent = s.total_global_scrub_events;
      }
      const denyEl = document.getElementById("privacy-deny-count");
      if (denyEl && s.forbidden_columns) {
        denyEl.textContent = `${s.forbidden_columns.length} Columns`;
      }
    }

    const auditResp = await fetch("/api/privacy/audit?limit=25");
    if (auditResp.ok) {
      const a = await auditResp.json();
      renderPrivacyAuditTable(a.audit_logs || []);
    }
  } catch (err) {
    console.debug("Failed to fetch privacy data:", err);
  }
}

function renderPrivacyAuditTable(logs) {
  const tbody = document.getElementById("privacy-audit-tbody");
  if (!tbody) return;

  tbody.innerHTML = "";

  if (!logs || logs.length === 0) {
    tbody.innerHTML = `
      <tr>
        <td colspan="6" style="padding: 16px; text-align: center; color: var(--text-muted);">
          No PII entities scrubbed yet. Run an investigation or test the simulation sandbox above.
        </td>
      </tr>
    `;
    return;
  }

  // Render recent logs in reverse chronological order
  [...logs].reverse().forEach(log => {
    const tr = document.createElement("tr");
    const timeFormatted = log.timestamp ? log.timestamp.split("T")[1]?.slice(0, 8) : "";
    tr.innerHTML = `
      <td style="padding: 8px 10px; color: var(--text-muted);">${escapeHtml(timeFormatted)}</td>
      <td style="padding: 8px 10px; font-weight: 600;">${escapeHtml(log.entity_type || "")}</td>
      <td style="padding: 8px 10px; color: #7c3aed;"><code>${escapeHtml(log.surrogate_token || "")}</code></td>
      <td style="padding: 8px 10px; font-family: monospace;">${escapeHtml(log.masked_preview || "")}</td>
      <td style="padding: 8px 10px;"><span class="event-stage-tag tag-extracting">${escapeHtml(log.action || "SCRUBBED")}</span></td>
      <td style="padding: 8px 10px; color: var(--text-secondary);">${escapeHtml(log.source || "")}</td>
    `;
    tbody.appendChild(tr);
  });
}

/* =========================================================================
   Phase 5: Enterprise Integrations Dashboard Controller
   ========================================================================= */

let activitySearchDebounceTimer = null;

function initIntegrationsDashboard() {
  // 1. Refresh button
  const refreshBtn = document.getElementById("refresh-integrations-btn");
  if (refreshBtn) {
    refreshBtn.addEventListener("click", () => {
      fetchIntegrationsOverview();
      fetchIntegrationActivities();
    });
  }

  // 2. Configure buttons on overview cards (Smooth scroll to form)
  const teamsConfigBtn = document.getElementById("teams-configure-btn");
  if (teamsConfigBtn) {
    teamsConfigBtn.addEventListener("click", () => {
      const pane = document.getElementById("pane-config-teams");
      if (pane) pane.scrollIntoView({ behavior: "smooth", block: "center" });
    });
  }

  const slackConfigBtn = document.getElementById("slack-configure-btn");
  if (slackConfigBtn) {
    slackConfigBtn.addEventListener("click", () => {
      const pane = document.getElementById("pane-config-slack");
      if (pane) pane.scrollIntoView({ behavior: "smooth", block: "center" });
    });
  }

  // 3. Disconnect buttons
  const teamsDisconnectBtn = document.getElementById("teams-disconnect-btn");
  if (teamsDisconnectBtn) {
    teamsDisconnectBtn.addEventListener("click", async () => {
      if (!confirm("Are you sure you want to disconnect Microsoft Teams? Felix will stop listening for Teams mentions.")) return;
      try {
        const resp = await fetch("/api/integrations/disconnect", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-User-Role": currentActiveRole,
          },
          body: JSON.stringify({ platform: "teams" }),
        });
        const data = await resp.json();
        if (resp.ok) {
          fetchIntegrationsOverview();
        } else {
          alert(`⚠️ ${data.detail || "Failed to disconnect Teams."}`);
        }
      } catch (err) {
        console.error("Failed to disconnect Teams:", err);
      }
    });
  }

  const slackDisconnectBtn = document.getElementById("slack-disconnect-btn");
  if (slackDisconnectBtn) {
    slackDisconnectBtn.addEventListener("click", async () => {
      if (!confirm("Are you sure you want to disconnect Slack? Felix will stop listening for Slack mentions.")) return;
      try {
        const resp = await fetch("/api/integrations/disconnect", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-User-Role": currentActiveRole,
          },
          body: JSON.stringify({ platform: "slack" }),
        });
        const data = await resp.json();
        if (resp.ok) {
          fetchIntegrationsOverview();
        } else {
          alert(`⚠️ ${data.detail || "Failed to disconnect Slack."}`);
        }
      } catch (err) {
        console.error("Failed to disconnect Slack:", err);
      }
    });
  }

  // 4. Form Submissions
  const teamsForm = document.getElementById("teams-config-form");
  if (teamsForm) {
    teamsForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      await handleSaveTeamsConfig();
    });
  }

  const slackForm = document.getElementById("slack-config-form");
  if (slackForm) {
    slackForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      await handleSaveSlackConfig();
    });
  }

  // 5. Test Connection Buttons
  const teamsTestBtn = document.getElementById("teams-test-conn-btn");
  if (teamsTestBtn) {
    teamsTestBtn.addEventListener("click", handleTestTeamsConnection);
  }

  const slackTestBtn = document.getElementById("slack-test-conn-btn");
  if (slackTestBtn) {
    slackTestBtn.addEventListener("click", handleTestSlackConnection);
  }

  // 6. Copy URL buttons
  document.querySelectorAll(".copy-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const targetId = btn.getAttribute("data-target");
      const input = document.getElementById(targetId);
      if (input) {
        navigator.clipboard.writeText(input.value).then(() => {
          const originalText = btn.textContent;
          btn.textContent = "Copied!";
          btn.classList.add("btn-success");
          setTimeout(() => {
            btn.textContent = originalText;
            btn.classList.remove("btn-success");
          }, 2000);
        });
      }
    });
  });

  // 7. Activity Filter Controls
  const filterPlatform = document.getElementById("activity-filter-platform");
  if (filterPlatform) {
    filterPlatform.addEventListener("change", () => fetchIntegrationActivities());
  }

  const filterStatus = document.getElementById("activity-filter-status");
  if (filterStatus) {
    filterStatus.addEventListener("change", () => fetchIntegrationActivities());
  }

  const searchInput = document.getElementById("activity-search-input");
  if (searchInput) {
    searchInput.addEventListener("input", () => {
      clearTimeout(activitySearchDebounceTimer);
      activitySearchDebounceTimer = setTimeout(() => {
        fetchIntegrationActivities();
      }, 300);
    });
  }

  const activityRefreshBtn = document.getElementById("activity-refresh-btn");
  if (activityRefreshBtn) {
    activityRefreshBtn.addEventListener("click", () => fetchIntegrationActivities());
  }

  // 8. Platform Listener Toggles
  const toggleSlack = document.getElementById("toggle-slack-enabled");
  if (toggleSlack) {
    toggleSlack.addEventListener("change", async () => {
      try {
        const resp = await fetch("/api/integrations/toggle", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-User-Role": currentActiveRole,
          },
          body: JSON.stringify({ platform: "slack", enabled: toggleSlack.checked }),
        });
        const data = await resp.json();
        if (!resp.ok) {
          alert(`⚠️ ${data.detail || "Permission denied to toggle listener."}`);
          toggleSlack.checked = !toggleSlack.checked;
        } else {
          fetchIntegrationsOverview();
        }
      } catch (err) {
        console.error("Error toggling Slack:", err);
      }
    });
  }

  const toggleTeams = document.getElementById("toggle-teams-enabled");
  if (toggleTeams) {
    toggleTeams.addEventListener("change", async () => {
      try {
        const resp = await fetch("/api/integrations/toggle", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-User-Role": currentActiveRole,
          },
          body: JSON.stringify({ platform: "teams", enabled: toggleTeams.checked }),
        });
        const data = await resp.json();
        if (!resp.ok) {
          alert(`⚠️ ${data.detail || "Permission denied to toggle listener."}`);
          toggleTeams.checked = !toggleTeams.checked;
        } else {
          fetchIntegrationsOverview();
        }
      } catch (err) {
        console.error("Error toggling Teams:", err);
      }
    });
  }
}

/**
 * Fetch overview data and update cards, forms, and system health status.
 */
async function fetchIntegrationsOverview() {
  try {
    const resp = await fetch("/api/integrations/overview");
    if (!resp.ok) return;
    const data = await resp.json();

    const origin = window.location.origin;

    // --- Microsoft Teams ---
    const teams = data.platforms?.teams || {};
    const teamsCardOrg = document.getElementById("teams-card-org");
    if (teamsCardOrg) teamsCardOrg.textContent = teams.organization_name || "Enterprise Microsoft 365 Tenant";

    const teamsCardLast = document.getElementById("teams-card-last-interaction");
    if (teamsCardLast) teamsCardLast.textContent = teams.last_successful_interaction || "Never";

    const teamsCardTotal = document.getElementById("teams-card-total-messages");
    if (teamsCardTotal) teamsCardTotal.textContent = (teams.total_messages || 0).toLocaleString();

    const teamsStatusPill = document.getElementById("teams-card-status");
    if (teamsStatusPill) {
      applyStatusPill(teamsStatusPill, teams.status, teams.status_label);
    }

    // Populate Teams Form
    const teamsAppIdInput = document.getElementById("teams-cfg-app-id");
    if (teamsAppIdInput && teams.app_id) teamsAppIdInput.value = teams.app_id;

    const teamsTenantIdInput = document.getElementById("teams-cfg-tenant-id");
    if (teamsTenantIdInput && teams.tenant_id) teamsTenantIdInput.value = teams.tenant_id;

    const teamsOrgInput = document.getElementById("teams-cfg-org-name");
    if (teamsOrgInput && teams.organization_name) teamsOrgInput.value = teams.organization_name;

    const teamsEndpointInput = document.getElementById("teams-cfg-endpoint");
    if (teamsEndpointInput) teamsEndpointInput.value = origin + (teams.messaging_endpoint || "/api/teams/messages");

    const teamsPwdInput = document.getElementById("teams-cfg-app-pwd");
    if (teamsPwdInput) {
      if (teams.has_app_password) {
        teamsPwdInput.placeholder = "•••••••••••• (Configured - leave blank to keep)";
      } else {
        teamsPwdInput.placeholder = "Enter Microsoft Client Secret";
      }
    }

    // --- Slack ---
    const slack = data.platforms?.slack || {};
    const slackCardWs = document.getElementById("slack-card-workspace");
    if (slackCardWs) slackCardWs.textContent = slack.workspace_name || "Enterprise Slack Workspace";

    const slackCardLast = document.getElementById("slack-card-last-interaction");
    if (slackCardLast) slackCardLast.textContent = slack.last_successful_interaction || "Never";

    const slackCardTotal = document.getElementById("slack-card-total-messages");
    if (slackCardTotal) slackCardTotal.textContent = (slack.total_messages || 0).toLocaleString();

    const slackStatusPill = document.getElementById("slack-card-status");
    if (slackStatusPill) {
      applyStatusPill(slackStatusPill, slack.status, slack.status_label);
    }

    // Populate Slack Form
    const slackAppIdInput = document.getElementById("slack-cfg-app-id");
    if (slackAppIdInput && slack.app_id) slackAppIdInput.value = slack.app_id;

    const slackWsIdInput = document.getElementById("slack-cfg-workspace-id");
    if (slackWsIdInput && slack.workspace_id) slackWsIdInput.value = slack.workspace_id;

    const slackWsNameInput = document.getElementById("slack-cfg-workspace-name");
    if (slackWsNameInput && slack.workspace_name) slackWsNameInput.value = slack.workspace_name;

    const slackBotHandleInput = document.getElementById("slack-cfg-bot-user-id");
    if (slackBotHandleInput && slack.bot_user_id) slackBotHandleInput.value = slack.bot_user_id;

    const slackWebhookInput = document.getElementById("slack-cfg-webhook");
    if (slackWebhookInput) slackWebhookInput.value = origin + (slack.event_subscription_url || "/api/slack/events");

    const slackTokenInput = document.getElementById("slack-cfg-bot-token");
    if (slackTokenInput) {
      if (slack.has_bot_token) {
        slackTokenInput.placeholder = "xoxb-•••••••••••• (Configured - leave blank to keep)";
      } else {
        slackTokenInput.placeholder = "xoxb-... (Enter Bot Token)";
      }
    }

    const slackSecretInput = document.getElementById("slack-cfg-signing-secret");
    if (slackSecretInput) {
      if (slack.has_signing_secret) {
        slackSecretInput.placeholder = "•••••••••••• (Configured - leave blank to keep)";
      } else {
        slackSecretInput.placeholder = "Enter Signing Secret";
      }
    }

    // --- Toggles & Health ---
    const toggleSlack = document.getElementById("toggle-slack-enabled");
    if (toggleSlack) toggleSlack.checked = !!slack.enabled;

    const toggleTeams = document.getElementById("toggle-teams-enabled");
    if (toggleTeams) toggleTeams.checked = !!teams.enabled;

    const healthVolume = document.getElementById("health-total-volume");
    if (healthVolume) healthVolume.textContent = (data.health?.total_messages_all || 0).toLocaleString();

  } catch (err) {
    console.debug("Error fetching integrations overview:", err);
  }
}

/**
 * Apply status pill styling and text dynamically.
 */
function applyStatusPill(element, status, label) {
  element.className = "integration-status-pill";
  if (status === "connected") {
    element.classList.add("status-connected");
  } else if (status === "disconnected") {
    element.classList.add("status-disconnected");
  } else if (status === "error") {
    element.classList.add("status-error");
  } else {
    element.classList.add("status-config-req");
  }
  element.innerHTML = `<span class="status-dot"></span> ${escapeHtml(label || "Configuration Required")}`;
}

/**
 * Save Microsoft Teams configuration to backend.
 */
async function handleSaveTeamsConfig() {
  const saveBtn = document.getElementById("teams-save-cfg-btn");
  const feedback = document.getElementById("teams-cfg-feedback");
  const appId = document.getElementById("teams-cfg-app-id")?.value?.trim();
  const tenantId = document.getElementById("teams-cfg-tenant-id")?.value?.trim();
  const appPwd = document.getElementById("teams-cfg-app-pwd")?.value?.trim();
  const orgName = document.getElementById("teams-cfg-org-name")?.value?.trim();

  if (saveBtn) saveBtn.textContent = "Saving...";

  try {
    const payload = {};
    if (appId !== undefined) payload.app_id = appId;
    if (tenantId !== undefined) payload.tenant_id = tenantId;
    if (appPwd) payload.app_password = appPwd;
    if (orgName !== undefined) payload.organization_name = orgName;

    const resp = await fetch("/api/integrations/teams/configure", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-User-Role": currentActiveRole,
      },
      body: JSON.stringify(payload),
    });

    const data = await resp.json();
    if (feedback) {
      feedback.style.display = "block";
      if (resp.ok) {
        feedback.style.background = "#ecfdf5";
        feedback.style.color = "#065f46";
        feedback.style.border = "1px solid #a7f3d0";
        feedback.textContent = "✓ Teams configuration saved securely.";
        document.getElementById("teams-cfg-app-pwd").value = "";
      } else {
        feedback.style.background = "#fef2f2";
        feedback.style.color = "#991b1b";
        feedback.style.border = "1px solid #fecaca";
        feedback.textContent = `⚠️ ${data.detail || "Error saving configuration."}`;
      }
    }
    fetchIntegrationsOverview();
  } catch (err) {
    if (feedback) {
      feedback.style.display = "block";
      feedback.style.background = "#fef2f2";
      feedback.style.color = "#991b1b";
      feedback.textContent = `⚠️ Network error: ${err.message}`;
    }
  } finally {
    if (saveBtn) saveBtn.textContent = "Save Teams Configuration";
  }
}

/**
 * Save Slack configuration to backend.
 */
async function handleSaveSlackConfig() {
  const saveBtn = document.getElementById("slack-save-cfg-btn");
  const feedback = document.getElementById("slack-cfg-feedback");
  const appId = document.getElementById("slack-cfg-app-id")?.value?.trim();
  const wsId = document.getElementById("slack-cfg-workspace-id")?.value?.trim();
  const botToken = document.getElementById("slack-cfg-bot-token")?.value?.trim();
  const signingSecret = document.getElementById("slack-cfg-signing-secret")?.value?.trim();
  const wsName = document.getElementById("slack-cfg-workspace-name")?.value?.trim();
  const botHandle = document.getElementById("slack-cfg-bot-user-id")?.value?.trim();

  if (saveBtn) saveBtn.textContent = "Saving...";

  try {
    const payload = {};
    if (appId !== undefined) payload.app_id = appId;
    if (wsId !== undefined) payload.workspace_id = wsId;
    if (botToken) payload.bot_token = botToken;
    if (signingSecret) payload.signing_secret = signingSecret;
    if (wsName !== undefined) payload.workspace_name = wsName;
    if (botHandle !== undefined) payload.bot_user_id = botHandle;

    const resp = await fetch("/api/integrations/slack/configure", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-User-Role": currentActiveRole,
      },
      body: JSON.stringify(payload),
    });

    const data = await resp.json();
    if (feedback) {
      feedback.style.display = "block";
      if (resp.ok) {
        feedback.style.background = "#ecfdf5";
        feedback.style.color = "#065f46";
        feedback.style.border = "1px solid #a7f3d0";
        feedback.textContent = "✓ Slack configuration saved securely.";
        document.getElementById("slack-cfg-bot-token").value = "";
        document.getElementById("slack-cfg-signing-secret").value = "";
      } else {
        feedback.style.background = "#fef2f2";
        feedback.style.color = "#991b1b";
        feedback.style.border = "1px solid #fecaca";
        feedback.textContent = `⚠️ ${data.detail || "Error saving configuration."}`;
      }
    }
    fetchIntegrationsOverview();
  } catch (err) {
    if (feedback) {
      feedback.style.display = "block";
      feedback.style.background = "#fef2f2";
      feedback.style.color = "#991b1b";
      feedback.textContent = `⚠️ Network error: ${err.message}`;
    }
  } finally {
    if (saveBtn) saveBtn.textContent = "Save Slack Configuration";
  }
}

/**
 * Test Microsoft Teams Connection.
 */
async function handleTestTeamsConnection() {
  const btn = document.getElementById("teams-test-conn-btn");
  const feedback = document.getElementById("teams-cfg-feedback");
  if (btn) btn.textContent = "Testing...";

  try {
    const resp = await fetch("/api/integrations/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ platform: "teams" }),
    });
    const result = await resp.json();
    if (feedback) {
      feedback.style.display = "block";
      if (result.success) {
        feedback.style.background = "#ecfdf5";
        feedback.style.color = "#065f46";
        feedback.style.border = "1px solid #a7f3d0";
        feedback.textContent = `✓ ${result.message}`;
      } else {
        feedback.style.background = "#fffbeb";
        feedback.style.color = "#92400e";
        feedback.style.border = "1px solid #fde68a";
        feedback.textContent = `⚠️ ${result.error || "Connection test failed."}`;
      }
    }
  } catch (err) {
    if (feedback) {
      feedback.style.display = "block";
      feedback.style.background = "#fef2f2";
      feedback.style.color = "#991b1b";
      feedback.textContent = `⚠️ Test request failed: ${err.message}`;
    }
  } finally {
    if (btn) btn.textContent = "Test Connection";
  }
}

/**
 * Test Slack Connection.
 */
async function handleTestSlackConnection() {
  const btn = document.getElementById("slack-test-conn-btn");
  const feedback = document.getElementById("slack-cfg-feedback");
  if (btn) btn.textContent = "Testing...";

  try {
    const resp = await fetch("/api/integrations/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ platform: "slack" }),
    });
    const result = await resp.json();
    if (feedback) {
      feedback.style.display = "block";
      if (result.success) {
        feedback.style.background = "#ecfdf5";
        feedback.style.color = "#065f46";
        feedback.style.border = "1px solid #a7f3d0";
        feedback.textContent = `✓ ${result.message}`;
      } else {
        feedback.style.background = "#fffbeb";
        feedback.style.color = "#92400e";
        feedback.style.border = "1px solid #fde68a";
        feedback.textContent = `⚠️ ${result.error || "Connection test failed."}`;
      }
    }
  } catch (err) {
    if (feedback) {
      feedback.style.display = "block";
      feedback.style.background = "#fef2f2";
      feedback.style.color = "#991b1b";
      feedback.textContent = `⚠️ Test request failed: ${err.message}`;
    }
  } finally {
    if (btn) btn.textContent = "Test Connection";
  }
}

/**
 * Query and render integration activities table with filters.
 */
async function fetchIntegrationActivities() {
  const tbody = document.getElementById("integrations-activity-tbody");
  if (!tbody) return;

  const platform = document.getElementById("activity-filter-platform")?.value || "all";
  const status = document.getElementById("activity-filter-status")?.value || "all";
  const search = document.getElementById("activity-search-input")?.value?.trim() || "";

  try {
    const params = new URLSearchParams({
      platform: platform,
      status: status,
      limit: "50",
      offset: "0",
    });
    if (search) params.set("search", search);

    const resp = await fetch(`/api/integrations/activity?${params.toString()}`);
    if (!resp.ok) return;

    const data = await resp.json();
    const activities = data.activities || [];

    tbody.innerHTML = "";

    if (activities.length === 0) {
      tbody.innerHTML = `
        <tr>
          <td colspan="8" style="padding: 24px; text-align: center; color: var(--text-muted);">
            No integration activities recorded matching current filters. When users mention @Felix in Slack or Microsoft Teams, their inquiries and analytical tools will appear here in real-time.
          </td>
        </tr>
      `;
      return;
    }

    activities.forEach((act) => {
      const tr = document.createElement("tr");

      // Platform badge
      let platformBadge = `<span class="badge-web">Web</span>`;
      if (act.platform === "slack") {
        platformBadge = `<span class="badge-slack"><svg width="12" height="12" viewBox="0 0 24 24" fill="currentColor"><path d="M6 10.5C6 9.67 6.67 9 7.5 9H9V10.5C9 11.33 8.33 12 7.5 12C6.67 12 6 11.33 6 10.5Z"/></svg> Slack</span>`;
      } else if (act.platform === "teams") {
        platformBadge = `<span class="badge-teams"><svg width="12" height="12" viewBox="0 0 24 24" fill="currentColor"><path d="M14.5 9.5C14.5 8.12 15.62 7 17 7C18.38 7 19.5 8.12 19.5 9.5Z"/></svg> Teams</span>`;
      }

      // Status badge
      const isOk = act.execution_status === "completed";
      const statusBadge = isOk
        ? `<span class="status-badge badge-active">Completed</span>`
        : `<span class="status-badge badge-error">Error</span>`;

      // Tools called
      const tools = act.tools_called || [];
      const toolsSummary = tools.length > 0
        ? tools.map((t) => `<code style="font-size: 0.72rem; padding: 2px 4px; background: #f1f5f9; border-radius: 3px;">${escapeHtml(t)}</code>`).join(" ")
        : `<span style="color: var(--text-muted); font-size: 0.75rem;">direct</span>`;

      const findingsText = act.findings_count > 0
        ? `<span style="color: #16a34a; font-weight: 600; font-size: 0.75rem; margin-left: 4px;">(${act.findings_count} findings)</span>`
        : "";

      tr.innerHTML = `
        <td style="padding: 10px; color: var(--text-muted); white-space: nowrap;">${escapeHtml(act.ts || "")}</td>
        <td style="padding: 10px;">${platformBadge}</td>
        <td style="padding: 10px; font-weight: 600;">${escapeHtml(act.user_name || act.user_id || "User")}</td>
        <td style="padding: 10px; font-family: monospace; font-size: 0.76rem; color: var(--text-secondary);">${escapeHtml(act.channel ? act.channel.slice(0, 24) : "-")}</td>
        <td style="padding: 10px; max-width: 280px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;" title="${escapeHtml(act.query || "")}">
          ${escapeHtml(act.query || "")}
        </td>
        <td style="padding: 10px;">${statusBadge}</td>
        <td style="padding: 10px; white-space: nowrap; color: var(--text-secondary);">${act.execution_duration_ms ? act.execution_duration_ms + "ms" : "-"}</td>
        <td style="padding: 10px;">${toolsSummary} ${findingsText}</td>
      `;

      tbody.appendChild(tr);
    });

  } catch (err) {
    console.debug("Error fetching integration activities:", err);
  }
}

/* =========================================================================
   Phase 6: Enterprise Security, Role-Based Access Control & Human Approval
   ========================================================================= */

function initRoleSwitcher() {
  const roleSelect = document.getElementById("user-role-selector");
  if (!roleSelect) return;

  roleSelect.addEventListener("change", () => {
    currentActiveRole = roleSelect.value;
    updateUIPermissions();
  });
  updateUIPermissions();
}

function updateUIPermissions() {
  const isAdm = currentActiveRole === "admin";
  const saveTeamsBtn = document.getElementById("teams-save-cfg-btn");
  const saveSlackBtn = document.getElementById("slack-save-cfg-btn");
  const teamsDisBtn = document.getElementById("teams-disconnect-btn");
  const slackDisBtn = document.getElementById("slack-disconnect-btn");

  if (!isAdm) {
    if (saveTeamsBtn) saveTeamsBtn.title = "Admin Role Required (Currently in Standard User mode)";
    if (saveSlackBtn) saveSlackBtn.title = "Admin Role Required (Currently in Standard User mode)";
    if (teamsDisBtn) teamsDisBtn.title = "Admin Role Required";
    if (slackDisBtn) slackDisBtn.title = "Admin Role Required";
  } else {
    if (saveTeamsBtn) saveTeamsBtn.title = "";
    if (saveSlackBtn) saveSlackBtn.title = "";
    if (teamsDisBtn) teamsDisBtn.title = "";
    if (slackDisBtn) slackDisBtn.title = "";
  }
}

function initActionApprovalFramework() {
  const refreshBtn = document.getElementById("refresh-proposals-btn");
  if (refreshBtn) {
    refreshBtn.addEventListener("click", () => fetchActionProposals());
  }
  fetchActionProposals();
}

async function fetchActionProposals() {
  const container = document.getElementById("action-proposals-list");
  if (!container) return;

  try {
    const resp = await fetch("/api/actions/proposals");
    if (!resp.ok) return;
    const data = await resp.json();
    const proposals = data.proposals || [];

    if (proposals.length === 0) {
      container.innerHTML = `
        <div style="padding: 16px; text-align: center; color: var(--text-muted); font-size: 0.85rem; border: 1px dashed var(--border-color); border-radius: var(--radius-sm);">
          No action proposals recorded yet. Run an investigation to generate actionable recommendations.
        </div>
      `;
      return;
    }

    container.innerHTML = "";
    proposals.forEach((prop) => {
      const card = document.createElement("div");
      card.className = "proposal-card";
      card.style.border = "1px solid var(--border-color)";
      card.style.borderRadius = "var(--radius-sm)";
      card.style.padding = "16px";
      card.style.background = "#ffffff";
      card.style.boxShadow = "var(--shadow-sm)";

      let statusBadge = "";
      if (prop.status === "PENDING_HUMAN_APPROVAL") {
        statusBadge = `<span class="integration-status-pill status-config-req"><span class="status-dot"></span> Pending Human Approval</span>`;
      } else if (prop.status === "APPROVED") {
        statusBadge = `<span class="integration-status-pill status-connected"><span class="status-dot"></span> Approved by Admin</span>`;
      } else {
        statusBadge = `<span class="integration-status-pill status-error"><span class="status-dot"></span> Rejected</span>`;
      }

      const isPending = prop.status === "PENDING_HUMAN_APPROVAL";

      card.innerHTML = `
        <div style="display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 8px; flex-wrap: wrap; gap: 8px;">
          <div>
            <div style="font-size: 0.72rem; color: var(--text-muted); text-transform: uppercase; font-weight: 700;">Action Proposal • ${escapeHtml(prop.proposal_id)}</div>
            <h4 style="font-size: 1rem; font-weight: 700; color: var(--text-primary); margin-top: 2px;">${escapeHtml(prop.title || "Remediation Action")}</h4>
          </div>
          <div>${statusBadge}</div>
        </div>

        <p style="font-size: 0.84rem; color: var(--text-secondary); margin-bottom: 10px;">
          <strong>Proposed Action:</strong> ${escapeHtml(prop.recommended_action || "")}
        </p>

        <div style="background: #f8fafc; border: 1px solid var(--border-color); border-radius: 4px; padding: 10px 12px; margin-bottom: 12px; font-size: 0.8rem; display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 8px;">
          <div><span style="color: var(--text-muted);">Expected Impact:</span> <strong style="color: #16a34a;">${escapeHtml(prop.expected_impact || "")}</strong></div>
          <div><span style="color: var(--text-muted);">Suggested Owner:</span> <strong>${escapeHtml(prop.suggested_owner || "Payments Engineering")}</strong></div>
          <div><span style="color: var(--text-muted);">Priority:</span> <strong>${escapeHtml(prop.priority || "P1")}</strong></div>
          <div><span style="color: var(--text-muted);">Created:</span> <strong>${escapeHtml(prop.created_at || "")}</strong></div>
        </div>

        <div style="background: #fffbeb; border: 1px solid #fde68a; border-radius: 4px; padding: 8px 12px; margin-bottom: 12px; font-size: 0.75rem; color: #92400e; display: flex; align-items: center; gap: 8px;">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="flex-shrink: 0;"><circle cx="12" cy="12" r="10"></circle><line x1="12" y1="8" x2="12" y2="12"></line><line x1="12" y1="16" x2="12.01" y2="16"></line></svg>
          <span><strong>Production Execution Locked:</strong> Felix cannot directly modify infrastructure. Review and approval by an Organisation Administrator is required.</span>
        </div>

        ${isPending ? `
          <div style="display: flex; justify-content: flex-end; gap: 8px; margin-top: 8px;">
            <button type="button" class="btn btn-sm btn-outline-danger btn-reject-proposal" data-id="${escapeHtml(prop.proposal_id)}">Reject Action</button>
            <button type="button" class="btn btn-sm btn-success btn-approve-proposal" data-id="${escapeHtml(prop.proposal_id)}" style="background: #16a34a; color: white; border: none; padding: 6px 14px; border-radius: 4px; font-weight: 600; cursor: pointer;">Approve Action</button>
          </div>
        ` : `
          <div style="font-size: 0.75rem; color: var(--text-secondary); text-align: right;">
            Reviewed by <strong>${escapeHtml(prop.reviewed_by || "Administrator")}</strong> at ${escapeHtml(prop.reviewed_at || "")}
          </div>
        `}
      `;

      container.appendChild(card);
    });

    // Attach approve/reject event listeners
    container.querySelectorAll(".btn-approve-proposal").forEach((btn) => {
      btn.addEventListener("click", () => reviewProposalAction(btn.getAttribute("data-id"), "approve"));
    });
    container.querySelectorAll(".btn-reject-proposal").forEach((btn) => {
      btn.addEventListener("click", () => reviewProposalAction(btn.getAttribute("data-id"), "reject"));
    });

  } catch (err) {
    console.debug("Error fetching action proposals:", err);
  }
}

async function reviewProposalAction(proposalId, decision) {
  try {
    const resp = await fetch(`/api/actions/proposals/${proposalId}/review`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-User-Role": currentActiveRole,
        "X-User-Id": currentActiveRole === "admin" ? "admin" : "standard_user",
      },
      body: JSON.stringify({ decision: decision }),
    });

    const data = await resp.json();
    if (!resp.ok) {
      alert(`⚠️ ${data.detail || "Action review failed."}`);
      return;
    }

    fetchActionProposals();
  } catch (err) {
    alert(`⚠️ Error: ${err.message}`);
  }
}

// ==========================================
// Dynamic Transit Metadata Loader & Phase 3-6 Controllers
// ==========================================

function reloadMdScorecard() {
  const iframe = document.getElementById("md-scorecard-iframe");
  const weekSelect = document.getElementById("md-scorecard-week-select");
  const openLink = document.getElementById("md-scorecard-open-link");
  const weekStart = weekSelect ? weekSelect.value : "";
  const query = weekStart ? `?week_start=${encodeURIComponent(weekStart)}` : "";
  if (openLink) {
    openLink.href = `/transit/scorecard${query}`;
  }
  if (iframe) {
    iframe.src = `/transit/scorecard${query}${query ? "&" : "?"}_=${Date.now()}`;
  }
}

async function initTransitMetadata() {
  try {
    const resp = await fetch("/api/transit/metadata");
    if (!resp.ok) return;
    const meta = await resp.json();
    if (!meta.ready) return;
    transitMetadataLoaded = true;

    // 1. Ops media & station filters
    const opsMediaSel = document.getElementById("ops-media-select");
    if (opsMediaSel && Array.isArray(meta.media_types) && meta.media_types.length) {
      const cur = opsMediaSel.value || "NCMC";
      opsMediaSel.innerHTML = [
        '<option value="ALL">All Media</option>',
        ...meta.media_types.map((m) => `<option value="${escapeHtml(m)}">${escapeHtml(m)}</option>`),
      ].join("");
      opsMediaSel.value = meta.media_types.includes(cur) ? cur : "ALL";
    }

    const opsStationSel = document.getElementById("ops-station-select");
    if (opsStationSel && Array.isArray(meta.stations)) {
      const cur = opsStationSel.value || "ALL";
      opsStationSel.innerHTML = [
        '<option value="ALL">All Stations</option>',
        ...meta.stations.map((s) => `<option value="${escapeHtml(s)}">${escapeHtml(s)}</option>`),
      ].join("");
      opsStationSel.value = meta.stations.includes(cur) ? cur : "ALL";
    }

    // 2. Station Desk dropdown + sample cards
    const stationSel = document.getElementById("station-select");
    if (stationSel && Array.isArray(meta.stations) && meta.stations.length) {
      const cur = stationSel.value;
      stationSel.innerHTML = meta.stations
        .map((s) => `<option value="${escapeHtml(s)}">${escapeHtml(s)}</option>`)
        .join("");
      if (meta.stations.includes(cur)) stationSel.value = cur;
    }

    const sampleWrap = document.getElementById("station-sample-cards");
    if (sampleWrap && Array.isArray(meta.sample_cards) && meta.sample_cards.length) {
      const cardsHtml = meta.sample_cards.map((c) => {
        const label = c.decline_code ? `${c.suffix} (${c.decline_code})` : `${c.suffix} (HEALTHY)`;
        return `<button type="button" class="chip-btn station-sample-chip" data-suffix="${escapeHtml(c.suffix)}" title="${escapeHtml(c.issuer_bank || "")} @ ${escapeHtml(c.station || "")}">${escapeHtml(label)}</button>`;
      }).join("");
      sampleWrap.innerHTML = `<span style="font-size: 0.76rem; color: var(--text-secondary); font-weight: 600;">Sample live cards:</span> ${cardsHtml}`;
      sampleWrap.querySelectorAll(".station-sample-chip").forEach((btn) => {
        btn.addEventListener("click", () => {
          const suf = btn.getAttribute("data-suffix");
          const inp = document.getElementById("station-card-input");
          const lookupBtn = document.getElementById("station-lookup-btn");
          if (inp && suf) {
            inp.value = suf;
            if (lookupBtn) lookupBtn.click();
          }
        });
      });
    }

    // 3. Assistant quick-check sample card chips
    const assistantChipsBar = document.getElementById("assistant-chips-bar");
    if (assistantChipsBar && Array.isArray(meta.sample_cards) && meta.sample_cards.length) {
      const existingDynamic = assistantChipsBar.querySelectorAll(".assistant-dynamic-chip");
      existingDynamic.forEach((el) => el.remove());
      meta.sample_cards.slice(0, 2).forEach((c) => {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "chip-btn assistant-chip assistant-dynamic-chip";
        const promptTxt = `Check card ${c.suffix}`;
        b.setAttribute("data-text", promptTxt);
        b.textContent = `Check ${c.suffix}`;
        b.addEventListener("click", () => {
          const input = document.getElementById("assistant-chat-input");
          const form = document.getElementById("assistant-chat-form");
          if (input && form) {
            input.value = promptTxt;
            form.dispatchEvent(new Event("submit", { cancelable: true, bubbles: true }));
          }
        });
        assistantChipsBar.appendChild(b);
      });
    }

    // 4. Banks dropdown
    const bankSel = document.getElementById("banks-select");
    if (bankSel && Array.isArray(meta.banks) && meta.banks.length) {
      const cur = bankSel.value;
      bankSel.innerHTML = meta.banks
        .map((b) => `<option value="${escapeHtml(b)}">${escapeHtml(b)}</option>`)
        .join("");
      bankSel.value = meta.banks.includes(cur) ? cur : meta.banks[0];
    }

    // 5. MD Scorecard week selector
    const weekSel = document.getElementById("md-scorecard-week-select");
    if (weekSel && Array.isArray(meta.weeks)) {
      const cur = weekSel.value;
      weekSel.innerHTML = [
        '<option value="">Full Loaded Period</option>',
        ...meta.weeks.map((w) => `<option value="${escapeHtml(w.week_start)}">${escapeHtml(w.label)}</option>`),
      ].join("");
      if (meta.weeks.some((w) => w.week_start === cur)) weekSel.value = cur;
    }
  } catch (err) {
    console.debug("Error loading transit metadata:", err);
  }
}

let opsGatesRows = [];
let opsSortCol = "decline_rate";
let opsSortAsc = false;
const opsDraftedTickets = {};

function initOpsDashboard() {
  const refreshBtn = document.getElementById("ops-refresh-btn");
  const mediaSel = document.getElementById("ops-media-select");
  const stationSel = document.getElementById("ops-station-select");
  if (refreshBtn) {
    refreshBtn.addEventListener("click", fetchOpsData);
  }
  if (mediaSel) {
    mediaSel.addEventListener("change", fetchOpsData);
  }
  if (stationSel) {
    stationSel.addEventListener("change", fetchOpsData);
  }

  document.querySelectorAll("#ops-gates-table .ops-sort-th").forEach((th) => {
    th.addEventListener("click", () => {
      const col = th.getAttribute("data-sort");
      if (!col) return;
      if (opsSortCol === col) {
        opsSortAsc = !opsSortAsc;
      } else {
        opsSortCol = col;
        opsSortAsc = ["gate_id", "station", "gate_vendor", "gate_firmware"].includes(col);
      }
      renderOpsGatesTable();
    });
  });

  fetchOpsData();
}

async function fetchOpsData() {
  const mediaSel = document.getElementById("ops-media-select");
  const stationSel = document.getElementById("ops-station-select");
  const media = mediaSel ? mediaSel.value : "NCMC";
  const station = stationSel ? stationSel.value : "ALL";
  const qs = `media=${encodeURIComponent(media)}&station=${encodeURIComponent(station)}`;

  try {
    const [gatesResp, fwResp, trendResp, anomResp] = await Promise.all([
      fetch(`/api/ops/gates?${qs}`),
      fetch(`/api/ops/firmware?${qs}`),
      fetch(`/api/ops/trend?${qs}`),
      fetch("/api/ops/anomalies"),
    ]);

    const gatesData = await gatesResp.json();
    const fwData = await fwResp.json();
    const trendData = await trendResp.json();
    const anomData = await anomResp.json();

    const summary = gatesData.summary || {};
    const anomalies = anomData.anomalies || [];

    const succEl = document.getElementById("ops-kpi-ncmc-success");
    const declEl = document.getElementById("ops-kpi-ncmc-decline");
    const otherEl = document.getElementById("ops-kpi-other-decline");
    const alertsEl = document.getElementById("ops-kpi-open-alerts");
    const ncmcTapsEl = document.getElementById("ops-kpi-ncmc-taps");
    const ncmcDeclEl = document.getElementById("ops-kpi-ncmc-declines");
    const otherTapsEl = document.getElementById("ops-kpi-other-taps");
    const threshEl = document.getElementById("ops-fleet-2x-threshold");
    const fwTitleEl = document.getElementById("ops-firmware-chart-title");

    if (succEl) succEl.textContent = summary.media_success_rate !== undefined ? `${summary.media_success_rate}%` : "--";
    if (declEl) declEl.textContent = summary.media_decline_rate !== undefined ? `${summary.media_decline_rate}%` : "--";
    if (otherEl) otherEl.textContent = summary.other_media_decline_rate !== undefined ? `${summary.other_media_decline_rate}%` : "--";
    if (alertsEl) alertsEl.textContent = String(anomalies.length);
    if (ncmcTapsEl && summary.media_taps !== undefined) ncmcTapsEl.textContent = `${summary.media_taps} ${summary.media || "NCMC"} taps`;
    if (ncmcDeclEl && summary.media_declines !== undefined) ncmcDeclEl.textContent = `${summary.media_declines} declined`;
    if (otherTapsEl && summary.other_media_taps !== undefined) otherTapsEl.textContent = `${summary.other_media_taps} non-${summary.media || "NCMC"} taps`;
    if (threshEl && gatesData.fleet_threshold_2x !== undefined) threshEl.textContent = String(gatesData.fleet_threshold_2x);
    if (fwTitleEl) {
      const stLabel = station !== "ALL" ? ` @ ${station}` : "";
      fwTitleEl.textContent = `${media === "ALL" ? "All Media" : media} Decline Rate by Firmware${stLabel}`;
    }

    opsGatesRows = gatesData.gates || [];
    renderOpsGatesTable();
    renderOpsFirmwareChart(fwData.firmware || []);
    renderOpsTrendChart(trendData);
    renderOpsAlerts(anomalies);
  } catch (err) {
    console.debug("Error loading Ops data:", err);
  }
}

function renderOpsTrendChart(trendData) {
  const canvas = document.getElementById("ops-trend-chart");
  const summaryEl = document.getElementById("ops-trend-summary");
  if (summaryEl && trendData && trendData.ready) {
    const pk = trendData.peak || {};
    const off = trendData.off_peak || {};
    summaryEl.innerHTML = `Peak (07-10, 17-20): <strong>${pk.decline_rate ?? 0}%</strong> (${pk.declines ?? 0}/${pk.taps ?? 0}) &bull; Off-peak: <strong>${off.decline_rate ?? 0}%</strong> (${off.declines ?? 0}/${off.taps ?? 0})`;
  }
  if (!canvas || typeof Chart === "undefined") return;
  if (chartOpsTrend) {
    chartOpsTrend.destroy();
    chartOpsTrend = null;
  }
  const hourly = (trendData && trendData.hourly) || [];
  chartOpsTrend = new Chart(canvas.getContext("2d"), {
    type: "bar",
    data: {
      labels: hourly.map((h) => h.label),
      datasets: [{
        label: "Decline Rate (%)",
        data: hourly.map((h) => h.decline_rate),
        backgroundColor: hourly.map((h) => (h.period === "peak" ? "#dc2626" : "#3b82f6")),
        borderRadius: 4,
      }],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      scales: {
        y: { beginAtZero: true, ticks: { callback: (v) => `${v}%` } },
      },
    },
  });
}

function renderOpsGatesTable() {
  const tbody = document.getElementById("ops-gates-tbody");
  if (!tbody) return;

  if (!opsGatesRows.length) {
    tbody.innerHTML = '<tr><td colspan="10" style="padding: 16px; text-align: center; color: var(--text-muted);">No NCMC gate transactions loaded.</td></tr>';
    return;
  }

  const sorted = [...opsGatesRows].sort((a, b) => {
    let va;
    let vb;
    if (["READ_TIMEOUT", "SVC_NOT_CREATED", "INSUFF_OFFLINE_BAL"].includes(opsSortCol)) {
      va = (a.decline_code_rates && a.decline_code_rates[opsSortCol]) || 0;
      vb = (b.decline_code_rates && b.decline_code_rates[opsSortCol]) || 0;
    } else {
      va = a[opsSortCol];
      vb = b[opsSortCol];
    }
    if (typeof va === "number" && typeof vb === "number") {
      return opsSortAsc ? va - vb : vb - va;
    }
    return opsSortAsc
      ? String(va || "").localeCompare(String(vb || ""))
      : String(vb || "").localeCompare(String(va || ""));
  });

  tbody.innerHTML = sorted.map((g) => {
    const rates = g.decline_code_rates || {};
    const redStyle = g.above_2x_fleet
      ? "background: #fee2e2; color: #991b1b; font-weight: 700;"
      : "font-weight: 600;";
    return `
      <tr style="border-bottom: 1px solid var(--border-color);">
        <td style="padding: 8px; font-weight: 600;">${escapeHtml(g.gate_id)}</td>
        <td style="padding: 8px;">${escapeHtml(g.station)}</td>
        <td style="padding: 8px;">${escapeHtml(g.gate_vendor)}</td>
        <td style="padding: 8px;"><code>${escapeHtml(g.gate_firmware)}</code></td>
        <td style="padding: 8px;">${g.taps}</td>
        <td style="padding: 8px;">${g.declines}</td>
        <td style="padding: 8px; ${redStyle}">${g.decline_rate}%</td>
        <td style="padding: 8px;">${rates.READ_TIMEOUT || 0}%</td>
        <td style="padding: 8px;">${rates.SVC_NOT_CREATED || 0}%</td>
        <td style="padding: 8px;">${rates.INSUFF_OFFLINE_BAL || 0}%</td>
      </tr>
    `;
  }).join("");
}

function renderOpsFirmwareChart(firmwareList) {
  const canvas = document.getElementById("ops-firmware-chart");
  if (!canvas || typeof Chart === "undefined") return;

  if (chartOpsFirmware) {
    chartOpsFirmware.destroy();
    chartOpsFirmware = null;
  }

  const labels = firmwareList.map((f) => `${f.gate_firmware} (${f.gate_vendor || ""})`);
  const totalRates = firmwareList.map((f) => f.decline_rate);
  const timeoutRates = firmwareList.map((f) => (f.decline_code_rates && f.decline_code_rates.READ_TIMEOUT) || 0);

  chartOpsFirmware = new Chart(canvas.getContext("2d"), {
    type: "bar",
    data: {
      labels: labels,
      datasets: [
        {
          label: "Total NCMC Decline Rate (%)",
          data: totalRates,
          backgroundColor: "#3b82f6",
          borderRadius: 4,
        },
        {
          label: "READ_TIMEOUT Rate (%)",
          data: timeoutRates,
          backgroundColor: "#dc2626",
          borderRadius: 4,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      scales: {
        y: {
          beginAtZero: true,
          ticks: { callback: (v) => `${v}%` },
        },
      },
    },
  });
}

function renderOpsAlerts(anomalies) {
  const listEl = document.getElementById("ops-alerts-list");
  if (!listEl) return;

  if (!anomalies.length) {
    listEl.innerHTML = '<div style="padding: 12px; color: var(--text-muted); font-size: 0.85rem;">No active anomalies above 3x threshold.</div>';
    return;
  }

  listEl.innerHTML = anomalies.map((a) => {
    const isHigh = a.severity === "high";
    const sevBg = isHigh ? "#fee2e2" : "#fef3c7";
    const sevFg = isHigh ? "#991b1b" : "#92400e";
    const drafted = opsDraftedTickets[a.id];

    const draftBox = drafted ? `
      <div style="margin-top: 10px; padding: 10px; border-radius: 6px; background: #f8fafc; border: 1px solid #cbd5e1; font-size: 0.78rem;">
        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px; flex-wrap: wrap; gap: 4px;">
          <strong>Proposal: <code>${escapeHtml(drafted.proposal.proposal_id)}</code></strong>
          <span style="background: #fef3c7; color: #92400e; padding: 2px 6px; border-radius: 4px; font-weight: 600;">
            ${escapeHtml(drafted.proposal.status)} (execution_locked: ${drafted.proposal.execution_locked})
          </span>
        </div>
        <div style="color: var(--text-primary); line-height: 1.45;">${escapeHtml(drafted.defect_description)}</div>
      </div>
    ` : "";

    return `
      <div style="padding: 12px; border: 1px solid var(--border-color); border-radius: 8px; background: #fff;">
        <div style="display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; flex-wrap: wrap;">
          <div>
            <span style="display: inline-block; padding: 2px 7px; border-radius: 4px; font-size: 0.7rem; font-weight: 700; text-transform: uppercase; background: ${sevBg}; color: ${sevFg}; margin-right: 6px;">
              ${escapeHtml(a.severity)}
            </span>
            <strong style="font-size: 0.86rem;">${escapeHtml(a.cohort)}</strong>
            <code style="margin-left: 4px; font-size: 0.78rem;">${escapeHtml(a.decline_code)}</code>
          </div>
          <button type="button" class="btn btn-xs btn-outline-primary ops-draft-ticket-btn" data-anomaly-id="${escapeHtml(a.id)}">
            Draft vendor ticket
          </button>
        </div>
        <div style="margin-top: 6px; font-size: 0.78rem; color: var(--text-secondary);">
          Cohort: <strong>${a.cohort_rate}%</strong> (${a.declines}/${a.taps} taps) vs Fleet: <strong>${a.fleet_rate}%</strong> (${a.ratio}x) &bull; Owner: <strong>${escapeHtml(a.owner)}</strong>
        </div>
        ${draftBox}
      </div>
    `;
  }).join("");

  listEl.querySelectorAll(".ops-draft-ticket-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const id = btn.getAttribute("data-anomaly-id");
      if (!id) return;
      btn.disabled = true;
      btn.textContent = "Drafting...";
      try {
        const resp = await fetch(`/api/ops/anomalies/${encodeURIComponent(id)}/ticket`, { method: "POST" });
        const data = await resp.json();
        if (resp.ok && data.success) {
          opsDraftedTickets[id] = data;
          renderOpsAlerts(anomalies);
          fetchActionProposals();
        } else {
          alert(data.detail || "Failed to draft vendor ticket.");
          btn.disabled = false;
          btn.textContent = "Draft vendor ticket";
        }
      } catch (err) {
        alert(`Error drafting ticket: ${err.message}`);
        btn.disabled = false;
        btn.textContent = "Draft vendor ticket";
      }
    });
  });
}

// ==========================================
// Phase 4: Station Staff Desk & Commuter Assistant
// ==========================================

function _ownerBadgeColors(owner) {
  const o = (owner || "").toLowerCase();
  if (o.includes("afc")) return { bg: "#fee2e2", fg: "#991b1b" };
  if (o.includes("issuer")) return { bg: "#fef3c7", fg: "#92400e" };
  return { bg: "#e0f2fe", fg: "#075985" };
}

function initStationDesk() {
  const cardInput = document.getElementById("station-card-input");
  const lookupBtn = document.getElementById("station-lookup-btn");
  const stationSelect = document.getElementById("station-select");
  const msgEl = document.getElementById("station-lookup-message");
  const resultCard = document.getElementById("station-result-card");
  const copyBtn = document.getElementById("station-copy-script-btn");
  const problemInput = document.getElementById("station-problem-input");
  const classifyBtn = document.getElementById("station-classify-btn");
  const classifyResultEl = document.getElementById("station-classify-result");

  let currentStationData = null;

  async function lookupCard(suffixOverride) {
    const raw = (suffixOverride || (cardInput ? cardInput.value : "") || "").trim();
    if (!raw) {
      if (msgEl) msgEl.textContent = "Enter the last 4 characters of an NCMC card.";
      return;
    }
    if (msgEl) msgEl.textContent = "Looking up card...";
    try {
      const resp = await fetch(`/api/station/card/${encodeURIComponent(raw)}`);
      const data = await resp.json();

      if (!data.found) {
        if (resultCard) resultCard.style.display = "none";
        if (msgEl) msgEl.innerHTML = `<span style="color: #dc2626;">${escapeHtml(data.error || "Card not found.")}</span>`;
        return;
      }

      if (data.multiple_matches) {
        if (resultCard) resultCard.style.display = "none";
        if (msgEl) {
          msgEl.innerHTML = `Multiple matching cards: ${(data.matches || [])
            .map((m) => `<button type="button" class="btn btn-xs btn-outline-primary station-pick-ref" data-ref="${escapeHtml(m)}" style="margin-right: 6px;">${escapeHtml(m)}</button>`)
            .join("")}`;
          msgEl.querySelectorAll(".station-pick-ref").forEach((b) => {
            b.addEventListener("click", () => {
              if (cardInput) cardInput.value = b.getAttribute("data-ref");
              lookupCard(b.getAttribute("data-ref"));
            });
          });
        }
        return;
      }

      currentStationData = data;
      if (msgEl) msgEl.textContent = "";
      if (resultCard) resultCard.style.display = "block";

      const refEl = document.getElementById("station-card-ref");
      const bankEl = document.getElementById("station-issuer-bank");
      const flagsEl = document.getElementById("station-flags-label");
      const verdictEl = document.getElementById("station-verdict");
      const ownerBadge = document.getElementById("station-owner-badge");
      const scriptEnEl = document.getElementById("station-script-en");
      const scriptHiEl = document.getElementById("station-script-hi");
      const actionsListEl = document.getElementById("station-actions-list");
      const actionStatusEl = document.getElementById("station-action-status");
      const contactBoxEl = document.getElementById("station-contact-box");
      const tapsBody = document.getElementById("station-taps-tbody");

      if (refEl) refEl.textContent = data.card_ref || "--";
      if (bankEl) bankEl.textContent = data.issuer_bank || "Unknown";
      const fl = data.flags || {};
      if (flagsEl) {
        const balStr = data.latest_balance_inr !== null && data.latest_balance_inr !== undefined ? `, chip_bal=₹${data.latest_balance_inr}` : "";
        const fareStr = data.latest_fare_inr !== null && data.latest_fare_inr !== undefined ? `, fare=₹${data.latest_fare_inr}` : "";
        flagsEl.textContent = `first_transit_tap=${fl.first_transit_tap ?? "NULL"}, online_topup_pending=${fl.online_topup_pending ?? "NULL"}${balStr}${fareStr}`;
      }
      if (verdictEl) verdictEl.textContent = data.verdict || "--";

      if (ownerBadge) {
        const colors = _ownerBadgeColors(data.owner);
        ownerBadge.style.background = colors.bg;
        ownerBadge.style.color = colors.fg;
        ownerBadge.textContent = `Owner: ${data.owner || "SMRC"}`;
      }

      const script = data.commuter_script || {};
      if (scriptEnEl) scriptEnEl.textContent = `EN: ${script.en || ""}`;
      if (scriptHiEl) scriptHiEl.textContent = `HI: ${script.hi || ""}`;
      if (actionStatusEl) actionStatusEl.textContent = "";

      const contact = data.escalation_contact || {};
      if (contactBoxEl) {
        contactBoxEl.innerHTML = `
          <div><strong>${escapeHtml(contact.name || "SMRC Support")}</strong> (${escapeHtml(contact.role || "")})</div>
          <div>Phone: <code>${escapeHtml(contact.phone || "N/A")}</code></div>
          <div>SLA: <strong>${contact.sla_hours ?? "--"} hours</strong></div>
        `;
      }

      if (tapsBody) {
        tapsBody.innerHTML = (data.taps || []).map((t) => {
          const resStyle = t.result === "DECLINED" ? "color: #dc2626; font-weight: 700;" : "color: #16a34a; font-weight: 600;";
          return `
            <tr style="border-bottom: 1px solid var(--border-color);">
              <td style="padding: 7px 8px;">${escapeHtml(t.time)}</td>
              <td style="padding: 7px 8px;">${escapeHtml(t.station)}</td>
              <td style="padding: 7px 8px;">${escapeHtml(t.gate)}</td>
              <td style="padding: 7px 8px;"><code>${escapeHtml(t.firmware)}</code></td>
              <td style="padding: 7px 8px; ${resStyle}">${escapeHtml(t.result)}</td>
              <td style="padding: 7px 8px;"><code>${escapeHtml(t.decline_code || "-")}</code></td>
            </tr>
          `;
        }).join("");
      }

      if (actionsListEl) {
        const actions = data.allowed_actions || [];
        if (!actions.length) {
          actionsListEl.innerHTML = '<span style="font-size: 0.82rem; color: var(--text-muted);">No remedial action needed.</span>';
        } else {
          actionsListEl.innerHTML = actions
            .map((a) => `<button type="button" class="btn btn-sm btn-primary station-action-btn" data-action="${escapeHtml(a.action_type)}">${escapeHtml(a.label)}</button>`)
            .join("");

          actionsListEl.querySelectorAll(".station-action-btn").forEach((btn) => {
            btn.addEventListener("click", async () => {
              const actionType = btn.getAttribute("data-action");
              btn.disabled = true;
              try {
                const actResp = await fetch("/api/station/action", {
                  method: "POST",
                  headers: { "Content-Type": "application/json" },
                  body: JSON.stringify({
                    card_suffix: data.card_ref || data.card_suffix,
                    action_type: actionType,
                    station: stationSelect ? stationSelect.value : "Sagar Central",
                    gate_id: data.latest_gate || "Counter",
                    staff_id: "station_staff_01",
                  }),
                });
                const actData = await actResp.json();
                if (actResp.ok && actData.success) {
                  if (actionStatusEl) {
                    actionStatusEl.innerHTML = `<span style="color: #047857; font-weight: 700;">Queued for approval</span> &bull; Proposal ID: <code>${escapeHtml(actData.proposal_id)}</code> (<code>${escapeHtml(actData.status)}</code>, execution_locked: ${actData.execution_locked})`;
                  }
                  fetchActionProposals();
                } else {
                  if (actionStatusEl) actionStatusEl.textContent = actData.detail || "Action queueing failed.";
                }
              } catch (err) {
                if (actionStatusEl) actionStatusEl.textContent = `Error: ${err.message}`;
              } finally {
                btn.disabled = false;
              }
            });
          });
        }
      }
    } catch (err) {
      if (msgEl) msgEl.textContent = `Lookup error: ${err.message}`;
    }
  }

  if (lookupBtn) {
    lookupBtn.addEventListener("click", () => lookupCard());
  }
  if (cardInput) {
    cardInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        lookupCard();
      }
    });
  }
  if (copyBtn) {
    copyBtn.addEventListener("click", async () => {
      if (!currentStationData || !currentStationData.commuter_script) return;
      const full = `${currentStationData.commuter_script.en}\n\n${currentStationData.commuter_script.hi}`;
      try {
        await navigator.clipboard.writeText(full);
        copyBtn.textContent = "Copied ✓";
        setTimeout(() => { copyBtn.textContent = "Copy Script"; }, 1500);
      } catch (e) {
        copyBtn.textContent = "Copy failed";
      }
    });
  }

  if (classifyBtn && problemInput) {
    classifyBtn.addEventListener("click", async () => {
      const txt = problemInput.value.trim();
      if (!txt) return;
      classifyBtn.disabled = true;
      try {
        const resp = await fetch("/api/station/classify", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text: txt }),
        });
        const data = await resp.json();
        if (classifyResultEl) {
          classifyResultEl.innerHTML = resp.ok
            ? `Likely Code: <code>${escapeHtml(data.decline_code)}</code> — ${escapeHtml(data.reason)}`
            : `<span style="color: #dc2626;">${escapeHtml(data.detail || "Classification failed")}</span>`;
        }
      } catch (err) {
        if (classifyResultEl) classifyResultEl.textContent = `Error: ${err.message}`;
      } finally {
        classifyBtn.disabled = false;
      }
    });
  }
}

function initCommuterAssistant() {
  const form = document.getElementById("assistant-chat-form");
  const input = document.getElementById("assistant-chat-input");
  const stream = document.getElementById("assistant-chat-stream");
  const sendBtn = document.getElementById("assistant-send-btn");
  const resetBtn = document.getElementById("assistant-reset-btn");
  let sessionId = `commuter_${Date.now().toString(36)}`;

  function formatAssistantReply(text) {
    return escapeHtml(text)
      .replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
      .replace(/\n/g, "<br>");
  }

  function appendBubble(role, text, meta) {
    if (!stream) return;
    const bubble = document.createElement("div");
    const isUser = role === "user";
    bubble.style.cssText = isUser
      ? "align-self: flex-end; max-width: 85%; background: #dcf8c6; color: #0f172a; padding: 9px 12px; border-radius: 10px; box-shadow: 0 1px 1px rgba(0,0,0,0.08); font-size: 0.86rem;"
      : "align-self: flex-start; max-width: 85%; background: #ffffff; color: #0f172a; padding: 9px 12px; border-radius: 10px; box-shadow: 0 1px 1px rgba(0,0,0,0.08); font-size: 0.86rem; line-height: 1.45;";
    let html = isUser ? escapeHtml(text) : formatAssistantReply(text);
    if (!isUser && meta && (meta.provider_used || (meta.tools_used && meta.tools_used.length))) {
      const toolsStr = meta.tools_used && meta.tools_used.length ? ` • tools: ${meta.tools_used.join(", ")}` : "";
      html += `<div style="margin-top: 5px; font-size: 0.68rem; color: #64748b;">via ${escapeHtml(meta.provider_used || "assistant")}${escapeHtml(toolsStr)}</div>`;
    }
    bubble.innerHTML = html;
    stream.appendChild(bubble);
    stream.scrollTop = stream.scrollHeight;
  }

  if (resetBtn) {
    resetBtn.addEventListener("click", async () => {
      try {
        await fetch(`/api/assistant/session/${encodeURIComponent(sessionId)}`, { method: "DELETE" });
      } catch (e) {}
      sessionId = `commuter_${Date.now().toString(36)}`;
      if (stream) {
        stream.innerHTML = `
          <div style="align-self: flex-start; max-width: 85%; background: #ffffff; color: #0f172a; padding: 9px 12px; border-radius: 10px; box-shadow: 0 1px 1px rgba(0,0,0,0.08); font-size: 0.86rem;">
            Namaste! Share your NCMC gate issue or the last 4 characters of your card (e.g. <code>C055</code>), and I will help right away.
          </div>
        `;
      }
      if (input) input.focus();
    });
  }

  document.querySelectorAll(".assistant-chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      const txt = chip.getAttribute("data-text");
      if (input && txt && form) {
        input.value = txt;
        form.dispatchEvent(new Event("submit", { cancelable: true, bubbles: true }));
      }
    });
  });

  if (form && input) {
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const text = input.value.trim();
      if (!text) return;

      appendBubble("user", text);
      input.value = "";
      if (sendBtn) sendBtn.disabled = true;

      try {
        const resp = await fetch("/api/assistant/message", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ session_id: sessionId, text: text }),
        });
        const data = await resp.json();
        appendBubble(
          "assistant",
          resp.ok ? (data.reply || "Done.") : (data.detail || "Unable to respond."),
          resp.ok ? data : null
        );
      } catch (err) {
        appendBubble("assistant", `Error: ${err.message}`);
      } finally {
        if (sendBtn) sendBtn.disabled = false;
      }
    });
  }
}

// ==========================================
// Phase 5: Banks Scorecard & Complaints Routing
// ==========================================

function _themeChipHtml(theme) {
  const t = theme || "unclassified";
  const labels = {
    top_up_not_reflected: "Top-up not reflected / low balance",
    first_use_not_activated: "First use / wallet not activated",
    card_not_read: "Card not read / slow reader / retaps",
    qr_or_token: "QR / app issues",
    staff_awareness: "Staff / info / signage / helpline",
    refund_or_double_deduction: "Fare deduction / refund",
    non_gate_feature_request: "Non-gate / feature request",
    positive_feedback: "Positive feedback",
    other: "Other / general",
    unclassified: "Unclassified",
  };
  const palette = {
    top_up_not_reflected: { bg: "#fef3c7", fg: "#92400e" },
    first_use_not_activated: { bg: "#fee2e2", fg: "#991b1b" },
    card_not_read: { bg: "#fce7f3", fg: "#9d174d" },
    refund_or_double_deduction: { bg: "#ede9fe", fg: "#5b21b6" },
    staff_awareness: { bg: "#e0f2fe", fg: "#075985" },
    qr_or_token: { bg: "#dcfce7", fg: "#166534" },
    non_gate_feature_request: { bg: "#f1f5f9", fg: "#334155" },
    positive_feedback: { bg: "#d1fae5", fg: "#065f46" },
    other: { bg: "#f1f5f9", fg: "#475569" },
    unclassified: { bg: "#f1f5f9", fg: "#64748b" },
  };
  const c = palette[t] || palette.other;
  const label = labels[t] || t;
  return `<span style="display: inline-block; padding: 2px 7px; border-radius: 999px; font-size: 0.72rem; font-weight: 700; background: ${c.bg}; color: ${c.fg};">${escapeHtml(label)}</span>`;
}

function initBanksAndComplaints() {
  const bankSelect = document.getElementById("banks-select");
  const subScorecardBtn = document.getElementById("banks-subtab-scorecard");
  const subComplaintsBtn = document.getElementById("banks-subtab-complaints");
  const viewScorecard = document.getElementById("banks-view-scorecard");
  const viewComplaints = document.getElementById("banks-view-complaints");
  const classifyBtn = document.getElementById("complaints-classify-btn");
  const themeFilter = document.getElementById("complaints-filter-theme");
  const ownerFilter = document.getElementById("complaints-filter-owner");

  function setSubView(mode) {
    const isComp = mode === "complaints";
    if (viewScorecard) viewScorecard.style.display = isComp ? "none" : "block";
    if (viewComplaints) viewComplaints.style.display = isComp ? "block" : "none";
    if (subScorecardBtn && subComplaintsBtn) {
      subScorecardBtn.className = isComp ? "btn btn-sm btn-outline-secondary" : "btn btn-sm btn-primary";
      subScorecardBtn.style.background = isComp ? "transparent" : "";
      subComplaintsBtn.className = isComp ? "btn btn-sm btn-primary" : "btn btn-sm btn-outline-secondary";
      subComplaintsBtn.style.background = isComp ? "" : "transparent";
    }
    if (isComp) {
      fetchComplaintsList();
    } else {
      fetchBankScorecard();
    }
  }

  if (subScorecardBtn) subScorecardBtn.addEventListener("click", () => setSubView("scorecard"));
  if (subComplaintsBtn) subComplaintsBtn.addEventListener("click", () => setSubView("complaints"));
  if (bankSelect) bankSelect.addEventListener("change", fetchBankScorecard);
  if (themeFilter) themeFilter.addEventListener("change", fetchComplaintsList);
  if (ownerFilter) ownerFilter.addEventListener("change", fetchComplaintsList);

  if (classifyBtn) {
    classifyBtn.addEventListener("click", async () => {
      classifyBtn.disabled = true;
      classifyBtn.textContent = "Classifying...";
      try {
        const resp = await fetch("/api/complaints/classify", { method: "POST" });
        const data = await resp.json();
        const statusEl = document.getElementById("complaints-sanity-status");
        if (statusEl && resp.ok) {
          const flagged = (data.sanity_check || []).filter((s) => s.flagged_over_50pct).map((s) => s.theme);
          statusEl.textContent = `Classified ${data.classified_count} rows via ${data.method_used}. Total: ${data.total_complaints}.` +
            (flagged.length ? ` Flagged (>50% drift): ${flagged.join(", ")}` : " All themes within 50% of baseline.");
        }
        await fetchComplaintsList();
        await fetchBankScorecard();
      } catch (err) {
        alert(`Classification error: ${err.message}`);
      } finally {
        classifyBtn.disabled = false;
        classifyBtn.textContent = "Classify";
      }
    });
  }
}

async function fetchBankScorecard() {
  const bankSelect = document.getElementById("banks-select");
  const bank = bankSelect ? bankSelect.value : "Godavari Bank";
  try {
    const [scResp, compResp, declinesResp] = await Promise.all([
      fetch(`/api/issuer/${encodeURIComponent(bank)}/scorecard`),
      fetch(`/api/complaints?bank=${encodeURIComponent(bank)}`),
      fetch(`/api/issuer/${encodeURIComponent(bank)}/declines`),
    ]);
    if (!scResp.ok) return;
    const sc = await scResp.json();
    const bench = sc.benchmark_all_banks || {};

    const kpiSuccess = document.getElementById("bank-kpi-success");
    const benchSuccess = document.getElementById("bank-bench-success");
    const kpiFirst = document.getElementById("bank-kpi-first-tap");
    const benchFirst = document.getElementById("bank-bench-first-tap");
    const kpiSvc = document.getElementById("bank-kpi-svc");
    const benchSvc = document.getElementById("bank-bench-svc");
    const kpiTopup = document.getElementById("bank-kpi-topup");
    const benchTopup = document.getElementById("bank-bench-topup");
    const chartTitle = document.getElementById("bank-chart-title");

    if (kpiSuccess) kpiSuccess.textContent = `${sc.success_rate}%`;
    if (benchSuccess) benchSuccess.textContent = `All-bank avg: ${bench.success_rate}% (${sc.taps} taps)`;
    if (kpiFirst) kpiFirst.textContent = `${sc.first_tap_success_rate}%`;
    if (benchFirst) benchFirst.textContent = `All-bank avg: ${bench.first_tap_success_rate}% (${sc.first_tap_count} first taps)`;
    if (kpiSvc) kpiSvc.textContent = `${sc.first_tap_svc_not_created_rate}%`;
    if (benchSvc) benchSvc.textContent = `All-bank avg: ${bench.first_tap_svc_not_created_rate}%`;
    if (kpiTopup) kpiTopup.textContent = `${sc.topup_pending_declines} (${sc.topup_pending_decline_rate}%)`;
    if (benchTopup) benchTopup.textContent = `All-bank avg rate: ${bench.topup_pending_decline_rate}%`;
    if (chartTitle) chartTitle.textContent = `${sc.bank} — NCMC Decline Codes`;

    const canvas = document.getElementById("bank-decline-codes-chart");
    if (canvas && typeof Chart !== "undefined") {
      if (chartBankCodes) {
        chartBankCodes.destroy();
        chartBankCodes = null;
      }
      const codes = sc.top_decline_codes || [];
      chartBankCodes = new Chart(canvas.getContext("2d"), {
        type: "bar",
        data: {
          labels: codes.map((c) => c.code),
          datasets: [{
            label: "Decline Count",
            data: codes.map((c) => c.count),
            backgroundColor: "#2563eb",
            borderRadius: 4,
          }],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          scales: { y: { beginAtZero: true } },
        },
      });
    }

    const compBody = document.getElementById("bank-complaints-tbody");
    if (compBody && compResp.ok) {
      const cData = await compResp.json();
      const rows = cData.complaints || [];
      compBody.innerHTML = rows.length
        ? rows.map((r) => `
            <tr style="border-bottom: 1px solid var(--border-color);">
              <td style="padding: 7px 8px;"><code>${escapeHtml(r.complaint_id)}</code></td>
              <td style="padding: 7px 8px;">${_themeChipHtml(r.theme)}</td>
              <td style="padding: 7px 8px;">${escapeHtml(r.channel)}</td>
              <td style="padding: 7px 8px;">${escapeHtml(r.text)}</td>
            </tr>
          `).join("")
        : '<tr><td colspan="4" style="padding: 12px; color: var(--text-muted);">No complaints naming this bank yet (run Classify in Complaints view).</td></tr>';
    }

    const declinesBody = document.getElementById("bank-declines-tbody");
    const declinesCountEl = document.getElementById("bank-declines-count");
    const declinesTitleEl = document.getElementById("bank-declines-title");
    if (declinesTitleEl) declinesTitleEl.textContent = `${sc.bank} — Recent Declined NCMC Taps (Tokenized Feed)`;
    if (declinesBody && declinesResp.ok) {
      const dData = await declinesResp.json();
      const feed = dData.declines || [];
      if (declinesCountEl) declinesCountEl.textContent = `${dData.count ?? feed.length} declined taps`;
      declinesBody.innerHTML = feed.length
        ? feed.slice(0, 25).map((d) => `
            <tr style="border-bottom: 1px solid var(--border-color);">
              <td style="padding: 7px 8px;">${escapeHtml(d.ts || "")}</td>
              <td style="padding: 7px 8px;">${escapeHtml(d.station || "")}</td>
              <td style="padding: 7px 8px;"><code>${escapeHtml(d.gate_id || "")}</code></td>
              <td style="padding: 7px 8px;"><code>${escapeHtml(d.card_token || "-")}</code></td>
              <td style="padding: 7px 8px;"><code style="color: #dc2626; font-weight: 700;">${escapeHtml(d.code || "")}</code></td>
              <td style="padding: 7px 8px;">${escapeHtml(d.plain_reason || "")}</td>
            </tr>
          `).join("")
        : '<tr><td colspan="6" style="padding: 12px; color: var(--text-muted);">No declined NCMC taps for this bank.</td></tr>';
    }
  } catch (err) {
    console.debug("Error loading bank scorecard:", err);
  }
}

async function fetchComplaintsList() {
  const themeFilter = document.getElementById("complaints-filter-theme");
  const ownerFilter = document.getElementById("complaints-filter-owner");
  const selectedTheme = themeFilter ? themeFilter.value : "";
  const selectedOwner = ownerFilter ? ownerFilter.value : "";
  const params = new URLSearchParams();
  if (selectedTheme) params.set("theme", selectedTheme);
  if (selectedOwner) params.set("owner", selectedOwner);
  const qs = params.toString();
  const url = qs ? `/api/complaints?${qs}` : "/api/complaints";
  try {
    const resp = await fetch(url);
    if (!resp.ok) return;
    const data = await resp.json();

    const totalEl = document.getElementById("complaints-total-count");
    if (totalEl) {
      const counts = data.theme_counts || {};
      const totalAll = Object.values(counts).reduce((acc, v) => acc + Number(v || 0), 0);
      totalEl.textContent = String(totalAll || data.count || 0);
    }

    const chipsEl = document.getElementById("complaints-theme-chips");
    if (chipsEl) {
      const counts = data.theme_counts || {};
      chipsEl.innerHTML = Object.entries(counts)
        .map(([th, cnt]) => `${_themeChipHtml(th)} <span style="font-size: 0.76rem; font-weight: 700; margin-right: 8px;">${cnt}</span>`)
        .join("");
    }

    const tbody = document.getElementById("complaints-all-tbody");
    if (tbody) {
      const rows = data.complaints || [];
      tbody.innerHTML = rows.map((r) => `
        <tr style="border-bottom: 1px solid var(--border-color);">
          <td style="padding: 7px 8px;"><code>${escapeHtml(r.complaint_id)}</code></td>
          <td style="padding: 7px 8px;">${escapeHtml(r.date || "")}</td>
          <td style="padding: 7px 8px;">${escapeHtml(r.channel || "")}</td>
          <td style="padding: 7px 8px;">${_themeChipHtml(r.theme)}</td>
          <td style="padding: 7px 8px;">${escapeHtml(r.owner || "Unrouted")}</td>
          <td style="padding: 7px 8px;">${escapeHtml(r.station || "-")}</td>
          <td style="padding: 7px 8px;">${escapeHtml(r.issuer_bank || "-")}</td>
          <td style="padding: 7px 8px;">${escapeHtml(r.text || "")}</td>
        </tr>
      `).join("");
    }
  } catch (err) {
    console.debug("Error loading complaints list:", err);
  }
}


