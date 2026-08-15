"""Layered configuration: defaults -> TOML file -> environment overrides."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from pydantic import BaseModel, Field

from shellmate.core.models import Budget, SprintBudget

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - exercised on 3.10 CI
    import tomli as tomllib

ENV_CONFIG = "SHELLMATE_CONFIG"
ENV_TG_TOKEN = "SHELLMATE_TELEGRAM_TOKEN"
ENV_API_TOKEN = "SHELLMATE_API_TOKEN"

DEFAULT_LOCATIONS = [
    Path("./shellmate.toml"),
    Path.home() / ".config" / "shellmate" / "config.toml",
]

SAMPLE_CONFIG = """\
# ShellMate configuration
data_dir = "~/.local/share/shellmate"
max_concurrent = 2
log_level = "INFO"

# Unattended agents: "acceptEdits" is the safer default; "bypassPermissions"
# removes all friction and all guardrails. Choose deliberately.
permission_mode = "acceptEdits"

[budget]
# What unattended work may spend. Unset means unlimited, which is a choice rather
# than a default — an agent that runs while you sleep has no other reason to stop.
#
# A task ceiling covers every run the task spawns: developer, reviewer, each gate
# retry, each resume after a quota wall. Hitting it stops that task and tells you;
# the branch and every checkpoint survive, so you can raise the ceiling and resume.
max_tokens = 400_000               # per task
# max_cost_usd = 5.00              # per task, at list API prices
# run_max_tokens = 150_000         # one agent session; keep below the task ceiling
# sprint_max_tokens = 2_000_000    # reaching this pauses dispatch, not work in flight
# sprint_max_cost_usd = 25.00

[scrum]
# Off by default. Set a provider to let ShellMate run a whole sprint: it reads the
# sprint from your tracker every few seconds and executes it. It never writes your
# planning back — priority, scope and ordering stay yours.
# provider = "file"                 # reads .shellmate/sprint.yaml in each project
# mode = "solo"                     # "team" refuses to reply or merge on your behalf
# max_concurrent_tasks = 2          # parallel tasks burn quota in parallel too

[identity]
# Anyone your channels let through can steer runs (pause/resume/cancel/answer),
# which is what the allowlist meant before roles existed. Queueing NEW work is
# separate, because a prompt is an instruction to an agent with write access.
# default_role = "operator"          # observer | operator | author
# [identity.roles]
# "telegram:123456789" = "author"    # this person may queue work from chat

# Saved prompts, so the chat command stays short: `task myapp /bug it 500s on save`
# [templates.bug]
# title = "Bug"
# prompt = "Reproduce and fix this bug, then add a regression test.\\n\\n{subject}"
# priority = 10

[api]
# REST + WebSocket, for your own products and webhooks. Loopback-only unless you
# set a token; reach it remotely over SSH or Tailscale rather than exposing it.
enabled = false
host = "127.0.0.1"
port = 8787
# token = "..."                     # or set SHELLMATE_API_TOKEN

[telegram]
# token = "123456:ABC..."           # or set SHELLMATE_TELEGRAM_TOKEN
# allowed_chat_ids = [123456789]    # REQUIRED allowlist; empty = telegram disabled
"""


class TelegramConfig(BaseModel):
    token: str | None = None
    allowed_chat_ids: list[int] = Field(default_factory=list)

    def enabled(self) -> bool:
        return bool(self.token and self.allowed_chat_ids)


class ApiConfig(BaseModel):
    """REST/WebSocket API. Loopback-only by default; a token is required to leave it."""

    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 8787
    token: str | None = None

    def is_loopback(self) -> bool:
        return self.host in {"127.0.0.1", "::1", "localhost"}

    def validate_exposure(self) -> str | None:
        """Refuse to listen off-loopback without a token. Returns an error message."""
        if self.enabled and not self.is_loopback() and not self.token:
            return (f"api.host is {self.host} (not loopback) but api.token is unset — "
                    "set a token, or bind to 127.0.0.1 and reach it over SSH/Tailscale")
        return None


class ScrumConfig(BaseModel):
    """Sprint orchestration. Off unless ``provider`` is set — without it ShellMate
    behaves exactly as v0.1: a task queue you feed by hand."""

    provider: str | None = None       # "file" today; "azure_devops" in Phase K
    tick_s: float = 5.0
    mode: str = "solo"                # "team" refuses to reply or merge on your behalf
    max_concurrent_tasks: int = 2
    # Writing status back is opt-in and narrow: execution facts only, never scope.
    report_status: bool = False

    def enabled(self) -> bool:
        return bool(self.provider)


class IdentityConfig(BaseModel):
    """Who may do what on the chat surfaces. See services/identity.py."""

    default_role: str = "operator"
    roles: dict[str, str] = Field(default_factory=dict)


class BudgetConfig(BaseModel):
    """Ceilings on what unattended work may spend.

    ShellMate shipped with none of these set, on the theory that a ceiling is a
    policy choice and the tool should not guess. That was wrong in a specific way:
    the thing being metered is an agent that runs while you sleep, and "no ceiling"
    is not a neutral default — it is the most expensive one. A first sprint hit the
    quota wall twice on a task that a human ran to completion in one sitting.

    Three scopes, deliberately:

    - ``max_tokens`` / ``max_cost_usd`` cap **one task**, summed across every Run it
      spawns: the developer, the reviewer, each gate retry, each resume after a
      quota wall. This is the number people mean by "what did this task cost".
    - ``run_*`` cap a single agent session. Lower than the task cap by design — one
      session going strange should stop before it eats the whole task's allowance.
    - ``sprint_*`` cap the sprint. Reaching it pauses *dispatch*; work already
      started is allowed to finish, because killing something already paid for to
      save money is the wrong trade.

    Setting a scope to ``None`` leaves it unlimited. That remains possible, and
    remains a choice you have to make in writing.
    """

    max_tokens: int | None = None
    max_cost_usd: float | None = None
    run_max_tokens: int | None = None
    run_max_cost_usd: float | None = None
    sprint_max_tokens: int | None = None
    sprint_max_cost_usd: float | None = None
    # Retry ceilings were already per-Run and already enforced; they live here now
    # so every "how much may this spend" knob is in one place.
    max_attempts: int = 2
    max_gate_retries: int = 2

    def run_budget(self, *, max_tokens: int | None = None,
                   max_cost_usd: float | None = None) -> Budget:
        """The ceiling for one agent session.

        A per-task override passed here applies to the session too: asking for a
        task cap of 50k while a stale 200k run cap sits underneath it would let a
        single session outspend the task it belongs to.
        """
        return Budget(
            max_tokens=max_tokens if max_tokens is not None else (
                self.run_max_tokens if self.run_max_tokens is not None else self.max_tokens),
            max_cost_usd=max_cost_usd if max_cost_usd is not None else (
                self.run_max_cost_usd if self.run_max_cost_usd is not None
                else self.max_cost_usd),
            max_attempts=self.max_attempts,
            max_gate_retries=self.max_gate_retries,
        )

    def task_budget(self, *, max_tokens: int | None = None,
                    max_cost_usd: float | None = None) -> Budget:
        """The ceiling across every Run belonging to one task."""
        return Budget(
            max_tokens=max_tokens if max_tokens is not None else self.max_tokens,
            max_cost_usd=max_cost_usd if max_cost_usd is not None else self.max_cost_usd,
            max_attempts=self.max_attempts,
            max_gate_retries=self.max_gate_retries,
        )

    def sprint_budget(self) -> SprintBudget:
        return SprintBudget(max_tokens=self.sprint_max_tokens,
                            max_cost_usd=self.sprint_max_cost_usd)

    def describe(self) -> str:
        """One line, for `shellmate status` — an unset ceiling should be visible."""
        def fmt(tokens: int | None, cost: float | None) -> str:
            parts = []
            if tokens is not None:
                parts.append(f"{tokens:,} tok")
            if cost is not None:
                parts.append(f"${cost:.2f}")
            return " / ".join(parts) if parts else "unlimited"
        return (f"task {fmt(self.max_tokens, self.max_cost_usd)}"
                f" · run {fmt(self.run_budget().max_tokens, self.run_budget().max_cost_usd)}"
                f" · sprint {fmt(self.sprint_max_tokens, self.sprint_max_cost_usd)}")


class Config(BaseModel):
    data_dir: str = "~/.local/share/shellmate"
    max_concurrent: int = 2
    tick_s: float = 1.0
    poll_interval_s: float = 2.0
    event_wait_timeout_s: float = 20.0
    periodic_checkpoint_s: float = 900.0
    gate_timeout_s: float = 600.0
    permission_mode: str = "acceptEdits"
    # Publishing is opt-in twice: a provider here, and publish=true per project.
    publish_provider: str | None = "github"
    # How often to ask the code host about a published run's CI. A minute is plenty:
    # builds take minutes, and every poll is an API call against someone's rate limit.
    ci_poll_s: float = 60.0
    scrum: ScrumConfig = Field(default_factory=lambda: ScrumConfig())
    identity: IdentityConfig = Field(default_factory=lambda: IdentityConfig())
    budget: BudgetConfig = Field(default_factory=lambda: BudgetConfig())
    # Saved prompts, so the useful chat command is short: `task myapp /bug it 500s`.
    templates: dict[str, dict] = Field(default_factory=dict)
    resume_jitter_s: tuple[float, float] = (30.0, 180.0)
    log_level: str = "INFO"
    api: ApiConfig = Field(default_factory=lambda: ApiConfig())
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)

    # -- derived paths -----------------------------------------------------
    @property
    def data_path(self) -> Path:
        return Path(self.data_dir).expanduser()

    @property
    def db_path(self) -> str:
        return str(self.data_path / "shellmate.db")

    @property
    def transcripts_dir(self) -> str:
        return str(self.data_path / "transcripts")

    @property
    def worktrees_dir(self) -> str:
        return str(self.data_path / "worktrees")

    @property
    def log_file(self) -> str:
        return str(self.data_path / "logs" / "daemon.jsonl")


def config_path(explicit: str | None = None) -> Path | None:
    if explicit:
        return Path(explicit).expanduser()
    env = os.environ.get(ENV_CONFIG)
    if env:
        return Path(env).expanduser()
    for candidate in DEFAULT_LOCATIONS:
        if candidate.exists():
            return candidate
    return None


def load_config(explicit: str | None = None) -> Config:
    path = config_path(explicit)
    raw: dict = {}
    if path and path.exists():
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    cfg = Config.model_validate(raw)
    env_token = os.environ.get(ENV_TG_TOKEN)
    if env_token:
        cfg.telegram.token = env_token
    env_api = os.environ.get(ENV_API_TOKEN)
    if env_api:
        cfg.api.token = env_api
    return cfg


def write_sample_config(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text(SAMPLE_CONFIG, encoding="utf-8")
