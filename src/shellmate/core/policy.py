"""Policies: pure decision logic for retries, quota waits, and gates."""

from __future__ import annotations

import random
from datetime import datetime, timedelta

from shellmate.core.models import Budget, Run

# Provider default quota windows, used when a limit event carries no reset_at.
DEFAULT_QUOTA_WINDOWS: dict[str, timedelta] = {
    "anthropic": timedelta(hours=5),
    "openai": timedelta(hours=5),
    "mock": timedelta(seconds=2),
}
FALLBACK_WINDOW = timedelta(hours=1)

RESUME_JITTER_RANGE_S = (30.0, 180.0)  # avoid the on-the-hour stampede


def compute_resume_at(observed_at: datetime, provider: str,
                      reset_at: datetime | None = None,
                      jitter_range_s: tuple[float, float] = RESUME_JITTER_RANGE_S,
                      rng: random.Random | None = None) -> datetime:
    """When to attempt resume after a limit event.

    Prefer the provider-announced reset time; else fall back to the provider's
    known window. Always add jitter.
    """
    base = reset_at if reset_at and reset_at > observed_at else (
        observed_at + DEFAULT_QUOTA_WINDOWS.get(provider, FALLBACK_WINDOW))
    r = rng or random
    return base + timedelta(seconds=r.uniform(*jitter_range_s))


# Failures no amount of retrying will fix — they need a human. Retrying these
# wastes attempts, spams notifications, and buries the real cause.
FATAL_ERROR_CLASSES = frozenset({
    "authentication_failed",   # expired login: `claude login`
    "budget_exceeded",         # the operator's own cap
    "sdk_missing",             # install the agent extra
})

# What the operator should actually do, per fatal class.
REMEDIES = {
    "authentication_failed": "the agent's login has expired — run `claude login` "
                             "on this machine, then: shellmate task submit ... again",
    "budget_exceeded": "raise the run budget or split the task into smaller ones",
    "sdk_missing": "install the agent's SDK: pip install 'shellmate[claude]'",
}


def is_fatal(error_class: str | None) -> bool:
    return (error_class or "") in FATAL_ERROR_CLASSES


def remedy_for(error_class: str | None) -> str | None:
    return REMEDIES.get(error_class or "")


def should_retry(run: Run) -> bool:
    """After a FAILED run: does the retry budget allow requeueing?"""
    return run.attempt < run.budget.max_attempts


def gates_may_retry(run: Run) -> bool:
    """After a gate failure: may we feed the failure back to the agent?"""
    return run.gate_retries < run.budget.max_gate_retries


def budget_violation(run: Run) -> str | None:
    return run.budget.exceeded_by(run.usage)


def default_budget() -> Budget:
    return Budget()
