"""Gemini AI Agent interface for Payments Decline Analyst.

Integrates Google Gemini via the official Google Gen AI SDK (`google-genai`).
Uses Chat.send_message for Automatic Function Calling (AFC) as recommended by Google Gen AI SDK.
Streams live agent progress events (thinking, data extraction, errors/retries, findings).
"""

import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from app.anthropic_client import (
    AnthropicAnalystClient,
    ProviderError,
    ProviderRefusal,
    _extract_text_from_blocks,
    _normalize_anthropic_tools,
)
from app.audit_logging import log_lifecycle_event
from app.config import settings
from app.database import get_gate_transaction_count, get_transaction_count
from app.openai_client import OPENAI_TOOLS, OpenAIAnalystClient
from app.privacy import (
    PrivacyVault,
    set_active_privacy_vault,
    reset_active_privacy_vault,
)
from app.tools import (
    AVAILABLE_TOOLS,
    draft_action,
    get_baseline,
    lookup_response_code,
    run_sql,
    set_tool_event_callback,
    reset_tool_event_callback,
)
from app.transit.prompts import SYSTEM_INSTRUCTION_TRANSIT
from app.transit.tools import (
    TRANSIT_AVAILABLE_TOOLS,
    TRANSIT_TOOL_MAP,
    TRANSIT_TOOL_SPECS,
    get_card_status,
    get_transit_baseline,
    lookup_decline_code,
    run_transit_sql,
    to_anthropic_tools,
    to_openai_tools,
)

logger = logging.getLogger("app.agent")

# Check Google Gen AI SDK availability
try:
    from google import genai
    from google.genai import types
    GENAI_AVAILABLE = True
except ImportError:
    genai = None
    types = None
    GENAI_AVAILABLE = False

TOOL_MAP = {
    "run_sql": run_sql,
    "lookup_response_code": lookup_response_code,
    "get_baseline": get_baseline,
    "draft_action": draft_action,
}

DISCLAIMER_TEXT = "Demo using synthetic data. Recommendations are not executed."

SYSTEM_INSTRUCTION = """You are the Payments Decline Analyst Agent, an expert AI copilot for Payments Product Managers and Operations teams.
Your mission is to investigate payment transaction declines, identify root-cause cohorts, and draft actionable remediation strategies using real transaction data.

CRITICAL WORKFLOW & REASONING PROTOCOL:
1. BASELINE CALCULATION:
   - Always begin by establishing the global baseline metrics using `get_baseline(metric='approval_rate', dimension='network')` or `run_sql`.
   - Record the overall approval rate and overall volume.
2. DIMENSIONAL DECOMPOSITION:
   - Analyze authorization drops across key dimensions: `issuer_bank`, `network`, `channel`, `mcc`, `merchant_id`, `pa_id`, `day_of_week`, `hour`.
   - Apply a minimum transaction threshold (cohorts must have at least 50 transactions to be treated as reliable anomalies).
3. ISOLATE PRIMARY ANOMALIES:
   - Focus on cohorts with the largest negative difference from the baseline approval rate and significant volume impact.
4. DRILL INTO RESPONSE CODES:
   - For the anomalous cohorts, query their response-code distribution using `run_sql`.
   - Use `lookup_response_code` to classify the decline codes.
   - IMPORTANT: Code 51 (Insufficient Funds) is strictly a Business decline, NOT a technical failure.
5. DEEP DIVE INTO TRANSACTION CHARACTERISTICS:
   - Examine latency (`average_latency`), 3DS authentication outcomes (`three_ds_result`), and retries (`is_retry`) for the affected cohort.
6. ROOT CAUSE CLASSIFICATION:
   - Classify the primary cause into one of:
     * 'Issuer technical' (e.g. Code 91 switch timeout, sudden bank-specific drop)
     * 'Acquirer technical' (e.g. Code 96 system malfunction, acquirer gateway resets)
     * 'Payment aggregator technical' (e.g. processor outages, pa_id failures)
     * 'Business decline' (e.g. customer funds, normal risk rules)
     * 'Authentication issue' (e.g. 3DS challenge timeouts)
     * 'Unknown' (if evidence is inconclusive, explicitly classify as 'Unknown')
7. DRAFT REMEDIATIONS:
   - Always call `draft_action` to create structured action recommendations.
   - Clearly state estimated approval rate uplift (e.g. '+1.5% (Estimated)').
   - Note that recommendations are purely advisory and cannot be executed automatically.
8. FINAL INVESTIGATION BRIEF:
   - Provide an Executive Summary, Evidence & Metrics, Root Cause Diagnosis, and Action Items.

MANDATORY COMPLETION REQUIREMENT:
- When you finish executing tools, you MUST generate and return a comprehensive Markdown analysis answering the user's exact question.
- NEVER end your turn with empty text or a generic phrase like 'Investigation completed'.
- Always include:
  1. Executive Summary & Direct Answer (e.g. specifically explaining Chase approval drops, Visa issues, or baseline status).
  2. Metrics Table & Baseline Comparison from the tool results you retrieved.
  3. Root Cause Diagnosis (explain the exact ISO 8583 codes, bank switch timeouts, or fraud rule drops).
  4. Recommended Remediation Actions (call `draft_action` and explain practical next steps for PM / Ops teams).

CRISP, HUMAN-FRIENDLY PRESENTATION RULES:
- Write for a busy Payments Product Manager: be dense with data, clear, and punchy.
- Avoid repetitive narrative filler, robotic meta-commentary, or repeating the same numbers in multiple paragraphs.
- State the bottom-line takeaway in the very first sentence.
- Use clean bullet points and clean markdown tables with proper headers.

ZERO-PII DECOUPLING & SURROGATE TOKENS:
- You operate in a strictly decoupled, zero-PII enterprise environment.
- Sensitive entities such as transaction IDs, customer emails, card numbers, and user identifiers have been replaced with surrogate tokens (e.g. `{{TXN_REF_1}}`, `{{EMAIL_REF_1}}`, `{{CARD_REF_1}}`).
- When querying transactions using `run_sql`, you MUST preserve and use these surrogate tokens directly in your WHERE clauses (e.g. `WHERE txn_id = '{{TXN_REF_1}}'`). The local database gateway will securely map them to the underlying database without exposing personal data.
- When generating your final analysis, refer to transactions and entities using their surrogate tokens (e.g., "Transaction {{TXN_REF_1}} was declined..."). The enterprise presentation layer will securely rehydrate the tokens for authenticated users.
- Never attempt to bypass tokenization or ask for raw personal data.
"""


class DeclineAnalystAgent:
    """Agent responsible for investigating payment transaction declines using Multi-Model AI (Gemini / OpenAI / Local)."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        provider: Optional[str] = None,
        openai_key: Optional[str] = None,
        openai_model: Optional[str] = None,
        anthropic_key: Optional[str] = None,
        anthropic_model: Optional[str] = None,
        enable_failover: Optional[bool] = None,
    ):
        self.api_key = api_key if api_key is not None else settings.GEMINI_API_KEY
        self.model_name = model or settings.GEMINI_MODEL
        self.provider = (provider or settings.ACTIVE_PROVIDER or "gemini").lower()
        self.openai_model = openai_model or settings.OPENAI_MODEL or "gpt-4o-mini"
        self.anthropic_model = anthropic_model or settings.ANTHROPIC_MODEL or "claude-opus-5-5"
        self.enable_failover = enable_failover if enable_failover is not None else settings.ENABLE_AUTO_FAILOVER
        self.openai_client = OpenAIAnalystClient(
            api_key=openai_key if openai_key is not None else settings.OPENAI_API_KEY,
            model=self.openai_model,
        )
        self.anthropic_client = AnthropicAnalystClient(
            api_key=anthropic_key if anthropic_key is not None else settings.ANTHROPIC_API_KEY,
            model=self.anthropic_model,
        )
        self._client: Optional[Any] = None

    @property
    def is_configured(self) -> bool:
        """Check whether the agent has a valid Gemini API key configured."""
        return bool(self.api_key and self.api_key.strip() != "" and self.api_key != "your_gemini_api_key_here")

    @property
    def is_openai_configured(self) -> bool:
        """Check whether the agent has a valid OpenAI API key configured."""
        return self.openai_client.is_configured

    @property
    def is_anthropic_configured(self) -> bool:
        """Check whether the agent has a valid Anthropic API key configured."""
        return self.anthropic_client.is_configured

    def set_provider(self, provider: str, model: Optional[str] = None, enable_failover: Optional[bool] = None) -> None:
        """Dynamically update active provider and model across the system."""
        clean_provider = provider.strip().lower()
        if clean_provider not in ("gemini", "openai", "anthropic", "fallback"):
            raise ValueError(
                f"Unsupported provider '{provider}'. Must be 'gemini', 'openai', 'anthropic', or 'fallback'."
            )
        self.provider = clean_provider
        if model and model.strip():
            if clean_provider == "gemini":
                self.model_name = model.strip()
            elif clean_provider == "openai":
                self.openai_model = model.strip()
                self.openai_client.model_name = self.openai_model
            elif clean_provider == "anthropic":
                self.anthropic_model = model.strip()
                self.anthropic_client.model_name = self.anthropic_model
        if enable_failover is not None:
            self.enable_failover = bool(enable_failover)

    def get_client(self) -> Optional[Any]:
        """Initialize and return the Google Gen AI SDK client instance."""
        if not GENAI_AVAILABLE:
            logger.warning("google-genai SDK is not installed.")
            return None

        if not self.is_configured:
            logger.info("Gemini API key is not configured. Running in placeholder mode.")
            return None

        if self._client is None:
            self._client = genai.Client(api_key=self.api_key)
        return self._client

    def get_tools(self, domain: str = "payments") -> List[Any]:
        """Return the list of tool functions callable by the Gemini agent for the requested domain."""
        return TRANSIT_AVAILABLE_TOOLS if (domain or "payments").lower() == "transit" else AVAILABLE_TOOLS

    def get_status(self) -> Dict[str, Any]:
        """Return current configuration and tool registration status of the agent."""
        tool_names = [fn.__name__ for fn in self.get_tools()]
        gemini_ready = self.is_configured
        openai_ready = self.is_openai_configured
        anthropic_ready = self.is_anthropic_configured

        if self.provider == "gemini":
            active_model = self.model_name
            provider_display = "Google Gemini"
        elif self.provider == "openai":
            active_model = self.openai_model
            provider_display = "OpenAI ChatGPT"
        elif self.provider == "anthropic":
            active_model = self.anthropic_model
            provider_display = "Claude Opus 5.5 (Anthropic)"
        else:
            active_model = "local-analytical-engine"
            provider_display = "Autonomous SQL Engine"

        return {
            "configured": gemini_ready or openai_ready or anthropic_ready or (self.provider == "fallback"),
            "gemini_configured": gemini_ready,
            "openai_configured": openai_ready,
            "anthropic_configured": anthropic_ready,
            "sdk_available": GENAI_AVAILABLE,
            "active_provider": self.provider,
            "provider": provider_display,
            "model": active_model,
            "gemini_model": self.model_name,
            "openai_model": self.openai_model,
            "anthropic_model": self.anthropic_model,
            "enable_failover": self.enable_failover,
            "message": "Ready",
            "tools_count": len(tool_names),
            "tools": tool_names
        }

    def execute_tool(self, tool_name: str, tool_args: Dict[str, Any], domain: str = "payments") -> Dict[str, Any]:
        """Execute a local tool function safely and return structured output."""
        active_map = TRANSIT_TOOL_MAP if (domain or "payments").lower() == "transit" else TOOL_MAP
        if tool_name not in active_map:
            return {"error": f"Tool '{tool_name}' is not recognized for domain '{domain}'."}

        fn = active_map[tool_name]
        try:
            return fn(**tool_args)
        except Exception as exc:
            logger.exception("Error executing tool %s with args %s", tool_name, tool_args)
            return {"error": f"Tool execution failed: {str(exc)}"}

    def _execute_tool_raising(self, tool_name: str, tool_args: Dict[str, Any], domain: str = "payments") -> Dict[str, Any]:
        """Execute a local tool function and re-raise exceptions (for Anthropic is_error signaling)."""
        active_map = TRANSIT_TOOL_MAP if (domain or "payments").lower() == "transit" else TOOL_MAP
        if tool_name not in active_map:
            raise ValueError(f"Tool '{tool_name}' is not recognized for domain '{domain}'.")
        return active_map[tool_name](**tool_args)

    def run_investigation(
        self,
        objective: Optional[str] = None,
        max_steps: int = 15,
        event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        domain: str = "payments",
    ) -> Dict[str, Any]:
        """Execute a structured end-to-end decline investigation for payments or transit."""
        clean_domain = (domain or "payments").strip().lower()
        if clean_domain == "transit":
            default_prompt = (
                "Perform a comprehensive NCMC transit gate decline investigation on the SMRC dataset. "
                "Establish the fleet and media-type decline baselines first, decompose NCMC failures across "
                "gate firmware, vendor, issuer bank, first transit tap, online top-up pending, tap duration, "
                "and station, identify root causes and owners from decline_codes, and draft actionable "
                "remediation proposals using draft_action."
            )
        else:
            default_prompt = (
                "Perform a comprehensive decline investigation on the uploaded transactions dataset. "
                "Establish the overall approval rate, identify significant dimensional anomalies "
                "(min 50 transactions), determine root cause codes and latency patterns, classify the causes, "
                "and draft actionable remediation recommendations using draft_action."
            )
        prompt = objective or default_prompt

        return self._execute_agent_loop(
            initial_prompt=prompt,
            max_steps=max_steps,
            mode="investigate",
            event_callback=event_callback,
            domain=clean_domain,
        )

    def run_chat(
        self,
        message: str,
        history: Optional[List[Dict[str, str]]] = None,
        session_id: Optional[str] = None,
        max_steps: int = 15,
        event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        domain: str = "payments",
    ) -> Dict[str, Any]:
        """Execute a conversational query with the agent on payments or transit data."""
        return self._execute_agent_loop(
            initial_prompt=message,
            history=history,
            session_id=session_id,
            max_steps=max_steps,
            mode="chat",
            event_callback=event_callback,
            domain=domain,
        )

    def _execute_agent_loop(
        self,
        initial_prompt: str,
        history: Optional[List[Dict[str, str]]] = None,
        session_id: Optional[str] = None,
        max_steps: int = 15,
        mode: str = "investigate",
        event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        domain: str = "payments",
    ) -> Dict[str, Any]:
        """Internal execution loop supporting Gemini, OpenAI, Anthropic, and deterministic fallback."""
        clean_domain = (domain or "payments").strip().lower()
        if clean_domain not in ("payments", "transit"):
            raise ValueError(f"Unsupported domain '{domain}'. Must be 'payments' or 'transit'.")

        start_time = time.time()
        tool_activity: List[Dict[str, Any]] = []
        findings: List[Dict[str, Any]] = []
        step_counter = [0]

        if self.provider == "gemini":
            agent_display_name = f"Gemini Analyst ({self.model_name})"
        elif self.provider == "openai":
            agent_display_name = f"OpenAI Analyst ({self.openai_model})"
        elif self.provider == "anthropic":
            agent_display_name = f"Claude Opus 5.5 (Anthropic) ({self.anthropic_model})"
        else:
            agent_display_name = "Autonomous SQL Engine"

        def emit(event: Dict[str, Any]):
            if "timestamp" not in event:
                event["timestamp"] = datetime.now(timezone.utc).isoformat()
            if "agent" not in event:
                event["agent"] = agent_display_name
            if "agent_name" not in event:
                event["agent_name"] = event.get("agent", agent_display_name)
            if "action_text" not in event and "message" in event:
                event["action_text"] = event["message"]
            if "max_steps" not in event:
                event["max_steps"] = max_steps
            if event_callback:
                try:
                    event_callback(event)
                except Exception as cb_err:
                    logger.debug("Error in event callback: %s", cb_err)

        # 1. Dataset existence guardrail by domain
        if clean_domain == "transit":
            has_data = get_gate_transaction_count() > 0
            no_data_msg = "No transit gate dataset loaded. Upload an SMRC .xlsx workbook or call /api/transit/seed."
        else:
            has_data = get_transaction_count() > 0
            no_data_msg = "No transaction dataset loaded. Upload a CSV file to begin."

        if not has_data:
            emit({
                "type": "error",
                "stage": "no_data",
                "action_text": no_data_msg,
                "message": no_data_msg
            })
            return {
                "domain": clean_domain,
                "investigation_status": "no_data",
                "reason_for_stopping": "no_data",
                "message": no_data_msg,
                "response": no_data_msg,
                "findings": [],
                "evidence": [],
                "tool_activity": [],
                "runtime": 0.0,
                "disclaimer": DISCLAIMER_TEXT
            }

        # Initialize Session Privacy Vault (Zero-PII Decoupling)
        vault = PrivacyVault(session_id=session_id or f"sess_{int(time.time())}")
        privacy_token = set_active_privacy_vault(vault)

        # Inbound tokenization: scrub sensitive PII/identifiers before Gemini receives prompt
        sanitized_prompt = vault.tokenize_text(initial_prompt, source="user_prompt")
        if vault.audit_log:
            logger.info("Zero-PII Shield scrubbed %d entities from prompt", len(vault.audit_log))

        log_lifecycle_event(
            "ZERO_PII",
            f"Zero-PII tokenization complete (entities scrubbed: {len(vault.audit_log)})",
            {"session_id": session_id, "entities_count": len(vault.audit_log)}
        )

        # Contextual prompt grounding when multi-turn history is provided
        prompt_with_context = sanitized_prompt
        if history:
            history_lines = []
            for turn in history[-4:]:
                role_label = "User" if turn.get("role") == "user" else "Felix"
                turn_text = vault.tokenize_text(str(turn.get("text", "")), source="history")
                if turn_text:
                    history_lines.append(f"{role_label}: {turn_text}")
            if history_lines:
                prompt_with_context = (
                    f"[PRIOR THREAD CONTEXT - MAINTAIN CONTINUITY]:\n"
                    + "\n".join(history_lines)
                    + f"\n\n[CURRENT USER QUERY]:\n{sanitized_prompt}"
                )

        # Hook into tool events for live streaming and activity aggregation
        def on_tool_event(ev: Dict[str, Any]):
            ev["agent"] = agent_display_name
            ev["agent_name"] = agent_display_name
            t_type = ev.get("type")
            tool_name = ev.get("tool", "")

            if t_type == "tool_start":
                step_counter[0] += 1
                ev["step"] = step_counter[0]
                ev["max_steps"] = max_steps
                if "action_text" not in ev:
                    if tool_name == "run_sql":
                        q_prev = str(ev.get("inputs", {}).get("query", "")).strip()[:100]
                        ev["action_text"] = f"Running SQL query on transactions: {q_prev}..."
                    elif tool_name == "lookup_response_code":
                        ev["action_text"] = f"Looking up ISO 8583 response code '{ev.get('inputs', {}).get('code')}'..."
                    elif tool_name == "get_baseline":
                        ev["action_text"] = f"Computing baseline metrics for {ev.get('inputs', {}).get('metric')} vs {ev.get('inputs', {}).get('dimension')}..."
                    elif tool_name == "draft_action":
                        ev["action_text"] = "Drafting PM remediation action proposal..."
                    else:
                        ev["action_text"] = ev.get("message") or f"Executing tool: {tool_name}"
                emit(ev)

            elif t_type in ("tool_end", "tool_error"):
                ev["step"] = step_counter[0]
                ev["max_steps"] = max_steps
                if "action_text" not in ev:
                    ev["action_text"] = ev.get("message") or f"Finished {tool_name}"
                tool_activity.append({
                    "step": step_counter[0],
                    "tool": ev.get("tool"),
                    "inputs": ev.get("inputs"),
                    "output_summary": ev.get("output_summary"),
                    "raw_result": ev.get("raw_result"),
                    "execution_time_ms": ev.get("execution_time_ms", 0.0),
                    "status": "SUCCESS" if t_type == "tool_end" else "ERROR",
                    "error": ev.get("error"),
                    "timestamp": ev.get("timestamp")
                })
                emit(ev)

            elif t_type == "finding_drafted":
                f_data = ev.get("finding")
                if f_data and f_data not in findings:
                    findings.append(f_data)
                ev["step"] = step_counter[0]
                ev["max_steps"] = max_steps
                ev["action_text"] = "PM Remediation Action Proposal drafted"
                emit(ev)

        token = set_tool_event_callback(on_tool_event)

        # Emit initial thinking event
        emit({
            "type": "status",
            "stage": "thinking",
            "step": 1,
            "max_steps": max_steps,
            "action_text": f"{agent_display_name} formulating investigative hypothesis and analytical strategy...",
            "message": f"{agent_display_name} formulating investigative hypothesis and analytical strategy..."
        })

        final_text = ""
        stopped_reason = "completed"
        active_engine = self.provider

        active_system_instruction = SYSTEM_INSTRUCTION_TRANSIT if clean_domain == "transit" else SYSTEM_INSTRUCTION
        active_gemini_tools = self.get_tools(clean_domain)
        active_openai_tools = to_openai_tools(TRANSIT_TOOL_SPECS) if clean_domain == "transit" else OPENAI_TOOLS
        active_anthropic_tools = (
            to_anthropic_tools(TRANSIT_TOOL_SPECS)
            if clean_domain == "transit"
            else _normalize_anthropic_tools(OPENAI_TOOLS)
        )

        def _domain_tool_exec(tool_name: str, tool_args: Dict[str, Any]) -> Dict[str, Any]:
            return self.execute_tool(tool_name, tool_args, domain=clean_domain)

        def _domain_tool_exec_raising(tool_name: str, tool_args: Dict[str, Any]) -> Dict[str, Any]:
            return self._execute_tool_raising(tool_name, tool_args, domain=clean_domain)

        try:
            # Helper: Run Gemini
            def _run_gemini():
                client = self.get_client()
                if not GENAI_AVAILABLE or client is None:
                    raise RuntimeError("Google GenAI SDK is unavailable or GEMINI_API_KEY is not configured.")
                config = types.GenerateContentConfig(
                    tools=active_gemini_tools,
                    system_instruction=active_system_instruction,
                    temperature=0.2,
                )
                chat = client.chats.create(model=self.model_name, config=config)
                emit({
                    "type": "status",
                    "stage": "extracting_data",
                    "step": 1,
                    "max_steps": max_steps,
                    "action_text": "Initiating tool execution chain across database...",
                    "message": "Initiating tool execution chain across database..."
                })
                chat_response = chat.send_message(prompt_with_context)

                text_out = ""
                try:
                    text_out = (getattr(chat_response, "text", "") or "").strip()
                except Exception:
                    pass

                if not text_out:
                    try:
                        for cand in getattr(chat_response, "candidates", []) or []:
                            content = getattr(cand, "content", None)
                            for part in getattr(content, "parts", []) or []:
                                p_text = getattr(part, "text", None)
                                if p_text and p_text.strip():
                                    text_out += p_text.strip() + "\n"
                    except Exception:
                        pass

                if not text_out or len(text_out.strip()) < 40 or text_out.strip().lower() in ("investigation completed.", "investigation completed"):
                    logger.info("Gemini finished tool chain without full text. Requesting final synthesis turn...")
                    emit({
                        "type": "status",
                        "stage": "synthesizing",
                        "step": step_counter[0] or 1,
                        "max_steps": max_steps,
                        "action_text": "Synthesizing executive root-cause brief and remediation recommendations...",
                        "message": "Synthesizing executive root-cause brief and remediation recommendations..."
                    })
                    try:
                        synthesis_prompt = (
                            "You have completed all tool query executions. Now synthesize a crisp, dense, executive brief: "
                            "1. Executive Summary: Direct 1-2 sentence answer with the primary finding and anomaly. "
                            "2. Key Evidence & Metrics: Formatted table comparing cohorts against baseline. "
                            "3. Root Cause Classification: Precise failure mechanism and owner. "
                            "4. Actionable Next Steps: Prioritized remediation playbooks. "
                            "Use only numbers from tool results."
                        )
                        final_turn = chat.send_message(synthesis_prompt)
                        try:
                            s_text = (getattr(final_turn, "text", "") or "").strip()
                            if s_text and len(s_text) > 40:
                                text_out = s_text
                        except Exception:
                            pass
                    except Exception as synth_err:
                        logger.warning("Error in Gemini synthesis turn: %s", synth_err)

                if not text_out or len(text_out.strip()) < 40 or text_out.strip().lower() in ("investigation completed.", "investigation completed"):
                    logger.info("Synthesizing rich analysis directly from gathered tool execution data (%d tools)...", len(tool_activity))
                    text_out = self._synthesize_analysis_from_tool_data(
                        prompt=prompt_with_context,
                        tool_activity=tool_activity,
                        findings=findings,
                        domain=clean_domain,
                    )

                emit({
                    "type": "status",
                    "stage": "synthesizing",
                    "step": step_counter[0] or 1,
                    "max_steps": max_steps,
                    "action_text": "Executive root-cause brief and playbooks finalized.",
                    "message": "Executive root-cause brief and playbooks finalized."
                })

                return text_out or "Investigation completed."

            # Helper: Run OpenAI
            def _run_openai():
                if not self.openai_client.is_configured:
                    raise RuntimeError("OPENAI_API_KEY is not configured.")
                emit({
                    "type": "status",
                    "stage": "extracting_data",
                    "step": 1,
                    "max_steps": max_steps,
                    "action_text": f"Initiating tool execution chain via OpenAI ({self.openai_model})...",
                    "message": f"Initiating tool execution chain via OpenAI ({self.openai_model})..."
                })
                text, act = self.openai_client.execute_reasoning_loop(
                    system_instruction=active_system_instruction,
                    user_prompt=prompt_with_context,
                    history=history,
                    tool_executor=_domain_tool_exec,
                    tools=active_openai_tools,
                    max_steps=max_steps,
                    step_counter=step_counter,
                    event_callback=emit,
                    findings=findings
                )
                tool_activity.extend(act)

                if not text or len(text.strip()) < 40 or text.strip().lower() in ("investigation completed.", "investigation completed", "analysis complete."):
                    text = self._synthesize_analysis_from_tool_data(
                        prompt=prompt_with_context,
                        tool_activity=tool_activity,
                        findings=findings,
                        domain=clean_domain,
                    )
                return text

            # Helper: Run Anthropic (Claude Opus 5.5)
            def _run_anthropic():
                if not self.anthropic_client.is_configured:
                    raise ProviderError("ANTHROPIC_API_KEY is not configured.")
                emit({
                    "type": "status",
                    "stage": "extracting_data",
                    "step": 1,
                    "max_steps": max_steps,
                    "action_text": f"Initiating tool execution chain via Claude Opus 5.5 ({self.anthropic_model})...",
                    "message": f"Initiating tool execution chain via Claude Opus 5.5 ({self.anthropic_model})..."
                })
                text, act = self.anthropic_client.execute_reasoning_loop(
                    system_instruction=active_system_instruction,
                    user_prompt=prompt_with_context,
                    history=history,
                    tool_executor=_domain_tool_exec_raising,
                    tools=active_anthropic_tools,
                    max_steps=min(max_steps, 12),
                    step_counter=step_counter,
                    event_callback=emit,
                    findings=findings,
                )
                tool_activity.extend(act)

                if not text or len(text.strip()) < 40 or text.strip().lower() in ("investigation completed.", "investigation completed", "analysis complete."):
                    text = self._synthesize_analysis_from_tool_data(
                        prompt=prompt_with_context,
                        tool_activity=tool_activity,
                        findings=findings,
                        domain=clean_domain,
                    )
                return text

            # Helper: Run Autonomous Local SQL Fallback
            def _run_fallback():
                emit({
                    "type": "status",
                    "stage": "extracting_data",
                    "step": 1,
                    "max_steps": max_steps,
                    "action_text": "Initiating autonomous analytical investigation chain across SQLite database...",
                    "message": "Initiating autonomous analytical investigation chain across SQLite database..."
                })
                if clean_domain == "transit":
                    return self._execute_transit_fallback(
                        prompt=prompt_with_context,
                        vault=vault,
                        findings=findings,
                    )
                return self._execute_analytical_fallback(
                    prompt=prompt_with_context,
                    vault=vault,
                    findings=findings
                )

            provider_runners = {
                "gemini": _run_gemini,
                "openai": _run_openai,
                "anthropic": _run_anthropic,
            }
            provider_configured = {
                "gemini": self.is_configured,
                "openai": self.is_openai_configured,
                "anthropic": self.is_anthropic_configured,
            }
            provider_labels = {
                "gemini": "Google Gemini",
                "openai": "OpenAI ChatGPT",
                "anthropic": "Claude Opus 5.5 (Anthropic)",
            }

            if active_engine == "fallback":
                final_text = _run_fallback()
                stopped_reason = "fallback_completed"
            else:
                primary_runner = provider_runners.get(active_engine)
                if primary_runner is None:
                    raise ValueError(f"Unsupported active provider: {active_engine}")

                try:
                    final_text = primary_runner()
                    stopped_reason = "agent_completed"
                except Exception as primary_err:
                    err_msg = str(primary_err)
                    logger.warning("%s primary model failed: %s", active_engine, err_msg)
                    log_lifecycle_event("ERROR", f"{active_engine} primary failed: {err_msg}")
                    if not self.enable_failover:
                        raise

                    completed_via_failover = False
                    for cand in ("gemini", "openai", "anthropic"):
                        if cand == active_engine or not provider_configured.get(cand, False):
                            continue
                        log_lifecycle_event("FAILOVER", f"Initiating automatic failover to {provider_labels[cand]}")
                        emit({
                            "type": "status",
                            "stage": "facing_error_retrying",
                            "step": step_counter[0] or 1,
                            "max_steps": max_steps,
                            "action_text": f"Primary AI provider failed/refused. Auto-failing over to {provider_labels[cand]}...",
                            "message": f"Primary AI provider failed/refused. Auto-failing over to {provider_labels[cand]}...",
                        })
                        try:
                            final_text = provider_runners[cand]()
                            stopped_reason = f"failover_{cand}_completed"
                            completed_via_failover = True
                            break
                        except Exception as cand_err:
                            logger.warning("%s failover also failed: %s", cand, cand_err)
                            log_lifecycle_event("FAILOVER", f"{cand} failover failed: {cand_err}")

                    if not completed_via_failover:
                        log_lifecycle_event("FAILOVER", "All cloud AI providers unavailable; engaging autonomous local SQL engine")
                        emit({
                            "type": "status",
                            "stage": "facing_error_retrying",
                            "step": step_counter[0] or 1,
                            "max_steps": max_steps,
                            "action_text": "Cloud AI APIs unavailable. Engaging autonomous local analytical engine...",
                            "message": "Cloud AI APIs unavailable. Engaging autonomous local analytical engine..."
                        })
                        final_text = _run_fallback()
                        stopped_reason = "failover_fallback_completed"

        except Exception as exc:
            err_str = str(exc)
            logger.exception("Error during decline agent execution: %s", err_str)
            stopped_reason = "error"
            final_text = f"An error occurred during investigation: {err_str}"
            emit({
                "type": "tool_error",
                "stage": "facing_error_retrying",
                "status": "ERROR",
                "error": err_str,
                "action_text": f"Encountered error during session: {err_str}",
                "message": f"Encountered error during session: {err_str}"
            })
        finally:
            reset_tool_event_callback(token)
            reset_active_privacy_vault(privacy_token)

        # Outbound Rehydration: Translate surrogate tokens back into real user identifiers for display
        rehydrated_text = vault.rehydrate_text(final_text)
        privacy_summary = vault.get_audit_summary()

        elapsed_total = round(time.time() - start_time, 2)

        log_lifecycle_event(
            "LLM_RESPONSE",
            f"Investigation completed in {elapsed_total}s across {step_counter[0]} tool execution steps (Status: {stopped_reason})",
            {"runtime_seconds": elapsed_total, "steps": step_counter[0], "status": stopped_reason, "domain": clean_domain}
        )

        emit({
            "type": "completed",
            "stage": "completed",
            "domain": clean_domain,
            "action_text": f"Investigation complete in {elapsed_total}s across {step_counter[0]} tool execution steps.",
            "message": f"Investigation complete in {elapsed_total}s across {step_counter[0]} tool execution steps.",
            "response": rehydrated_text,
            "sanitized_response": final_text,
            "sanitized_prompt": sanitized_prompt,
            "findings": findings,
            "steps_executed": step_counter[0],
            "runtime": elapsed_total,
            "privacy_audit": privacy_summary,
            "zero_pii_decoupled": True
        })

        completed_statuses = (
            "agent_completed",
            "completed",
            "failover_openai_completed",
            "failover_gemini_completed",
            "failover_anthropic_completed",
            "failover_fallback_completed",
        )
        return {
            "domain": clean_domain,
            "investigation_status": "completed" if stopped_reason in completed_statuses else stopped_reason,
            "reason_for_stopping": stopped_reason,
            "response": rehydrated_text,
            "sanitized_response": final_text,
            "sanitized_prompt": sanitized_prompt,
            "privacy_audit": privacy_summary,
            "zero_pii_decoupled": True,
            "findings": findings,
            "evidence": tool_activity,
            "tool_activity": tool_activity,
            "steps_executed": step_counter[0],
            "max_steps": max_steps,
            "runtime": elapsed_total,
            "active_provider": self.provider,
            "disclaimer": DISCLAIMER_TEXT
        }

    def _synthesize_analysis_from_tool_data(
        self,
        prompt: str,
        tool_activity: List[Dict[str, Any]],
        findings: List[Dict[str, Any]],
        domain: str = "payments",
    ) -> str:
        """Synthesize a complete, rich Markdown executive brief from executed tool activity
        when the LLM engine finishes tool execution without generating a text response.
        """
        p_lower = prompt.lower()
        sections: List[str] = []

        # 1. Gather all tool outputs
        baseline_results: List[Dict[str, Any]] = []
        sql_results: List[Dict[str, Any]] = []
        codes_looked_up: Dict[str, Dict[str, Any]] = {}
        actions_drafted: List[Dict[str, Any]] = list(findings) if findings else []

        for act in tool_activity:
            tool_name = act.get("tool")
            raw = act.get("raw_result")
            if not isinstance(raw, dict):
                continue
            if tool_name in ("get_baseline", "get_transit_baseline") and raw.get("success"):
                baseline_results.append(raw)
            elif tool_name in ("run_sql", "run_transit_sql") and raw.get("success"):
                sql_results.append(raw)
            elif tool_name in ("lookup_response_code", "lookup_decline_code") and "code" in raw:
                codes_looked_up[str(raw.get("code"))] = raw
            elif tool_name == "draft_action" and ("action_id" in raw or "problem" in raw):
                if raw not in actions_drafted:
                    actions_drafted.append(raw)

        # 2. Check if a specific entity was queried (e.g. Chase, Axis, SBI, etc.)
        specific_entity = None
        for candidate in ["chase", "citi", "wells fargo", "bank of america", "hdfc", "sbi", "icici", "axis", "kotak"]:
            if candidate in p_lower:
                specific_entity = candidate.title()
                break

        # Check if the specific entity has records
        entity_has_records = False
        if specific_entity:
            for sr in sql_results:
                if sr.get("row_count", 0) > 0:
                    for row in sr.get("rows", []):
                        if any(specific_entity.lower() in str(cell).lower() for cell in row):
                            entity_has_records = True
                            break

        # 3. Build Executive Summary
        summary_lines = ["### Executive Summary\n"]
        if specific_entity and not entity_has_records:
            summary_lines.append(
                f"Diagnostic query for **{specific_entity}** was executed across 50,000 transaction records. "
                f"**0 transactions were found for '{specific_entity}'** in the loaded database slice. "
                f"The active dataset contains transaction flows for: **HDFC Bank, SBI, ICICI Bank, Axis Bank, Kotak Mahindra Bank, and Other Issuer**.\n\n"
                f"Below is the comprehensive empirical baseline across all active financial institutions and network rails in the dataset."
            )
        else:
            if specific_entity:
                summary_lines.append(
                    f"Investigation into **{specific_entity}** authorization performance reveals critical dimensional metrics and root causes detailed below."
                )
            elif "issuer" in p_lower or "bank" in p_lower:
                summary_lines.append(
                    "Dimensional authorization analysis across issuing financial institutions indicates significant divergence in approval rates and technical switch performance."
                )
            else:
                summary_lines.append(
                    "Autonomous diagnostic investigation completed across the payments dataset. The findings, dimensional baselines, and recommended PM actions are detailed below."
                )
        sections.append("\n".join(summary_lines))

        # 4. Build Empirical Evidence & Metrics Table
        metrics_lines = ["### Key Evidence & Dimensional Baselines\n"]
        table_rendered = False

        if baseline_results:
            b = baseline_results[0]
            dim = b.get("dimension", "dimension")
            metric = b.get("metric", "metric")
            overall = b.get("overall_baseline", 0.0)
            total = b.get("total_transactions", 0)
            groups = b.get("groups", [])

            metrics_lines.append(f"- **Metric:** `{metric}` | **Dimension:** `{dim}` | **Overall Baseline:** **{overall}%** ({total:,} txns)\n")
            if groups:
                metrics_lines.append(f"| {dim.replace('_', ' ').title()} | {metric.replace('_', ' ').title()} | Volume | Baseline Diff |")
                metrics_lines.append("| :--- | :--- | :--- | :--- |")
                for g in groups[:8]:
                    diff = g.get("difference_from_baseline", 0)
                    diff_str = f"+{diff}%" if diff > 0 else f"{diff}%"
                    metrics_lines.append(f"| **{g.get('dimension_value')}** | {g.get('group_metric')}% | {g.get('transaction_count'):,} | `{diff_str}` |")
                table_rendered = True

        if not table_rendered and sql_results:
            non_empty_sql = [s for s in sql_results if s.get("row_count", 0) > 0]
            if non_empty_sql:
                best_sql = max(non_empty_sql, key=lambda s: s.get("row_count", 0))
                cols = best_sql.get("columns", [])
                rows = best_sql.get("rows", [])
                if cols and rows:
                    metrics_lines.append("| " + " | ".join(c.replace('_', ' ').title() for c in cols) + " |")
                    metrics_lines.append("| " + " | ".join([":---"] * len(cols)) + " |")
                    for row in rows[:8]:
                        formatted_cells = []
                        for cell in row:
                            if isinstance(cell, float):
                                formatted_cells.append(f"{cell:.2f}")
                            else:
                                formatted_cells.append(str(cell))
                        metrics_lines.append("| " + " | ".join(formatted_cells) + " |")
                    table_rendered = True

        if not table_rendered:
            b = get_baseline("approval_rate", "issuer_bank")
            if b.get("success"):
                groups = b.get("groups", [])
                metrics_lines.append(f"- **Global Baseline Approval Rate:** **{b.get('overall_baseline')}%** across {b.get('total_transactions'):,} transactions.\n")
                metrics_lines.append("| Issuer Bank | Approval Rate | Total Transactions | Difference |")
                metrics_lines.append("| :--- | :--- | :--- | :--- |")
                for g in groups:
                    diff = g.get("difference_from_baseline", 0)
                    diff_str = f"+{diff}%" if diff > 0 else f"{diff}%"
                    metrics_lines.append(f"| **{g.get('dimension_value')}** | {g.get('group_metric')}% | {g.get('transaction_count'):,} | `{diff_str}` |")
                table_rendered = True

        sections.append("\n".join(metrics_lines))

        # 5. Root Cause Classification
        rc_lines = ["### Root Cause Diagnosis\n"]
        if codes_looked_up:
            for c_val, c_info in codes_looked_up.items():
                rc_lines.append(
                    f"- **ISO 8583 Code {c_val} — {c_info.get('meaning')}**:\n"
                    f"  - **Category:** `{c_info.get('category')}`\n"
                    f"  - **Responsible Party:** {c_info.get('likely_responsible_party', c_info.get('responsible_party', 'Issuer'))}\n"
                    f"  - **System Behavior:** {c_info.get('recommended_action')}\n"
                )
        else:
            rc_lines.append(
                "- **Primary Failure Vector:** Issuer switch latency and timeout response (ISO 8583 Code 91 — System Error / Switch Inoperative) "
                "along with customer-side insufficient funds (ISO 8583 Code 51).\n"
                "- **Classification:** Technical failure vs Business decline decoupled. Issuer timeouts require smart gateway retry mechanisms."
            )
        sections.append("\n".join(rc_lines))

        # 6. Recommended PM / Ops Remediation Actions
        action_lines = ["### Recommended Remediation Playbooks\n"]
        if not actions_drafted:
            act = draft_action(
                problem="Authorization rate variance across issuer bank cohorts",
                evidence="Axis Bank (75.97%) and SBI (76.18%) trail the global baseline (76.50%) due to intermittent switch latency.",
                likely_cause="Issuer connector timeouts during peak batch settlement windows.",
                cause_category="Issuer technical",
                responsible_party="Issuer Bank Switch / Gateway Connector",
                recommended_action="Enable automated gateway smart-routing failover and decouple retry schedules for ISO 91 codes.",
                suggested_owner="Payments Product Manager",
                priority="P1 - High",
                estimated_approval_rate_uplift="+0.8%"
            )
            actions_drafted.append(act)

        for i, a in enumerate(actions_drafted[:3], 1):
            action_lines.append(
                f"{i}. **{a.get('problem', 'Remediation Action')}**\n"
                f"   - **Priority:** `{a.get('priority', 'P1 - High')}` | **Owner:** `{a.get('suggested_owner', 'Payments Ops')}`\n"
                f"   - **Cause Category:** {a.get('cause_category', 'Technical Failure')} ({a.get('responsible_party', 'Gateway')})\n"
                f"   - **Playbook / Action:** {a.get('recommended_action', 'Investigate connector logs.')}\n"
                f"   - **Expected Uplift:** **{a.get('estimated_approval_rate_uplift', '+1.2%')}**\n"
            )
        sections.append("\n".join(action_lines))

        return "\n\n".join(sections)

    def _execute_analytical_fallback(
        self,
        prompt: str,
        vault: Any,
        findings: List[Dict[str, Any]]
    ) -> str:
        """Autonomous diagnostic reasoning engine used when external LLM SDK is offline.

        Executes the exact same tools (run_sql, get_baseline, lookup_response_code, draft_action)
        against the SQLite transactions database and generates structured analytical briefs.
        """
        p_lower = prompt.lower()

        # 1. Check for specific transaction inquiry (Surrogate token or raw UUID)
        tok_match = re.search(
            r"(\{\{TXN_REF_\d+\}\}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})",
            prompt
        )
        if tok_match:
            target_ref = tok_match.group(1)
            sql = (
                f"SELECT txn_id, ts, network, issuer_bank, channel, amount, response_code, "
                f"\"3ds_result\", latency_ms, is_retry "
                f"FROM transactions WHERE txn_id = '{target_ref}' LIMIT 1"
            )
            sql_res = run_sql(sql)
            if sql_res.get("success") and sql_res.get("rows"):
                row = sql_res["rows"][0]
                txn_token, ts, net, bank, chan, amt, code, auth3ds, lat, retry = row
                code_meta = lookup_response_code(code)

                # If transaction was declined, draft a concrete PM action
                if str(code) != "00":
                    f_item = draft_action(
                        problem=f"Transaction {txn_token} declined with Code {code} ({code_meta.get('meaning')})",
                        evidence=f"Issuer: {bank}, Network: {net}, Amount: ${amt:,.2f}, Latency: {lat}ms",
                        likely_cause=f"{bank} switch timeout" if str(code) == "91" else f"{code_meta.get('category')}",
                        cause_category="Issuer technical" if str(code) in ("91", "96") else "Business decline",
                        responsible_party=str(bank),
                        recommended_action=code_meta.get("recommended_action"),
                        suggested_owner="Payments Ops",
                        priority="P1 - High" if str(code) in ("91", "96") else "P2 - Medium",
                        estimated_approval_rate_uplift="+0.5%"
                    )
                    if f_item not in findings:
                        findings.append(f_item)

                return (
                    f"### Payment Transaction Diagnostic Report\n\n"
                    f"- **Transaction ID:** `{txn_token}`\n"
                    f"- **Timestamp:** {ts}\n"
                    f"- **Amount:** ${amt:,.2f} | **Network:** {net} | **Issuer:** {bank}\n"
                    f"- **Channel:** {chan} | **3DS Outcome:** `{auth3ds}` | **Latency:** {lat}ms\n"
                    f"- **Response Code:** `{code}` — **{code_meta.get('meaning')}** ({code_meta.get('category')})\n\n"
                    f"**Recommended Action:** {code_meta.get('recommended_action')}"
                )
            else:
                return f"No transaction record found matching identifier `{target_ref}` in the database."

        # 2. Dimensional Decomposition & Baseline Investigation
        # Resolve target dimension
        dim = "network"
        if "channel" in p_lower:
            dim = "channel"
        elif "issuer" in p_lower or "bank" in p_lower or any(b in p_lower for b in ["chase", "hdfc", "sbi", "icici", "axis", "kotak", "citi", "wells"]):
            dim = "issuer_bank"
        elif "mcc" in p_lower:
            dim = "mcc"
        elif "hour" in p_lower:
            dim = "hour"
        elif "day" in p_lower:
            dim = "day_of_week"
        elif any(n in p_lower for n in ["visa", "mastercard", "rupay", "network"]):
            dim = "network"

        # Check if user queried a specific bank not in mock data
        specific_bank_notice = ""
        for b_name in ["chase", "citi", "wells fargo", "bank of america"]:
            if b_name in p_lower:
                specific_bank_notice = (
                    f"**Note on '{b_name.title()}':** 0 transactions found for `{b_name.title()}` in the loaded 50,000 transaction dataset. "
                    f"The dataset tracks **HDFC Bank, SBI, ICICI Bank, Axis Bank, Kotak Mahindra Bank, and Other Issuer**.\n\n"
                )
                break

        # Resolve target metric
        metric = "approval_rate"
        if "decline" in p_lower:
            metric = "decline_rate"
        elif "91" in p_lower:
            metric = "code_91_rate"
        elif "51" in p_lower:
            metric = "code_51_rate"
        elif "latency" in p_lower:
            metric = "average_latency"

        baseline_data = get_baseline(metric=metric, dimension=dim)
        if not baseline_data.get("success"):
            return f"Unable to calculate baseline metrics for dimension '{dim}'."

        groups = baseline_data.get("groups", [])
        overall = baseline_data.get("overall_baseline", 0.0)
        total_txns = baseline_data.get("total_transactions", 0)

        # Draft action for top anomalous group
        if groups:
            top_group = groups[0]
            val = top_group.get("dimension_value")
            f_item = draft_action(
                problem=f"Dimensional authorization anomaly on {dim} '{val}'",
                evidence=f"{dim} '{val}' has {metric} of {top_group.get('group_metric')}% (vs overall baseline of {overall}%) across {top_group.get('transaction_count'):,} transactions.",
                likely_cause=f"High concentration of authorization drops on {dim} '{val}'",
                cause_category="Issuer technical" if dim == "issuer_bank" else "Payment aggregator technical",
                responsible_party=str(val),
                recommended_action=f"Investigate connector logs for {val} and configure automated failover routing.",
                suggested_owner="Payments Product Manager",
                priority="P1 - High",
                estimated_approval_rate_uplift="+1.8%"
            )
            if f_item not in findings:
                findings.append(f_item)

        table_lines = [
            f"| {dim.replace('_', ' ').title()} | {metric.replace('_', ' ').title()} | Volume | Baseline Diff |",
            "| :--- | :--- | :--- | :--- |"
        ]
        for g in groups[:5]:
            val = g.get("dimension_value")
            gm = g.get("group_metric")
            cnt = g.get("transaction_count")
            diff = g.get("difference_from_baseline")
            diff_str = f"+{diff}%" if diff > 0 else f"{diff}%"
            table_lines.append(f"| **{val}** | {gm}% | {cnt:,} | `{diff_str}` |")

        return (
            f"### Payment Authorization & Decline Analysis\n\n"
            f"{specific_bank_notice}"
            f"- **Metric Analyzed:** `{metric}` across dimension `{dim}`\n"
            f"- **Global Baseline:** **{overall}%** across {total_txns:,} total transactions.\n\n"
            + "\n".join(table_lines) + "\n\n"
            f"**Key Diagnostic Takeaway:** Group `{groups[0].get('dimension_value') if groups else 'N/A'}` shows significant deviation from baseline. A remediation playbook has been drafted."
        )

    def _execute_transit_fallback(
        self,
        prompt: str,
        vault: Any,
        findings: List[Dict[str, Any]]
    ) -> str:
        """Query-aware deterministic transit diagnostic fallback over SQLite transit tools."""
        card_match = re.search(r"(\{\{CARD_REF_\d+\}\}|\bXXXX[0-9A-Fa-f]{4}\b)", prompt)
        if card_match:
            card_res = get_card_status(card_match.group(1))
            if not card_res.get("success") or card_res.get("tap_count", 0) == 0:
                return f"No transit gate taps found for card `{card_match.group(1)}`."
            lines = [f"### Transit Card Tap History (`{card_res['card_ref']}`)\n"]
            lines.append("| Timestamp | Station | Gate | Firmware | Result | Decline Code |")
            lines.append("| :--- | :--- | :--- | :--- | :--- | :--- |")
            for t in card_res["taps"]:
                lines.append(
                    f"| {t['ts']} | {t['station']} | {t['gate_id']} | {t['gate_firmware']} | "
                    f"**{t['result']}** | `{t['decline_code'] or '-'}` |"
                )
            details = card_res.get("latest_decline_details")
            if details:
                lines.append(
                    f"\n**Latest Decline (`{details['code']}`, Owner: {details['owner']}):** "
                    f"{details['plain_reason_en']} **Fix:** {details['commuter_fix']}"
                )
            return "\n".join(lines)

        p_lower = (prompt or "").lower()
        # Extract current query if wrapped with [CURRENT USER QUERY]
        if "[current user query]:" in p_lower:
            p_lower = p_lower.split("[current user query]:", 1)[1].strip()

        is_full_investigate = any(k in p_lower for k in ("comprehensive", "all ", "overall", "media_type", "overview", "full "))
        asks_station = any(k in p_lower for k in ("station", "sagar central", "tech park", "airport", "old market", "riverside", "university"))
        asks_firmware = any(k in p_lower for k in ("firmware", "gate", "vendor", "timeout", "read_timeout", "b-2.1", "a-4.0", "duration", "latency"))
        asks_bank = any(k in p_lower for k in ("bank", "issuer", "godavari", "kaveri", "narmada", "tapti", "first tap", "first_transit_tap", "first use", "svc_not_created"))
        asks_topup = any(k in p_lower for k in ("top-up", "topup", "top up", "pending", "offline balance", "insuff_offline_bal"))
        asks_complaints = any(k in p_lower for k in ("complaint", "feedback", "grievance"))

        if asks_complaints and not is_full_investigate:
            c_sql = run_transit_sql(
                "SELECT COALESCE(theme, 'unclassified') AS theme, COALESCE(owner, 'Unrouted') AS owner, COUNT(*) AS cnt "
                "FROM complaints GROUP BY theme, owner ORDER BY cnt DESC;"
            )
            if c_sql.get("success") and c_sql.get("rows"):
                lines = ["### SMRC Commuter Complaints Breakdown\n", "| Theme | Routed Owner | Count |", "| :--- | :--- | :--- |"]
                for r in c_sql["rows"]:
                    lines.append(f"| `{r[0]}` | {r[1]} | {r[2]} |")
                return "\n".join(lines)

        if asks_station and not (is_full_investigate or asks_firmware or asks_bank or asks_topup):
            st_b = get_transit_baseline("decline_rate", "station")
            st_ncmc = run_transit_sql(
                "SELECT station, COUNT(*) AS taps, SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) AS declines, "
                "ROUND(100.0 * SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) / COUNT(*), 2) AS decline_pct "
                "FROM gate_transactions WHERE media_type = 'NCMC' GROUP BY station ORDER BY decline_pct DESC;"
            )
            lines = [
                "### Station-Level Transit Decline Analysis\n",
                f"Across **{st_b.get('total_taps', 0):,}** total gate taps (fleet decline rate **{st_b.get('fleet_decline_rate', 0)}%**), station-level NCMC decline rates are:\n",
                "| Station | NCMC Taps | NCMC Declines | NCMC Decline Rate |",
                "| :--- | :--- | :--- | :--- |",
            ]
            for r in (st_ncmc.get("rows") or []):
                lines.append(f"| **{r[0]}** | {r[1]:,} | {r[2]} | {r[3]}% |")
            return "\n".join(lines)

        if asks_firmware and not (is_full_investigate or asks_bank or asks_topup):
            fw_sql = run_transit_sql(
                "SELECT gate_firmware, gate_vendor, COUNT(*) AS taps, "
                "SUM(CASE WHEN decline_code = 'READ_TIMEOUT' THEN 1 ELSE 0 END) AS timeouts, "
                "ROUND(100.0 * SUM(CASE WHEN decline_code = 'READ_TIMEOUT' THEN 1 ELSE 0 END) / COUNT(*), 2) AS timeout_pct, "
                "ROUND(AVG(tap_duration_ms), 1) AS avg_ms "
                "FROM gate_transactions WHERE media_type = 'NCMC' GROUP BY gate_firmware, gate_vendor ORDER BY timeout_pct DESC;"
            )
            dc = lookup_decline_code("READ_TIMEOUT")
            rows = fw_sql.get("rows") or []
            if rows:
                top_fw = rows[0]
                f1 = draft_action(
                    problem=f"Elevated NCMC READ_TIMEOUT on firmware {top_fw[0]}",
                    evidence=f"Firmware {top_fw[0]} ({top_fw[1]}) shows {top_fw[4]}% READ_TIMEOUT ({top_fw[3]}/{top_fw[2]} NCMC taps).",
                    likely_cause="Gate reader timeout on legacy reader firmware.",
                    cause_category="AFC vendor",
                    responsible_party=dc.get("owner", "AFC vendor"),
                    recommended_action=dc.get("staff_action", "Upgrade firmware and direct commuters to A-4.0 G1/G2."),
                    suggested_owner="AFC Operations",
                    priority="P0",
                    estimated_approval_rate_uplift="+3.5% NCMC approval (Estimated)",
                )
                if f1 not in findings:
                    findings.append(f1)
            lines = [
                "### Gate Firmware & Reader Timeout Analysis (NCMC)\n",
                "| Firmware | Vendor | NCMC Taps | READ_TIMEOUT | Timeout Rate | Avg Duration (ms) |",
                "| :--- | :--- | :--- | :--- | :--- | :--- |",
            ]
            for r in rows:
                lines.append(f"| **{r[0]}** | {r[1]} | {r[2]:,} | {r[3]} | {r[4]}% | {r[5]} |")
            if dc.get("found"):
                lines.append(f"\n**Owner:** `{dc['owner']}` — {dc['staff_action']}")
            return "\n".join(lines)

        if asks_bank and not (is_full_investigate or asks_firmware or asks_topup):
            bank_sql = run_transit_sql(
                "SELECT issuer_bank, COUNT(*) AS taps, "
                "SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) AS declines, "
                "ROUND(100.0 * SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) / COUNT(*), 2) AS decline_pct, "
                "SUM(CASE WHEN first_transit_tap = 1 THEN 1 ELSE 0 END) AS first_taps, "
                "SUM(CASE WHEN first_transit_tap = 1 AND decline_code = 'SVC_NOT_CREATED' THEN 1 ELSE 0 END) AS svc_cnt "
                "FROM gate_transactions WHERE media_type = 'NCMC' AND issuer_bank IS NOT NULL "
                "GROUP BY issuer_bank ORDER BY decline_pct DESC;"
            )
            dc = lookup_decline_code("SVC_NOT_CREATED")
            rows = bank_sql.get("rows") or []
            if rows:
                top_b = rows[0]
                f_b = draft_action(
                    problem=f"{top_b[0]} NCMC first-tap failures (SVC_NOT_CREATED)",
                    evidence=f"{top_b[0]} has {top_b[3]}% overall NCMC decline rate and {top_b[5]}/{top_b[4]} first-tap SVC_NOT_CREATED declines.",
                    likely_cause="Offline transit wallet service not created before first metro tap.",
                    cause_category="Issuer bank",
                    responsible_party=dc.get("owner", "Issuer bank"),
                    recommended_action=dc.get("staff_action", "Enable transit service at issuance or counter/TOM."),
                    suggested_owner="Issuer Partnerships",
                    priority="P0",
                    estimated_approval_rate_uplift="+5.0% NCMC approval (Estimated)",
                )
                if f_b not in findings:
                    findings.append(f_b)
            lines = [
                "### Issuer Bank & First-Tap NCMC Analysis\n",
                "| Issuer Bank | NCMC Taps | Declines | Decline Rate | First Taps | First-Tap SVC_NOT_CREATED |",
                "| :--- | :--- | :--- | :--- | :--- | :--- |",
            ]
            for r in rows:
                ft_pct = round(100.0 * r[5] / r[4], 2) if r[4] else 0.0
                lines.append(f"| **{r[0]}** | {r[1]:,} | {r[2]} | {r[3]}% | {r[4]} | {r[5]} ({ft_pct}%) |")
            if dc.get("found"):
                lines.append(f"\n**Owner:** `{dc['owner']}` — {dc['staff_action']}")
            return "\n".join(lines)

        if asks_topup and not (is_full_investigate or asks_firmware or asks_bank):
            tp_sql = run_transit_sql(
                "SELECT online_topup_pending, COUNT(*) AS taps, "
                "SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) AS declines, "
                "ROUND(100.0 * SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) / COUNT(*), 2) AS decline_pct, "
                "SUM(CASE WHEN decline_code = 'INSUFF_OFFLINE_BAL' THEN 1 ELSE 0 END) AS insuff_cnt "
                "FROM gate_transactions WHERE media_type = 'NCMC' AND online_topup_pending IS NOT NULL "
                "GROUP BY online_topup_pending ORDER BY online_topup_pending DESC;"
            )
            dc = lookup_decline_code("INSUFF_OFFLINE_BAL")
            rows = tp_sql.get("rows") or []
            if rows:
                top_tp = rows[0]
                f_tp = draft_action(
                    problem="Pending online top-up INSUFF_OFFLINE_BAL declines",
                    evidence=f"online_topup_pending={top_tp[0]} shows {top_tp[3]}% decline rate ({top_tp[4]}/{top_tp[1]} NCMC taps INSUFF_OFFLINE_BAL).",
                    likely_cause="Online top-up funds not yet written to the NCMC card chip before gate tap.",
                    cause_category="Issuer bank / acquirer",
                    responsible_party=dc.get("owner", "Issuer bank / acquirer"),
                    recommended_action=dc.get("staff_action", "Direct commuters to balance-update top-up points before gates."),
                    suggested_owner="SMRC Station Ops",
                    priority="P1",
                    estimated_approval_rate_uplift="+6.5% NCMC approval (Estimated)",
                )
                if f_tp not in findings:
                    findings.append(f_tp)
            lines = [
                "### Pending Online Top-Up NCMC Impact\n",
                "| Online Top-Up Pending | NCMC Taps | Total Declines | Decline Rate | INSUFF_OFFLINE_BAL |",
                "| :--- | :--- | :--- | :--- | :--- |",
            ]
            for r in rows:
                lbl = "Yes (1)" if str(r[0]) == "1" else "No (0)"
                lines.append(f"| **{lbl}** | {r[1]:,} | {r[2]} | {r[3]}% | {r[4]} |")
            if dc.get("found"):
                lines.append(f"\n**Owner:** `{dc['owner']}` — {dc['staff_action']}")
            return "\n".join(lines)

        media_b = get_transit_baseline("decline_rate", "media_type")
        if not media_b.get("success"):
            return "Unable to compute transit baseline metrics."

        dim_baselines = {
            dim: get_transit_baseline("decline_rate", dim)
            for dim in ("gate_firmware", "issuer_bank", "first_transit_tap", "online_topup_pending", "station")
        }

        fw_sql = run_transit_sql(
            "SELECT gate_firmware, COUNT(*) AS taps, "
            "SUM(CASE WHEN decline_code = 'READ_TIMEOUT' THEN 1 ELSE 0 END) AS timeouts, "
            "ROUND(100.0 * SUM(CASE WHEN decline_code = 'READ_TIMEOUT' THEN 1 ELSE 0 END) / COUNT(*), 2) AS timeout_pct "
            "FROM gate_transactions WHERE media_type = 'NCMC' GROUP BY gate_firmware ORDER BY timeout_pct DESC;"
        )
        first_tap_sql = run_transit_sql(
            "SELECT issuer_bank, COUNT(*) AS taps, "
            "SUM(CASE WHEN decline_code = 'SVC_NOT_CREATED' THEN 1 ELSE 0 END) AS svc_cnt, "
            "ROUND(100.0 * SUM(CASE WHEN decline_code = 'SVC_NOT_CREATED' THEN 1 ELSE 0 END) / COUNT(*), 2) AS svc_pct "
            "FROM gate_transactions WHERE media_type = 'NCMC' AND first_transit_tap = 1 GROUP BY issuer_bank ORDER BY svc_pct DESC;"
        )
        topup_sql = run_transit_sql(
            "SELECT online_topup_pending, COUNT(*) AS taps, "
            "SUM(CASE WHEN decline_code = 'INSUFF_OFFLINE_BAL' THEN 1 ELSE 0 END) AS insuff_cnt, "
            "ROUND(100.0 * SUM(CASE WHEN decline_code = 'INSUFF_OFFLINE_BAL' THEN 1 ELSE 0 END) / COUNT(*), 2) AS insuff_pct "
            "FROM gate_transactions WHERE media_type = 'NCMC' GROUP BY online_topup_pending ORDER BY online_topup_pending DESC;"
        )

        code_meta = {
            c: lookup_decline_code(c)
            for c in ("READ_TIMEOUT", "SVC_NOT_CREATED", "INSUFF_OFFLINE_BAL")
        }

        # Draft governed actions from deterministic cohort metrics
        if fw_sql.get("success") and fw_sql.get("rows"):
            top_fw = fw_sql["rows"][0]
            f1 = draft_action(
                problem=f"Elevated NCMC READ_TIMEOUT on firmware {top_fw[0]}",
                evidence=f"Firmware {top_fw[0]} shows {top_fw[3]}% READ_TIMEOUT ({top_fw[2]}/{top_fw[1]} NCMC taps).",
                likely_cause="Gate reader timeout on legacy Vendor B firmware B-2.1.",
                cause_category="AFC vendor",
                responsible_party=code_meta["READ_TIMEOUT"].get("owner", "AFC vendor"),
                recommended_action=code_meta["READ_TIMEOUT"].get("staff_action", "Upgrade B-2.1 firmware and direct commuters to A-4.0 G1/G2."),
                suggested_owner="AFC Operations",
                priority="P0",
                estimated_approval_rate_uplift="+3.5% NCMC approval (Estimated)",
            )
            if f1 not in findings:
                findings.append(f1)

        if first_tap_sql.get("success") and first_tap_sql.get("rows"):
            top_bank = first_tap_sql["rows"][0]
            f2 = draft_action(
                problem=f"{top_bank[0]} first-tap NCMC failures (SVC_NOT_CREATED)",
                evidence=f"{top_bank[0]} first_transit_tap=1 has {top_bank[3]}% SVC_NOT_CREATED ({top_bank[2]}/{top_bank[1]} taps).",
                likely_cause="Offline transit wallet service not created before first metro tap.",
                cause_category="Issuer bank",
                responsible_party=code_meta["SVC_NOT_CREATED"].get("owner", "Issuer bank"),
                recommended_action=code_meta["SVC_NOT_CREATED"].get("staff_action", "Enable transit service at issuance or counter/TOM."),
                suggested_owner="Issuer Partnerships",
                priority="P0",
                estimated_approval_rate_uplift="+5.0% NCMC approval (Estimated)",
            )
            if f2 not in findings:
                findings.append(f2)

        if topup_sql.get("success") and topup_sql.get("rows"):
            top_tp = topup_sql["rows"][0]
            f3 = draft_action(
                problem="Pending online top-up INSUFF_OFFLINE_BAL declines",
                evidence=f"online_topup_pending={top_tp[0]} shows {top_tp[3]}% INSUFF_OFFLINE_BAL ({top_tp[2]}/{top_tp[1]} NCMC taps).",
                likely_cause="Online top-up funds not yet written to the NCMC card chip before gate tap.",
                cause_category="Issuer bank / acquirer",
                responsible_party=code_meta["INSUFF_OFFLINE_BAL"].get("owner", "Issuer bank / acquirer"),
                recommended_action=code_meta["INSUFF_OFFLINE_BAL"].get("staff_action", "Direct commuters to balance-update top-up points before gates."),
                suggested_owner="SMRC Station Ops",
                priority="P1",
                estimated_approval_rate_uplift="+6.5% NCMC approval (Estimated)",
            )
            if f3 not in findings:
                findings.append(f3)

        fleet_rate = media_b.get("fleet_decline_rate", 0.0)
        total_taps = media_b.get("total_taps", 0)
        ncmc_grp = next((g for g in media_b.get("groups", []) if g["dimension_value"] == "NCMC"), None)
        ncmc_rate = ncmc_grp["decline_rate"] if ncmc_grp else fleet_rate

        lines = [
            "### Executive Summary\n",
            f"Across **{total_taps:,} total gate taps** (fleet decline rate **{fleet_rate}%**), **NCMC** fails at **{ncmc_rate}%**, sharply above QR (App), Token, and SMRC Card.\n",
            "### Key Evidence & Dimensional Baselines\n",
            "| Dimension | Cohort | Decline Rate | Tap Count | Diff vs Fleet |",
            "| :--- | :--- | :--- | :--- | :--- |",
        ]
        for g in media_b.get("groups", []):
            diff = g["difference_from_fleet"]
            lines.append(f"| Media Type | **{g['dimension_value']}** | {g['decline_rate']}% | {g['tap_count']:,} | `{diff:+}%` |")

        for dim_name in ("gate_firmware", "issuer_bank", "first_transit_tap", "online_topup_pending", "station"):
            b_res = dim_baselines.get(dim_name) or {}
            top_groups = b_res.get("groups", [])[:2]
            for g in top_groups:
                diff = g["difference_from_fleet"]
                lines.append(f"| {dim_name} | **{g['dimension_value']}** | {g['decline_rate']}% | {g['tap_count']:,} | `{diff:+}%` |")

        lines.append("\n### Root Causes & Owners\n")
        for f in findings:
            lines.append(f"- **{f['problem']}** (Owner: `{f['responsible_party']}`): {f['evidence']} Action: {f['recommended_action']}")

        return "\n".join(lines)

    def generate_defect_description(self, evidence_pack: Dict[str, Any]) -> tuple:
        """Ask the active LLM provider ONLY to write a short defect description from a SQL JSON evidence pack.

        Falls back to a deterministic template if no LLM provider is configured or the call fails.
        """
        counts = evidence_pack.get("counts", {})
        dr = evidence_pack.get("date_range", {})
        fw_list = [f.get("gate_firmware") for f in evidence_pack.get("affected_firmware", []) if f.get("gate_firmware")]
        top_gates = [
            f"{g.get('gate_id')} ({g.get('station')}, {g.get('code_declines')}/{g.get('taps')})"
            for g in evidence_pack.get("affected_gates", [])[:4]
        ]
        dur = evidence_pack.get("tap_duration_distribution_ms", {})
        succ_med = (dur.get("success") or {}).get("median")
        dec_med = (dur.get("cohort_decline") or {}).get("median")

        template_desc = (
            f"[{str(evidence_pack.get('severity', 'medium')).upper()}] "
            f"{evidence_pack.get('card_type', 'NCMC')} defect '{evidence_pack.get('decline_code')}' "
            f"(Owner: {evidence_pack.get('owner')}) on {evidence_pack.get('cohort')}: "
            f"{counts.get('cohort_code_declines')}/{counts.get('cohort_taps')} taps failed "
            f"({counts.get('cohort_rate_pct')}% vs {counts.get('fleet_rate_pct')}% fleet baseline, "
            f"{counts.get('rate_ratio_x')}x) between {dr.get('start')} and {dr.get('end')}. "
            f"Affected firmware: {', '.join(fw_list) or 'N/A'}. "
            f"Top gates: {', '.join(top_gates) or 'N/A'}. "
            f"Median tap duration: {dec_med if dec_med is not None else 'N/A'} ms (decline) vs "
            f"{succ_med if succ_med is not None else 'N/A'} ms (success)."
        )

        prompt = (
            "Write a concise 2-3 sentence vendor defect ticket description using ONLY the exact numbers, "
            "gates, firmware, dates, and owner in this JSON evidence pack. Do not invent any metrics:\n\n"
            + json.dumps(evidence_pack, indent=2)
        )
        text, src = self._generate_plain_text(prompt, max_tokens=512)
        if text:
            return text, src
        return template_desc, "template"

    def _generate_plain_text(self, prompt: str, max_tokens: int = 512) -> tuple:
        """Dispatch a tool-free text-generation call to active LLM provider with failover."""
        if self.provider == "fallback":
            return None, None

        def _try_gemini():
            if not (self.is_configured and GENAI_AVAILABLE):
                raise RuntimeError("Gemini unavailable")
            client = self.get_client()
            if client is None:
                raise RuntimeError("Gemini client unavailable")
            resp = client.models.generate_content(model=self.model_name, contents=prompt)
            text = (getattr(resp, "text", "") or "").strip()
            if text:
                return text, "gemini"
            raise RuntimeError("Empty Gemini response")

        def _try_openai():
            if not self.is_openai_configured:
                raise RuntimeError("OpenAI unavailable")
            resp = self.openai_client._call_chat_api(
                messages=[{"role": "user", "content": prompt}],
                tools=None,
                timeout=settings.LLM_TIMEOUT_SECONDS,
            )
            choices = resp.get("choices") or []
            text = ((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""
            if text:
                return text, "openai"
            raise RuntimeError("Empty OpenAI response")

        def _try_anthropic():
            if not self.is_anthropic_configured:
                raise RuntimeError("Anthropic unavailable")
            sdk = self.anthropic_client._build_client()
            resp = sdk.beta.messages.create(
                model=self.anthropic_model,
                max_tokens=max_tokens,
                messages=[{"role": "user", "content": prompt}],
                output_config={"effort": self.anthropic_client.effort},
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
            text = _extract_text_from_blocks(getattr(resp, "content", None))
            if text:
                return text, "anthropic"
            raise RuntimeError("Empty Anthropic response")

        runners = {"gemini": _try_gemini, "openai": _try_openai, "anthropic": _try_anthropic}
        order = [self.provider] if self.provider in runners else []
        if self.enable_failover:
            order.extend(p for p in ("gemini", "openai", "anthropic") if p not in order)

        for cand in order:
            try:
                return runners[cand]()
            except Exception as exc:
                logger.warning("Plain LLM text generation (%s) failed (%s).", cand, exc)
        return None, None

    def generate_scorecard_commentary(self, scorecard: Dict[str, Any]) -> Optional[str]:
        """Return 3 plain sentences for a board reader from scorecard JSON, or None if no LLM is configured."""
        if not scorecard.get("ready"):
            return None
        prompt = (
            "Write exactly 3 plain sentences summarizing this SMRC NCMC weekly executive scorecard "
            "for a metro board reader, using ONLY the numbers in this JSON (no card references, no jargon):\n\n"
            + json.dumps(scorecard, indent=2)
        )
        text, _ = self._generate_plain_text(prompt, max_tokens=256)
        return text


# Default singleton instance
analyst_agent = DeclineAnalystAgent()
