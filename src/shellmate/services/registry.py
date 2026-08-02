"""Agent registry: the seam where Claude Code becomes 'just one plugin'.

Built-ins are registered explicitly by the daemon; ``load_entry_points`` extends
the registry with any installed third-party adapters (group ``shellmate.agents``).
"""

from __future__ import annotations

import logging

from shellmate.core.ports import AgentAdapter

log = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "shellmate.agents"


class AgentRegistry:
    def __init__(self) -> None:
        self._agents: dict[str, AgentAdapter] = {}

    def register(self, adapter: AgentAdapter) -> None:
        self._agents[adapter.name] = adapter

    def get(self, name: str) -> AgentAdapter:
        try:
            return self._agents[name]
        except KeyError:
            raise KeyError(
                f"no agent adapter named '{name}' (installed: {sorted(self._agents)})"
            ) from None

    def names(self) -> list[str]:
        return sorted(self._agents)

    def load_entry_points(self) -> None:
        try:
            from importlib.metadata import entry_points
            for ep in entry_points(group=ENTRY_POINT_GROUP):
                if ep.name in self._agents:
                    continue  # built-ins win; third parties may not shadow them
                try:
                    self.register(ep.load()())
                    log.info("loaded agent plugin '%s' from %s", ep.name, ep.value)
                except Exception:  # noqa: BLE001
                    log.exception("failed to load agent plugin '%s'", ep.name)
        except Exception:  # noqa: BLE001 - plugin discovery must never kill the daemon
            log.exception("entry-point scan failed")
