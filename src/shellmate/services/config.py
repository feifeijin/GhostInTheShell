"""Layered configuration: defaults -> TOML file -> environment overrides."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from pydantic import BaseModel, Field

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
