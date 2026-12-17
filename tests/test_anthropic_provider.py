"""Mocked unit tests for Anthropic Claude Opus 5.5 provider and refusal failover."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.agent import DeclineAnalystAgent
from app.anthropic_client import AnthropicAnalystClient, ProviderRefusal
from app.transit.tools import TRANSIT_TOOL_SPECS, to_anthropic_tools


class _FakeThinkingBlock:
    def __init__(self, thinking: str):
        self.type = "thinking"
        self.thinking = thinking


class _FakeToolUseBlock:
    def __init__(self, block_id: str, name: str, tool_input: dict):
        self.type = "tool_use"
        self.id = block_id
        self.name = name
        self.input = tool_input


class _FakeTextBlock:
    def __init__(self, text: str):
        self.type = "text"
        self.text = text


class TestAnthropicProvider(unittest.TestCase):
    """Verify Anthropic API contract, single-message multi-tool results, and refusal failover."""

    def test_anthropic_request_payload_and_single_user_tool_results(self):
        captured_calls = []

        turn_1_content = [
            _FakeThinkingBlock("internal-thinking-signature"),
            _FakeToolUseBlock("tu_1", "get_transit_baseline", {"metric": "decline_rate", "dimension": "media_type"}),
            _FakeToolUseBlock("tu_2", "lookup_decline_code", {"code": "READ_TIMEOUT"}),
        ]
        turn_2_content = [
            _FakeTextBlock("### Executive Summary\nNCMC declines at 22.55% across 754 taps."),
        ]

        responses = [
            SimpleNamespace(stop_reason="tool_use", content=turn_1_content),
            SimpleNamespace(stop_reason="end_turn", content=turn_2_content),
        ]

        def fake_create(**kwargs):
            # Snapshot messages at call time since the loop appends to the same list
            captured_calls.append({
                **kwargs,
                "messages": list(kwargs["messages"]),
            })
            return responses[len(captured_calls) - 1]

        mock_sdk_client = MagicMock()
        mock_sdk_client.beta.messages.create.side_effect = fake_create

        client = AnthropicAnalystClient(api_key="test-anthropic-key", model="claude-opus-5-5", effort="medium")
        tools = to_anthropic_tools(TRANSIT_TOOL_SPECS)

        def fake_executor(name, args):
            return {"tool": name, "args": args, "ok": True}

        with patch.object(client, "_build_client", return_value=mock_sdk_client):
            text, activity = client.execute_reasoning_loop(
                system_instruction="You are Felix Transit.",
                user_prompt="Why are NCMC taps failing?",
                tool_executor=fake_executor,
                tools=tools,
            )

        self.assertEqual(len(captured_calls), 2)
        first_call = captured_calls[0]
        second_call = captured_calls[1]

        # 1. Model and disallowed parameter checks
        self.assertEqual(first_call["model"], "claude-opus-5-5")
        self.assertEqual(first_call["max_tokens"], 16000)
        self.assertEqual(first_call["output_config"], {"effort": "medium"})
        self.assertEqual(first_call["betas"], ["server-side-fallback-2026-07-01"])
        self.assertEqual(first_call["fallbacks"], "default")
        for forbidden_key in ("thinking", "temperature", "top_p", "top_k", "tool_choice"):
            self.assertNotIn(forbidden_key, first_call)

        # 2. Strict tool definitions
        for tool_def in first_call["tools"]:
            self.assertTrue(tool_def["strict"])
            self.assertFalse(tool_def["input_schema"]["additionalProperties"])

        # 3. Assistant blocks preserved unchanged + ALL tool results in ONE user message
        msgs_turn2 = second_call["messages"]
        self.assertEqual(msgs_turn2[1]["role"], "assistant")
        self.assertIs(msgs_turn2[1]["content"], turn_1_content)

        self.assertEqual(msgs_turn2[2]["role"], "user")
        tool_results = msgs_turn2[2]["content"]
        self.assertIsInstance(tool_results, list)
        self.assertEqual(len(tool_results), 2)
        self.assertEqual(tool_results[0]["type"], "tool_result")
        self.assertEqual(tool_results[0]["tool_use_id"], "tu_1")
        self.assertEqual(json.loads(tool_results[0]["content"])["tool"], "get_transit_baseline")
        self.assertEqual(tool_results[1]["tool_use_id"], "tu_2")
        self.assertEqual(json.loads(tool_results[1]["content"])["tool"], "lookup_decline_code")

        self.assertEqual(len(activity), 2)
        self.assertIn("NCMC declines at 22.55%", text)

    def test_refusal_triggers_failover_to_next_provider(self):
        mock_sdk_client = MagicMock()
        mock_sdk_client.beta.messages.create.return_value = SimpleNamespace(
            stop_reason="refusal",
            content=[_FakeTextBlock("I cannot assist with this.")],
        )

        agent = DeclineAnalystAgent(
            api_key="",
            openai_key="test-openai-key",
            anthropic_key="test-anthropic-key",
            provider="anthropic",
            enable_failover=True,
        )

        with patch.object(agent.anthropic_client, "_build_client", return_value=mock_sdk_client), \
             patch("app.agent.get_transaction_count", return_value=100), \
             patch.object(
                 agent.openai_client,
                 "execute_reasoning_loop",
                 return_value=("Failover analysis succeeded on OpenAI with full evidence and metrics.", []),
             ) as mock_openai_loop:
            res = agent.run_chat(message="Investigate code 91 drops", domain="payments")

        mock_openai_loop.assert_called_once()
        self.assertEqual(res["investigation_status"], "completed")
        self.assertEqual(res["reason_for_stopping"], "failover_openai_completed")
        self.assertIn("Failover analysis succeeded on OpenAI", res["response"])

    def test_refusal_raises_provider_refusal_when_failover_disabled(self):
        mock_sdk_client = MagicMock()
        mock_sdk_client.beta.messages.create.return_value = SimpleNamespace(
            stop_reason="refusal",
            content=[_FakeTextBlock("Refused.")],
        )
        client = AnthropicAnalystClient(api_key="test-anthropic-key")
        with patch.object(client, "_build_client", return_value=mock_sdk_client):
            with self.assertRaises(ProviderRefusal):
                client.execute_reasoning_loop(
                    system_instruction="sys",
                    user_prompt="test",
                    tools=to_anthropic_tools(TRANSIT_TOOL_SPECS),
                )
