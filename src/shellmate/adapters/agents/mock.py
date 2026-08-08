"""MockAgent: a scripted agent for tests, demos, and the contract suite.

Scenarios are lists of steps, e.g.::

    [{"output": "analyzing"}, {"usage": {"tokens_out": 50, "cost_usd": 0.01}},
     {"limit": {"reset_in": 0.5}},        # quota wall; session ends
     {"output": "back to work"}, {"done": "all done"}]

Interrupting steps (limit, question, error) end the session, exactly like a real
agent stream does. Progress through the scenario is persisted in a cursor file
inside the run's worktree, so resume — native or ledger-based, even from a fresh
adapter instance after a daemon crash — continues where the run left off.
A task prompt that is JSON with a "scenario" key overrides the default scenario,
which lets demos drive the full quota cycle through the normal CLI path.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

from shellmate.core.events import AgentEvent, utcnow
from shellmate.core.models import AgentRole
from shellmate.core.ports import AgentCapability, StartContext

CURSOR_FILE = ".shellmate/mock_cursor"

DEFAULT_SCENARIO: list[dict[str, Any]] = [
    {"output": "Starting work on the task."},
    {"usage": {"tokens_in": 100, "tokens_out": 200, "cost_usd": 0.01}},
    {"done": "Task completed."},
]

# A reviewer that never writes a verdict is not modelling a reviewer — it is
# modelling a crash, and the review loop would (correctly) escalate every task as
# "not converging". So the default depends on the role.
DEFAULT_REVIEW_SCENARIO: list[dict[str, Any]] = [
    {"output": "Reviewing the diff against the acceptance criteria."},
    {"review": {"verdict": "approved", "summary": "matches the acceptance criteria"}},
    {"done": "Review written."},
]


def _scenario_from_prompt(prompt: str) -> list[dict[str, Any]] | None:
    try:
        obj = json.loads(prompt)
    except (json.JSONDecodeError, TypeError):
        return None
    if isinstance(obj, dict) and isinstance(obj.get("scenario"), list):
        return obj["scenario"]
    return None


class MockSession:
    def __init__(self, adapter: MockAgentAdapter, ctx: StartContext,
                 scenario: list[dict[str, Any]]) -> None:
        self._adapter = adapter
        self._ctx = ctx
        self._scenario = scenario
        # Keyed by run, not by worktree: under Scrum orchestration many Runs share
        # one Task worktree, and a shared cursor would make the reviewer resume from
        # wherever the developer stopped. Resume within a run keeps the same id, so
        # the cursor's original purpose is untouched.
        self._cursor_path = Path(ctx.workdir) / f"{CURSOR_FILE}_{ctx.run.id}"
        self._cursor = self._load_cursor()
        self._session_id = f"mock-{ctx.task.id}-{self._cursor}"
        self._stopped = False
        self.received: list[str] = []  # send() inputs, for tests

    @property
    def session_id(self) -> str | None:
        return self._session_id

    def _load_cursor(self) -> int:
        try:
            return int(self._cursor_path.read_text().strip())
        except (OSError, ValueError):
            return 0

    def _save_cursor(self) -> None:
        self._cursor_path.parent.mkdir(parents=True, exist_ok=True)
        self._cursor_path.write_text(str(self._cursor))

    async def events(self) -> AsyncIterator[AgentEvent]:
        name = self._adapter.name
        yield AgentEvent.session_started(name, self._session_id, resumable=True)
        while self._cursor < len(self._scenario) and not self._stopped:
            step = dict(self._scenario[self._cursor])
            self._cursor += 1
            self._save_cursor()
            if "sleep" in step:
                await asyncio.sleep(float(step["sleep"]))
            elif "output" in step:
                yield AgentEvent.output(name, self._session_id, str(step["output"]))
            elif "review" in step:
                # Emulate a Reviewer agent writing its verdict file. `raw` lets a
                # test inject malformed output to prove the loop fails closed.
                spec = step["review"]
                target = Path(self._ctx.workdir) / ".shellmate" / "REVIEW.json"
                target.parent.mkdir(parents=True, exist_ok=True)
                if "raw" in spec:
                    target.write_text(str(spec["raw"]), encoding="utf-8")
                else:
                    target.write_text(json.dumps({
                        "verdict": spec.get("verdict", "approved"),
                        "summary": spec.get("summary", ""),
                        "findings": spec.get("findings", []),
                    }), encoding="utf-8")
                yield AgentEvent.tool_use(name, self._session_id, "Write",
                                          summary=".shellmate/REVIEW.json")
            elif "write" in step:
                # Produce real files, so tests and demos exercise real diffs.
                spec = step["write"]
                target = Path(self._ctx.workdir) / str(spec["path"])
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(str(spec.get("content", "")), encoding="utf-8")
                yield AgentEvent.tool_use(name, self._session_id, "Write",
                                          summary=str(spec["path"]))
            elif "tool" in step:
                yield AgentEvent.tool_use(name, self._session_id, str(step["tool"]),
                                          summary=str(step.get("summary", "")))
            elif "usage" in step:
                u = step["usage"]
                yield AgentEvent.usage(name, self._session_id,
                                       tokens_in=int(u.get("tokens_in", 0)),
                                       tokens_out=int(u.get("tokens_out", 0)),
                                       cost_usd=float(u.get("cost_usd", 0.0)))
            elif "progress" in step:
                yield AgentEvent.progress(name, self._session_id, str(step["progress"]))
            elif "limit" in step:
                spec = step["limit"] or {}
                reset_at = utcnow() + timedelta(seconds=float(spec.get("reset_in", 2.0)))
                yield AgentEvent.limit_reached(name, self._session_id, provider=self._adapter.provider,
                                               window=str(spec.get("window", "5h")),
                                               reset_at=reset_at, message="mock limit reached")
                yield AgentEvent.session_ended(name, self._session_id, reason="limit")
                return
            elif "question" in step:
                yield AgentEvent.question(name, self._session_id, str(step["question"]),
                                          options=step.get("options"))
                yield AgentEvent.session_ended(name, self._session_id, reason="question")
                return
            elif "error" in step:
                yield AgentEvent.error(name, self._session_id,
                                       error_class=str(step.get("error", "mock_error")),
                                       message=str(step.get("message", "")))
                yield AgentEvent.session_ended(name, self._session_id, reason="error")
                return
            elif "done" in step:
                yield AgentEvent.done(name, self._session_id, result=str(step["done"]))
                yield AgentEvent.session_ended(name, self._session_id, reason="done")
                return
        if not self._stopped:
            yield AgentEvent.done(name, self._session_id, result="scenario exhausted")
        yield AgentEvent.session_ended(name, self._session_id,
                                       reason="stopped" if self._stopped else "done")

    async def send(self, text: str) -> None:
        self.received.append(text)

    async def stop(self) -> None:
        self._stopped = True


class MockAgentAdapter:
    name = "mock"
    provider = "mock"
    capabilities = frozenset({
        AgentCapability.STRUCTURED_EVENTS,
        AgentCapability.NATIVE_RESUME,
        AgentCapability.REPORTS_USAGE,
        AgentCapability.DETECTS_LIMIT,
        AgentCapability.QUOTA_PROBE,
    })

    def __init__(self, default_scenario: list[dict[str, Any]] | None = None,
                 scenario_for: Any = None) -> None:
        self.default_scenario = default_scenario or DEFAULT_SCENARIO
        # Under Scrum orchestration the prompt is composed by ShellMate, not written
        # by the test, so a JSON prompt can no longer carry the scenario. This hook
        # lets a test choose one from the *context* — role, task, attempt — which is
        # how a real agent would differ anyway.
        self.scenario_for = scenario_for
        self.probe_ok = True
        self.sessions: list[MockSession] = []

    async def start(self, ctx: StartContext) -> MockSession:
        chosen = self.scenario_for(ctx) if self.scenario_for else None
        scenario = (ctx.extra.get("scenario")
                    or chosen
                    or _scenario_from_prompt(ctx.task.prompt)
                    or self._default_for(ctx))
        session = MockSession(self, ctx, scenario)
        self.sessions.append(session)
        return session

    def _default_for(self, ctx: StartContext) -> list[dict[str, Any]]:
        if self.default_scenario is not DEFAULT_SCENARIO:
            return self.default_scenario   # an explicit default always wins
        return (DEFAULT_REVIEW_SCENARIO if ctx.run.role is AgentRole.REVIEWER
                else DEFAULT_SCENARIO)

    async def probe(self) -> bool:
        return self.probe_ok
