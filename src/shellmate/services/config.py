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

[telegram]
# token = "123456:ABC..."           # or set SHELLMATE_TELEGRAM_TOKEN
# allowed_chat_ids = [123456789]    # REQUIRED allowlist; empty = telegram disabled
"""


class TelegramConfig(BaseModel):
    token: str | None = None
    allowed_chat_ids: list[int] = Field(default_factory=list)

    def enabled(self) -> bool:
        return bool(self.token and self.allowed_chat_ids)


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
    resume_jitter_s: tuple[float, float] = (30.0, 180.0)
    log_level: str = "INFO"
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
    return cfg


def write_sample_config(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text(SAMPLE_CONFIG, encoding="utf-8")
