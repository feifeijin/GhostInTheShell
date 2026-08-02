"""Unit tests for the Claude adapter's pure normalization layer.

Fakes mimic the SDK dataclasses by class name + attributes — no SDK required.
"""

from __future__ import annotations

from datetime import datetime, timezone

from shellmate.adapters.agents.claude_code import looks_like_limit, normalize_message
from shellmate.core.events import AgentEventType


class TextBlock:
    def __init__(self, text): self.text = text


class ToolUseBlock:
    def __init__(self, name, input):
        self.name = name
        self.input = input


class SystemMessage:
    def __init__(self, subtype, data):
        self.subtype = subtype
        self.data = data


class AssistantMessage:
    def __init__(self, content, error=None):
        self.content = content
        self.error = error


class RateLimitInfo:
    def __init__(self, status, resets_at=None, rate_limit_type=None, utilization=None):
        self.status = status
        self.resets_at = resets_at
        self.rate_limit_type = rate_limit_type
        self.utilization = utilization


class RateLimitEvent:
    def __init__(self, info): self.rate_limit_info = info


class ResultMessage:
    def __init__(self, subtype="success", is_error=False, result=None, usage=None,
                 total_cost_usd=None, errors=None, api_error_status=None, session_id="s"):
        self.subtype = subtype
        self.is_error = is_error
        self.result = result
        self.usage = usage
        self.total_cost_usd = total_cost_usd
        self.errors = errors
        self.api_error_status = api_error_status
        self.session_id = session_id


def test_init_system_message_starts_session():
    evs = normalize_message(SystemMessage("init", {"session_id": "abc-123"}), "claude-code", None)
    assert evs[0].type is AgentEventType.SESSION_STARTED
    assert evs[0].session_id == "abc-123"
    assert evs[0].data["resumable"] is True


def test_assistant_text_and_tools():
    msg = AssistantMessage([TextBlock("hello"), ToolUseBlock("Bash", {"command": "ls"})])
    evs = normalize_message(msg, "claude-code", "s")
    assert [e.type for e in evs] == [AgentEventType.OUTPUT, AgentEventType.TOOL_USE]
    assert evs[1].data["tool"] == "Bash"


def test_assistant_rate_limit_error_is_limit_event():
    evs = normalize_message(AssistantMessage([], error="rate_limit"), "claude-code", "s")
    assert evs[-1].type is AgentEventType.LIMIT_REACHED


def test_rate_limit_rejected_with_reset_timestamp():
    ts = int(datetime(2026, 7, 19, 3, 0, tzinfo=timezone.utc).timestamp())
    info = RateLimitInfo("rejected", resets_at=ts, rate_limit_type="five_hour")
    evs = normalize_message(RateLimitEvent(info), "claude-code", "s")
    assert evs[0].type is AgentEventType.LIMIT_REACHED
    assert evs[0].data["window"] == "5h"
    assert evs[0].reset_at() == datetime(2026, 7, 19, 3, 0, tzinfo=timezone.utc)


def test_rate_limit_warning_is_progress_not_limit():
    info = RateLimitInfo("allowed_warning", utilization=0.85, rate_limit_type="seven_day")
    evs = normalize_message(RateLimitEvent(info), "claude-code", "s")
    assert evs[0].type is AgentEventType.PROGRESS
    assert "85%" in evs[0].data["summary"]


def test_result_success_yields_usage_then_done():
    msg = ResultMessage(result="all good", usage={"input_tokens": 10, "output_tokens": 20},
                        total_cost_usd=0.42)
    evs = normalize_message(msg, "claude-code", "s")
    assert [e.type for e in evs] == [AgentEventType.USAGE, AgentEventType.DONE]
    assert evs[0].data["cost_usd"] == 0.42
    assert evs[1].data["result"] == "all good"


def test_result_429_is_limit():
    msg = ResultMessage(subtype="success", is_error=True, api_error_status=429, result="")
    evs = normalize_message(msg, "claude-code", "s")
    assert evs[-1].type is AgentEventType.LIMIT_REACHED


def test_result_limit_text_fallback_regex():
    msg = ResultMessage(subtype="error_during_execution", is_error=True, result=None,
                        errors=["Claude usage limit reached. Your limit will reset at 3am"])
    evs = normalize_message(msg, "claude-code", "s")
    assert evs[-1].type is AgentEventType.LIMIT_REACHED


def test_result_other_errors_are_errors():
    msg = ResultMessage(subtype="error_max_turns", is_error=True, errors=["max turns hit"])
    evs = normalize_message(msg, "claude-code", "s")
    assert evs[-1].type is AgentEventType.ERROR
    assert evs[-1].data["error_class"] == "error_max_turns"


def test_error_result_with_success_subtype_surfaces_api_status():
    """The real-world failure: is_error=True with subtype 'success' carries no text.

    Without api_error_status the operator sees 'error result: success' and cannot
    tell an expired login from a quota wall.
    """
    msg = ResultMessage(subtype="success", is_error=True, result="", api_error_status=401)
    ev = normalize_message(msg, "claude-code", "s")[-1]
    assert ev.type is AgentEventType.ERROR
    assert ev.data["error_class"] == "authentication_failed"
    assert ev.data["api_error_status"] == 401

    ev5 = normalize_message(
        ResultMessage(subtype="success", is_error=True, api_error_status=503),
        "claude-code", "s")[-1]
    assert ev5.data["error_class"] == "upstream_error"


def test_429_result_is_a_limit_not_an_error():
    msg = ResultMessage(subtype="success", is_error=True, api_error_status=429)
    ev = normalize_message(msg, "claude-code", "s")[-1]
    assert ev.type is AgentEventType.LIMIT_REACHED
    assert ev.data["api_error_status"] == 429


def test_auth_failure_detected_from_prose_without_status_code():
    """The exact real-world payload: no api_error_status, message only in result."""
    msg = ResultMessage(
        subtype="success", is_error=True,
        result="Failed to authenticate: OAuth session expired and could not be refreshed")
    ev = normalize_message(msg, "claude-code", "s")[-1]
    assert ev.type is AgentEventType.ERROR
    assert ev.data["error_class"] == "authentication_failed"


def test_limit_regex_pack():
    assert looks_like_limit("Your usage limit reached for today")
    assert looks_like_limit("API rate limit exceeded")
    assert not looks_like_limit("committed 3 files")
