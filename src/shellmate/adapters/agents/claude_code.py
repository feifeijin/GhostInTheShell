"""Claude Code adapter, built on the Claude Agent SDK (Python).

Design rules:
- The SDK import is lazy: the platform runs (and tests pass) without the SDK installed.
- Message normalization is a pure function over duck-typed message objects
  (dispatch on class name), so it is unit-testable with fakes and resilient to
  the SDK evolving around us.
- Limit detection is layered: structured signals first (RateLimitEvent status
  "rejected", AssistantMessage.error == "rate_limit", HTTP 429), then a regex
  pack over error text as the fallback of last resort. The regex pack is data.

v0.1 interaction model: one SDK ``query()`` stream per work stretch. Human answers
are delivered by resuming the session (``resume=session_id``) with the answer as
the next prompt — so ``send()`` into a live stream is intentionally unsupported.
"""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Any

from shellmate.core.events import AgentEvent, AgentEventType
from shellmate.core.ports import AgentCapability, StartContext

log = logging.getLogger(__name__)

# A verdict about how this stretch of work ended. The first one wins.
TERMINAL_EVENT_TYPES = frozenset({
    AgentEventType.DONE, AgentEventType.LIMIT_REACHED,
    AgentEventType.ERROR, AgentEventType.QUESTION,
})

# Fallback classification only. Structured signals take precedence. Data, not code:
# extend without touching logic.
LIMIT_PATTERNS = [
    re.compile(r"usage limit reached", re.I),
    re.compile(r"rate limit", re.I),
    re.compile(r"limit will reset", re.I),
    re.compile(r"quota .*exhaust", re.I),
]

# Auth failures arrive as prose in the result text with no HTTP status attached
# ("Failed to authenticate: OAuth session expired..."). Misreading one as a generic
# error makes the supervisor retry it — burning attempts on something only a human
# can fix. Data, not code.
AUTH_PATTERNS = [
    re.compile(r"failed to authenticate", re.I),
    re.compile(r"oauth session expired", re.I),
    re.compile(r"authentication_failed", re.I),
    re.compile(r"invalid api key", re.I),
    re.compile(r"please run .?claude login", re.I),
    re.compile(r"not logged in", re.I),
]

_WINDOW_NAMES = {"five_hour": "5h", "seven_day": "weekly", "seven_day_opus": "weekly-opus",
                 "seven_day_sonnet": "weekly-sonnet", "overage": "overage"}

# The one field of a tool call worth reading over someone's shoulder. `str(input)`
# would technically contain it, but a wall of dict repr scrolling past at one line
# per second tells you only that *something* is happening — which you already knew
# from the fact that lines are scrolling. Data, not code.
_TOOL_FIELDS: dict[str, tuple[str, ...]] = {
    "Read": ("file_path",), "Write": ("file_path",), "Edit": ("file_path",),
    "NotebookEdit": ("notebook_path",),
    "Bash": ("command",), "BashOutput": ("bash_id",),
    "Grep": ("pattern", "path"), "Glob": ("pattern", "path"),
    "WebFetch": ("url",), "WebSearch": ("query",),
    "Task": ("description",), "TodoWrite": (),
}
_FALLBACK_FIELDS = ("file_path", "path", "command", "pattern", "query", "url",
                    "description", "prompt")


def tool_summary(tool: str, raw_input: object) -> str:
    """One readable line for a tool call: what it touched, not how it was called."""
    if not isinstance(raw_input, dict):
        return str(raw_input)[:120]
    fields = _TOOL_FIELDS.get(tool)
    if fields is None:
        fields = _FALLBACK_FIELDS
    parts = [str(raw_input[f]) for f in fields
             if raw_input.get(f) not in (None, "", [], {})]
    if not parts:
        return ""
    text = " ".join(parts).replace("\n", " ")
    # Absolute paths inside a worktree are mostly the worktree. The tail is the
    # part that differs between one call and the next.
    if len(text) > 100 and "/" in text:
        text = "…" + text[-99:]
    return text[:120]


def looks_like_limit(text: str) -> bool:
    return any(p.search(text) for p in LIMIT_PATTERNS)


def looks_like_auth_failure(text: str) -> bool:
    return any(p.search(text) for p in AUTH_PATTERNS)


def normalize_message(msg: Any, agent: str, session_id: str | None) -> list[AgentEvent]:
    """Translate one SDK message into canonical AgentEvents. Pure; duck-typed."""
    kind = type(msg).__name__
    out: list[AgentEvent] = []

    if kind == "SystemMessage":
        if getattr(msg, "subtype", "") == "init":
            sid = (getattr(msg, "data", None) or {}).get("session_id")
            if sid:
                out.append(AgentEvent.session_started(agent, sid, resumable=True))

    elif kind == "AssistantMessage":
        for block in getattr(msg, "content", []) or []:
            bkind = type(block).__name__
            if bkind == "TextBlock":
                text = getattr(block, "text", "")
                if text:
                    out.append(AgentEvent.output(agent, session_id, text))
            elif bkind == "ToolUseBlock":
                tool = getattr(block, "name", "tool")
                raw_input = getattr(block, "input", None) or {}
                out.append(AgentEvent.tool_use(agent, session_id, tool,
                                               summary=tool_summary(tool, raw_input)))
        err = getattr(msg, "error", None)
        if err == "rate_limit":
            out.append(AgentEvent.limit_reached(agent, session_id, provider="anthropic",
                                                message="assistant error: rate_limit"))
        elif err:
            out.append(AgentEvent.error(agent, session_id, error_class=str(err)))

    elif kind == "RateLimitEvent":
        info = getattr(msg, "rate_limit_info", None)
        status = getattr(info, "status", None)
        window = _WINDOW_NAMES.get(getattr(info, "rate_limit_type", None) or "", "unknown")
        resets_at = getattr(info, "resets_at", None)
        reset_dt = (datetime.fromtimestamp(resets_at, tz=timezone.utc)
                    if isinstance(resets_at, (int, float)) else None)
        if status == "rejected":
            out.append(AgentEvent.limit_reached(agent, session_id, provider="anthropic",
                                                window=window, reset_at=reset_dt,
                                                message="rate limit rejected"))
        elif status == "allowed_warning":
            util = getattr(info, "utilization", None)
            pct = f"{util * 100:.0f}%" if isinstance(util, (int, float)) else "high"
            out.append(AgentEvent.progress(agent, session_id,
                                           f"quota warning: {window} window at {pct}"))

    elif kind == "ResultMessage":
        usage = getattr(msg, "usage", None) or {}
        cost = getattr(msg, "total_cost_usd", None) or 0.0
        if usage or cost:
            out.append(AgentEvent.usage(agent, session_id,
                                        tokens_in=int(usage.get("input_tokens", 0)),
                                        tokens_out=int(usage.get("output_tokens", 0)),
                                        cost_usd=float(cost)))
        subtype = getattr(msg, "subtype", "")
        is_error = bool(getattr(msg, "is_error", False))
        result_text = getattr(msg, "result", None) or ""
        errors = getattr(msg, "errors", None) or []
        api_status = getattr(msg, "api_error_status", None)
        combined = " ".join([result_text, *[str(e) for e in errors]])

        if api_status == 429 or looks_like_limit(combined):
            ev = AgentEvent.limit_reached(agent, session_id, provider="anthropic",
                                          message=combined[:500])
            ev.data["api_error_status"] = api_status
            out.append(ev)
        elif subtype == "success" and not is_error:
            out.append(AgentEvent.done(agent, session_id, result=result_text))
        else:
            # is_error with subtype "success" means the agent loop finished but the
            # final API call failed; api_error_status is then the only real clue
            # (401/403 auth, 429 quota, 5xx upstream). Surface it — a bare
            # "error result: success" is undiagnosable.
            klass = subtype or "unknown"
            if api_status in (401, 403) or looks_like_auth_failure(combined):
                klass = "authentication_failed"
            elif isinstance(api_status, int) and api_status >= 500:
                klass = "upstream_error"
            ev = AgentEvent.error(agent, session_id, error_class=klass,
                                  message=(combined or f"API status {api_status}")[:500])
            ev.data["api_error_status"] = api_status
            out.append(ev)
    return out


class ClaudeSession:
    def __init__(self, adapter: ClaudeCodeAdapter, ctx: StartContext) -> None:
        self._adapter = adapter
        self._ctx = ctx
        self._session_id: str | None = ctx.resume_session_id
        self._stopped = False

    @property
    def session_id(self) -> str | None:
        return self._session_id

    def _build_options(self) -> Any:
        from claude_agent_sdk import ClaudeAgentOptions  # lazy

        extra = self._ctx.extra
        system_append = extra.get("system_append")
        system_prompt: Any = None
        if system_append:
            system_prompt = {"type": "preset", "preset": "claude_code", "append": system_append}
        budget = self._ctx.run.budget
        remaining_usd = None
        if budget.max_cost_usd is not None:
            remaining_usd = max(0.5, budget.max_cost_usd - self._ctx.run.usage.cost_usd)
        return ClaudeAgentOptions(
            cwd=self._ctx.workdir,
            resume=self._ctx.resume_session_id,
            system_prompt=system_prompt,
            permission_mode=extra.get("permission_mode", "acceptEdits"),
            model=extra.get("model"),
            max_budget_usd=remaining_usd,
            env=extra.get("env", {}),
        )

    async def events(self) -> AsyncIterator[AgentEvent]:
        agent = self._adapter.name
        try:
            from claude_agent_sdk import query
        except ImportError:
            yield AgentEvent.error(agent, self._session_id, error_class="sdk_missing",
                                   message="claude-agent-sdk not installed; "
                                           "pip install 'shellmate[claude]'")
            yield AgentEvent.session_ended(agent, self._session_id, reason="sdk_missing")
            return
        terminal_seen = False
        try:
            async for msg in query(prompt=self._ctx.instructions, options=self._build_options()):
                if self._stopped:
                    break
                for ev in normalize_message(msg, agent, self._session_id):
                    if ev.session_id and self._session_id is None:
                        self._session_id = ev.session_id
                    elif ev.session_id is None:
                        ev.session_id = self._session_id
                    if ev.type in TERMINAL_EVENT_TYPES:
                        terminal_seen = True
                    yield ev
        except Exception as exc:  # noqa: BLE001 - normalize every failure into the taxonomy
            # The SDK reports an error result twice: once as a ResultMessage on the
            # stream (which we have already classified — possibly as limit.reached),
            # and again as a trailing exception when the CLI exits non-zero. Emitting
            # a second, vaguer event here would overwrite a correct classification and
            # turn a quota pause into a hard failure. Once we have a verdict, keep it.
            if terminal_seen:
                log.debug("suppressing trailing SDK exception after terminal event: %s", exc)
            else:
                text = str(exc)
                if looks_like_limit(text):
                    yield AgentEvent.limit_reached(agent, self._session_id,
                                                   provider="anthropic", message=text[:500])
                else:
                    yield AgentEvent.error(agent, self._session_id,
                                           error_class=type(exc).__name__,
                                           message=text[:500])
        yield AgentEvent.session_ended(agent, self._session_id, reason="stream_closed")

    async def send(self, text: str) -> None:
        raise NotImplementedError(
            "claude-code v0.1 delivers input by resuming the session with a new prompt")

    async def stop(self) -> None:
        self._stopped = True


class ClaudeCodeAdapter:
    name = "claude-code"
    provider = "anthropic"
    capabilities = frozenset({
        AgentCapability.STRUCTURED_EVENTS,
        AgentCapability.NATIVE_RESUME,
        AgentCapability.REPORTS_USAGE,
        AgentCapability.DETECTS_LIMIT,
    })

    async def start(self, ctx: StartContext) -> ClaudeSession:
        return ClaudeSession(self, ctx)

    async def probe(self) -> bool:
        return True  # no QUOTA_PROBE capability: scheduler trusts reset_at + jitter
