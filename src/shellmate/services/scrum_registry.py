"""Choosing a ScrumProvider by name, and letting third parties add their own.

Deliberately tiny. The built-ins are a dict, and everything else comes from the
``shellmate.scrum_providers`` entry-point group — so a Jira or Linear adapter is a
`pip install` away and needs no change here. That is the plugin promise from
ARCHITECTURE.md §4 applied to the newest port.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from shellmate.adapters.scrum.azure_devops import AzureDevOpsScrumProvider
from shellmate.adapters.scrum.file import FileScrumProvider
from shellmate.core.scrum import ScrumProvider

log = logging.getLogger(__name__)

BUILTIN: dict[str, Callable[[], ScrumProvider]] = {
    "file": FileScrumProvider,
    "azure_devops": AzureDevOpsScrumProvider,
}

ENTRY_POINT_GROUP = "shellmate.scrum_providers"


def make_scrum_provider(name: str | None) -> ScrumProvider | None:
    """Build a provider by name, or None if nothing answers to it."""
    if not name:
        return None
    factory = BUILTIN.get(name)
    if factory is not None:
        return factory()
    return _from_entry_points(name)


def _from_entry_points(name: str) -> ScrumProvider | None:
    try:
        from importlib.metadata import entry_points
    except ImportError:  # pragma: no cover - Python < 3.8 only
        return None
    for entry in entry_points(group=ENTRY_POINT_GROUP):
        if entry.name != name:
            continue
        try:
            return entry.load()()
        except Exception:  # noqa: BLE001 - a broken plugin must not kill the daemon
            log.exception("scrum provider plugin %r failed to load", name)
            return None
    return None


def available_names() -> list[str]:
    names = list(BUILTIN)
    try:
        from importlib.metadata import entry_points
        names += [e.name for e in entry_points(group=ENTRY_POINT_GROUP)]
    except Exception:  # noqa: BLE001
        pass
    return sorted(set(names))
