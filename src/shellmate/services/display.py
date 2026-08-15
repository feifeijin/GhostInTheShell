"""How numbers are shown to a person.

One module, because the alternative is what we had: four call sites each formatting
cost their own way, three of them wrong in the same way.

**The cost problem.** ShellMate reports `$1.60` for a run. On a Claude Pro or Max
subscription that number is *not* a bill — nothing was charged, and the operator's
actual scarce resource was the five-hour quota window, not dollars. Printing a bare
`$1.60` to a subscriber is a small lie that produces a real moment of alarm, which is
exactly the feedback that produced this module.

So: **tokens are the headline, dollars are a parenthetical estimate, and the estimate
says what it is.** An operator on API billing still gets the number they need; an
operator on a subscription is not told they owe money they do not owe.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from shellmate.core.models import Usage


def tokens(usage: Usage) -> int:
    return usage.tokens_in + usage.tokens_out


def usage_short(usage: Usage) -> str:
    """One-line usage for lists and notifications: `12.4k tokens (~$1.60)`."""
    total = tokens(usage)
    if not total and not usage.cost_usd:
        return "no usage recorded"
    text = f"{_thousands(total)} tokens"
    if usage.cost_usd:
        text += f" (~${usage.cost_usd:.2f})"
    return text


def usage_long(usage: Usage) -> str:
    """Full usage for `run show`, where there is room to be honest about the caveat."""
    total = tokens(usage)
    lines = [f"{total:,} tokens  (in {usage.tokens_in:,} / out {usage.tokens_out:,})"]
    if usage.cost_usd:
        lines.append(f"≈ ${usage.cost_usd:.2f} at list API prices — an estimate. "
                     f"On a Claude subscription this is quota, not a bill.")
    return "\n          ".join(lines)


def _thousands(n: int) -> str:
    if n < 1000:
        return str(n)
    if n < 1_000_000:
        return f"{n / 1000:.1f}k".replace(".0k", "k")
    return f"{n / 1_000_000:.1f}M".replace(".0M", "M")


def duration(seconds: float) -> str:
    """`2h 14m`, `45s`, `3d 4h` — the granularity a person actually reads."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, secs = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m" if secs < 10 else f"{minutes}m {secs}s"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h" if minutes == 0 else f"{hours}h {minutes}m"
    days, hours = divmod(hours, 24)
    return f"{days}d" if hours == 0 else f"{days}d {hours}h"


def ago(when: datetime | None, now: datetime | None = None) -> str:
    if when is None:
        return "never"
    from shellmate.core.events import utcnow
    delta = (now or utcnow()) - when
    if delta < timedelta(seconds=90):
        return "just now"
    return duration(delta.total_seconds()) + " ago"


def until(when: datetime | None, now: datetime | None = None) -> str:
    if when is None:
        return "-"
    from shellmate.core.events import utcnow
    delta = when - (now or utcnow())
    if delta.total_seconds() <= 0:
        return "now"
    return "in " + duration(delta.total_seconds())


# Which field of each event kind is the one a person scanning the log wants. The
# alternative is `str(data)` — a dict repr, truncated mid-key, that tells you only
# that something happened, which you already knew from the line existing.
_EVENT_FIELDS: dict[str, tuple[str, ...]] = {
    "agent.tool.use": ("tool", "summary"),
    "agent.progress": ("summary",),
    "agent.done": ("result",),
    "agent.error": ("error_class", "message"),
    "agent.question": ("prompt",),
    "agent.limit.reached": ("window", "reset_at"),
    "agent.output": ("text",),
    "agent.session.started": ("resumable",),
    "agent.session.ended": (),
    "agent.permission.request": ("action", "risk"),
    "agent.usage": (),                       # handled below: it is arithmetic
    "run.state_changed": ("from", "to", "note"),
    "run.created": ("role", "title", "agent"),
    "command.received": ("verb",),
    "task.state_changed": ("to", "note"),
    "task.discovered": ("external_task_id", "title"),
    "task.drift": ("external_task_id", "detail"),
    "human.intervention.required": ("reason", "detail"),
    "human.intervention.resolved": ("reason",),
    "checkpoint.saved": ("reason",),
    "gate.result": ("passed", "command"),
    "run.published": ("pr_url", "branch"),
    "run.publish_failed": ("error_class", "message"),
    "review.completed": ("verdict", "findings"),
    "sprint.progress": ("done", "total"),
}


def event_summary(kind: str, data: dict) -> str:
    """One readable line for an event, or "" when there is nothing worth saying."""
    if kind == "agent.usage":
        total = int(data.get("tokens_in", 0)) + int(data.get("tokens_out", 0))
        cost = float(data.get("cost_usd", 0.0))
        return f"{_thousands(total)} tokens" + (f" (~${cost:.2f})" if cost else "")

    fields = _EVENT_FIELDS.get(kind)
    if fields is None:
        # An event kind nobody has curated yet. Showing the payload beats showing
        # nothing, and the mess is a prompt to add it above.
        return " ".join(f"{k}={v}" for k, v in data.items() if v not in (None, "", []))
    parts = [str(data[f]) for f in fields if data.get(f) not in (None, "", [], {})]
    return "  ".join(parts).replace("\n", " ")
