from __future__ import annotations

import random
from datetime import timedelta

from shellmate.core.events import utcnow
from shellmate.core.models import Budget, Run, Task, Usage, new_id
from shellmate.core.policy import (
    compute_resume_at,
    gates_may_retry,
    should_retry,
)


def test_ids_are_prefixed_and_unique():
    a, b = new_id("run"), new_id("run")
    assert a.startswith("run_") and a != b


def test_usage_accumulates_and_budget_trips():
    u = Usage()
    u.add(tokens_in=100, tokens_out=200, cost_usd=1.5)
    u.add(cost_usd=1.0)
    assert (u.tokens_in, u.tokens_out) == (100, 200)
    b = Budget(max_cost_usd=2.0)
    assert b.exceeded_by(u) is not None
    assert Budget(max_cost_usd=10.0).exceeded_by(u) is None
    assert Budget(max_tokens=299).exceeded_by(u) is not None


def test_resume_at_prefers_announced_reset_plus_jitter():
    now = utcnow()
    reset = now + timedelta(hours=3)
    rng = random.Random(42)
    at = compute_resume_at(now, "anthropic", reset_at=reset, rng=rng)
    assert timedelta(seconds=30) <= (at - reset) <= timedelta(seconds=180)


def test_resume_at_falls_back_to_provider_window():
    now = utcnow()
    at = compute_resume_at(now, "anthropic", reset_at=None, rng=random.Random(1))
    assert at - now >= timedelta(hours=5)
    # stale reset_at in the past is ignored
    at2 = compute_resume_at(now, "mock", reset_at=now - timedelta(hours=1),
                            rng=random.Random(1))
    assert at2 > now


def test_retry_policies_respect_budgets():
    t = Task(project_id="p", title="t", prompt="do")
    r = Run(task_id=t.id, project_id="p", agent="mock")
    assert should_retry(r)  # attempt 1 of max 2
    r.attempt = 2
    assert not should_retry(r)
    assert gates_may_retry(r)
    r.gate_retries = 2
    assert not gates_may_retry(r)
