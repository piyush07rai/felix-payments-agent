"""Anthropic Claude Opus 5.5 Client & Tool-Use Runner for Felix.

Uses the official `anthropic` Python SDK (`client.beta.messages.create`) with a manual
tool-execution loop for both payments and transit domains.
"""

import json
import logging
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.audit_logging import log_lifecycle_event
from app.config import settings

logger = logging.getLogger("app.anthropic")

try:
    import anthropic
    ANTHROPIC_SDK_AVAILABLE = True
except ImportError:
    anthropic = None
    ANTHROPIC_SDK_AVAILABLE = False


class ProviderError(RuntimeError):
    """Raised when an upstream LLM provider fails due to rate limit, API status, or connection errors."""


class ProviderRefusal(ProviderError):
    """Raised when the provider refuses a request (stop_reason == 'refusal'), triggering failover."""


def _normalize_anthropic_tools(tools: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Ensure tool definitions match Anthropic strict format: name, description, strict=True, input_schema."""
    if not tools:
        return []
    normalized: List[Dict[str, Any]] = []
    for item in tools:
        if "type" in item and item["type"] == "function" and "function" in item:
            fn = item["function"]
            schema = dict(fn.get("parameters") or {"type": "object", "properties": {}})
            schema["additionalProperties"] = False
            normalized.append({
                "name": fn["name"],
                "description": fn.get("description", ""),
                "strict": True,
                "input_schema": schema,
            })
        elif "input_schema" in item:
            schema = dict(item["input_schema"] or {"type": "object", "properties": {}})
            schema["additionalProperties"] = False
            normalized.append({
                "name": item["name"],
                "description": item.get("description", ""),
                "strict": True,
                "input_schema": schema,
            })
        else:
            schema = dict(item.get("parameters") or {"type": "object", "properties": {}})
            schema["additionalProperties"] = False
            normalized.append({
                "name": item["name"],
                "description": item.get("description", ""),
                "strict": True,
                "input_schema": schema,
            })
    return normalized


def _block_attr(block: Any, key: str, default: Any = None) -> Any:
    """Safely read an attribute or dict key from a response content block."""
    if isinstance(block, dict):
        return block.get(key, default)
    return getattr(block, key, default)


def _extract_text_from_blocks(blocks: Any) -> str:
    """Concatenate text from Anthropic content blocks without altering other block types."""
    parts: List[str] = []
    for block in blocks or []:
        if _block_attr(block, "type") == "text":
            txt = _block_attr(block, "text", "")
            if txt and str(txt).strip():
                parts.append(str(txt).strip())
    return "\n\n".join(parts)


class AnthropicAnalystClient:
    """Client for executing Felix reasoning loops on Claude Opus 5.5."""

    MAX_ITERATIONS = 12

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        timeout: Optional[float] = None,
    ):
        self.api_key = api_key if api_key is not None else settings.ANTHROPIC_API_KEY
        self.model_name = model or settings.ANTHROPIC_MODEL or "claude-opus-5-5"
        self.effort = effort or settings.ANTHROPIC_EFFORT or "medium"
        self.timeout = float(timeout if timeout is not None else settings.ANTHROPIC_TIMEOUT_SECONDS)

    @property
    def is_configured(self) -> bool:
        """Check whether a non-empty Anthropic API key is configured."""
        return bool(self.api_key and self.api_key.strip() != "")

    def _build_client(self) -> Any:
        """Create an official Anthropic SDK client."""
        if not ANTHROPIC_SDK_AVAILABLE or anthropic is None:
            raise ProviderError("Anthropic SDK is not installed.")
        return anthropic.Anthropic(api_key=self.api_key.strip(), timeout=self.timeout)

    def execute_reasoning_loop(
        self,
        system_instruction: str,
        user_prompt: str,
        history: Optional[List[Dict[str, str]]] = None,
        tool_executor: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        max_steps: int = 12,
        step_counter: Optional[List[int]] = None,
        event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        findings: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[str, List[Dict[str, Any]]]:
        """Execute the manual tool-use loop using Anthropic beta.messages.create."""
        if not self.is_configured:
            raise ProviderError("ANTHROPIC_API_KEY is not configured.")

        client = self._build_client()
        anthropic_tools = _normalize_anthropic_tools(tools)
        step_counter = step_counter if step_counter is not None else [0]
        tool_activity: List[Dict[str, Any]] = []
        findings = findings if findings is not None else []
        max_iterations = min(max_steps or self.MAX_ITERATIONS, self.MAX_ITERATIONS)

        def emit(event: Dict[str, Any]) -> None:
            if "agent" not in event:
                event["agent"] = f"Claude Opus 5.5 (Anthropic) ({self.model_name})"
            if "agent_name" not in event:
                event["agent_name"] = event["agent"]
            if "action_text" not in event and "message" in event:
                event["action_text"] = event["message"]
            if event_callback:
                try:
                    event_callback(event)
                except Exception as cb_err:
                    logger.debug("Error in event callback: %s", cb_err)

        messages: List[Dict[str, Any]] = []
        if history:
            for turn in history[-4:]:
                role = "user" if turn.get("role") == "user" else "assistant"
                messages.append({"role": role, "content": str(turn.get("text", ""))})
        messages.append({"role": "user", "content": user_prompt})

        log_lifecycle_event(
            "LLM_DISPATCH",
            f"Dispatching query to Anthropic ({self.model_name})",
            {"model": self.model_name, "effort": self.effort, "prompt_preview": user_prompt[:80]},
        )

        final_text = ""

        for iteration in range(1, max_iterations + 1):
            start_req_time = time.time()
            try:
                response = client.beta.messages.create(
                    model=self.model_name,
                    max_tokens=16000,
                    system=system_instruction,
                    tools=anthropic_tools,
                    messages=messages,
                    output_config={"effort": self.effort},
                    betas=["server-side-fallback-2026-07-01"],
                    fallbacks="default",
                )
            except anthropic.RateLimitError as exc:
                logger.warning("Anthropic rate limit error: %s", exc)
                raise ProviderError(f"Anthropic rate limit: {exc}") from exc
            except anthropic.APIStatusError as exc:
                logger.warning("Anthropic API status error: %s", exc)
                raise ProviderError(f"Anthropic API status error: {exc}") from exc
            except anthropic.APIConnectionError as exc:
                logger.warning("Anthropic connection error: %s", exc)
                raise ProviderError(f"Anthropic connection error: {exc}") from exc

            req_latency = round((time.time() - start_req_time) * 1000, 1)
            stop_reason = getattr(response, "stop_reason", None)
            content_blocks = getattr(response, "content", None) or []

            # Preserve assistant content blocks verbatim (including thinking blocks)
            messages.append({"role": "assistant", "content": content_blocks})

            log_lifecycle_event(
                "LLM_BACK_AND_FORTH",
                f"Anthropic returned turn #{iteration} in {req_latency}ms (stop_reason={stop_reason})",
                {"turn": iteration, "latency_ms": req_latency, "stop_reason": stop_reason},
            )

            if stop_reason == "refusal":
                raise ProviderRefusal("Anthropic model declined to answer (stop_reason=refusal).")

            if stop_reason == "end_turn":
                final_text = _extract_text_from_blocks(content_blocks)
                break

            if stop_reason == "max_tokens":
                partial_text = _extract_text_from_blocks(content_blocks)
                warning_note = "[Warning: Response reached max_tokens (16000) limit and may be truncated.]"
                final_text = f"{partial_text}\n\n{warning_note}".strip() if partial_text else warning_note
                break

            if stop_reason == "pause_turn":
                continue

            if stop_reason == "tool_use":
                tool_use_blocks = [b for b in content_blocks if _block_attr(b, "type") == "tool_use"]
                if not tool_use_blocks:
                    final_text = _extract_text_from_blocks(content_blocks)
                    break

                tool_result_blocks: List[Dict[str, Any]] = []
                for block in tool_use_blocks:
                    tool_use_id = _block_attr(block, "id")
                    fn_name = _block_attr(block, "name")
                    fn_args = _block_attr(block, "input")
                    if fn_args is None:
                        fn_args = {}

                    step_counter[0] += 1
                    curr_step = step_counter[0]
                    human_action = f"Executing tool '{fn_name}'..."

                    emit({
                        "type": "tool_start",
                        "step": curr_step,
                        "max_steps": max_steps,
                        "stage": "extracting_data",
                        "tool": fn_name,
                        "inputs": fn_args,
                        "action_text": human_action,
                        "message": human_action,
                    })

                    tool_start_t = time.time()
                    tool_result: Dict[str, Any] = {}
                    tool_error: Optional[str] = None
                    is_error = False

                    try:
                        if tool_executor:
                            tool_result = tool_executor(fn_name, fn_args)
                        else:
                            raise RuntimeError(f"No tool executor registered for {fn_name}")
                    except Exception as t_err:
                        is_error = True
                        tool_error = str(t_err)
                        tool_result = {"error": tool_error}

                    tool_elapsed_ms = round((time.time() - tool_start_t) * 1000, 2)
                    tool_activity.append({
                        "step": curr_step,
                        "tool": fn_name,
                        "inputs": fn_args,
                        "output_summary": tool_result if not isinstance(tool_result, dict) else {
                            k: (v if k not in ("rows", "groups", "taps") else f"[{len(v)} items]")
                            for k, v in tool_result.items()
                        },
                        "raw_result": tool_result,
                        "execution_time_ms": tool_elapsed_ms,
                        "status": "ERROR" if is_error else "SUCCESS",
                        "error": tool_error,
                        "action_text": f"Completed {fn_name} in {tool_elapsed_ms}ms.",
                    })

                    if fn_name == "draft_action" and not is_error:
                        findings.append(tool_result)
                        emit({
                            "type": "finding_drafted",
                            "step": curr_step,
                            "stage": "drafting_action",
                            "finding": tool_result,
                            "action_text": "PM Remediation Action Proposal drafted.",
                            "message": "PM Remediation Action Proposal drafted.",
                        })

                    emit({
                        "type": "tool_end" if not is_error else "tool_error",
                        "step": curr_step,
                        "max_steps": max_steps,
                        "stage": "analyzing_results" if not is_error else "facing_error_retrying",
                        "tool": fn_name,
                        "status": "ERROR" if is_error else "SUCCESS",
                        "execution_time_ms": tool_elapsed_ms,
                        "error": tool_error,
                        "action_text": f"Finished {fn_name} in {tool_elapsed_ms}ms.",
                        "message": f"Finished {fn_name} in {tool_elapsed_ms}ms.",
                    })

                    result_block: Dict[str, Any] = {
                        "type": "tool_result",
                        "tool_use_id": tool_use_id,
                        "content": json.dumps(tool_result),
                    }
                    if is_error:
                        result_block["is_error"] = True
                    tool_result_blocks.append(result_block)

                messages.append({"role": "user", "content": tool_result_blocks})
                continue

            # Any other terminal stop reason
            final_text = _extract_text_from_blocks(content_blocks)
            break

        return final_text, tool_activity
