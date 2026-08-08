"""Who is allowed to do what, across every surface (ARCHITECTURE.md §15.3).

Until now the answer was "whoever can reach the daemon", and that was defensible:
the only inbound verbs *steered* work a human had already queued from a trusted
terminal. Queueing work from chat changes the question, because a prompt is an
instruction to an agent with write access to a repository. A Telegram allowlist
alone is not an authorisation model — it is a single flat trust level.

So: three roles, one function, and no more.

    OBSERVER   read anything            status · tasks · runs · help
    OPERATOR   steer existing work      + pause · resume · cancel · answer   (default)
    AUTHOR     create new work          + task

The split that matters is the last one. **Steering work someone already approved is
categorically different from creating it.** An OPERATOR who is compromised can stop
your sprint, which is annoying; an AUTHOR who is compromised can tell an agent with
repository write access to do anything at all.

The default is OPERATOR rather than OBSERVER, deliberately. A channel's allowlist
already meant "I trust this person to steer my runs" in v0.1; silently downgrading
that on upgrade would break working setups for no security gain, since the new
capability — and the only one worth gating — is `task`.

Why not per-project ACLs, groups, or a policy language: because there is one
operator today, and a permission system nobody can hold in their head is a
permission system that gets switched off. Three roles fit in a sentence. When a
second real user exists, this file is the place that changes.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import Enum

log = logging.getLogger(__name__)


class Role(str, Enum):
    OBSERVER = "observer"
    OPERATOR = "operator"
    AUTHOR = "author"

    def rank(self) -> int:
        return {Role.OBSERVER: 0, Role.OPERATOR: 1, Role.AUTHOR: 2}[self]

    def allows(self, needed: Role) -> bool:
        return self.rank() >= needed.rank()


#: What each verb costs. A verb missing from this map is denied rather than allowed
#: — a new command must state its own requirement, or it does not run.
VERB_ROLE: dict[str, Role] = {
    "help": Role.OBSERVER,
    "status": Role.OBSERVER,
    "tasks": Role.OBSERVER,
    "runs": Role.OBSERVER,
    "show": Role.OBSERVER,
    "needs": Role.OBSERVER,
    "pause": Role.OPERATOR,
    "resume": Role.OPERATOR,
    "cancel": Role.OPERATOR,
    "answer": Role.OPERATOR,
    "task": Role.AUTHOR,
}


@dataclass(frozen=True)
class Principal:
    """An authenticated sender, as the channel identified them."""

    channel: str
    sender: str
    role: Role = Role.OBSERVER

    @property
    def key(self) -> str:
        return f"{self.channel}:{self.sender}"

    def may(self, verb: str) -> bool:
        needed = VERB_ROLE.get(verb)
        if needed is None:
            return False
        return self.role.allows(needed)


class Denied(PermissionError):
    """The sender is known but not permitted. The message is shown to them."""


@dataclass
class IdentityPolicy:
    """Channel identity → role.

    ``local`` covers the CLI and is AUTHOR: someone with a shell on the box can
    already do anything, so pretending otherwise would be security theatre.
    """

    roles: dict[str, Role] = field(default_factory=dict)
    #: OPERATOR, not OBSERVER. A channel's allowlist already means "I trust this
    #: person to steer my runs" — that is what it meant in v0.1, and quietly
    #: downgrading it on upgrade would break working deployments to no benefit.
    #: The genuinely new capability is `task`, and that stays closed.
    default_role: Role = Role.OPERATOR
    #: Surfaces that are already as privileged as the machine itself.
    trusted_channels: frozenset[str] = frozenset({"cli", "console"})

    def principal(self, channel: str, sender: str) -> Principal:
        if channel in self.trusted_channels:
            return Principal(channel, sender, Role.AUTHOR)
        role = (self.roles.get(f"{channel}:{sender}")
                or self.roles.get(str(sender))
                or self.default_role)
        return Principal(channel, sender, Role(role))

    def authorize(self, channel: str, sender: str, verb: str) -> Principal:
        principal = self.principal(channel, sender)
        if not principal.may(verb):
            needed = VERB_ROLE.get(verb)
            if needed is None:
                raise Denied(f"unknown command '{verb}'")
            raise Denied(
                f"'{verb}' needs the {needed.value} role; you have "
                f"{principal.role.value}.\n"
                f"Add `{principal.key}` to [identity].roles in shellmate.toml "
                f"to change that.")
        return principal


def policy_from_config(raw: dict | None) -> IdentityPolicy:
    """Build the policy from the `[identity]` config table.

    Unknown role names raise rather than defaulting: a typo in a permission file
    that silently downgrades to OBSERVER is a confusing outage, and one that
    silently upgrades is worse.
    """
    raw = raw or {}
    roles: dict[str, Role] = {}
    for key, value in (raw.get("roles") or {}).items():
        try:
            roles[str(key)] = Role(str(value).lower())
        except ValueError as exc:
            raise ValueError(
                f"identity.roles['{key}'] = '{value}' is not a role; "
                f"use one of {[r.value for r in Role]}") from exc
    default = str(raw.get("default_role", Role.OPERATOR.value)).lower()
    try:
        default_role = Role(default)
    except ValueError as exc:
        raise ValueError(
            f"identity.default_role = '{default}' is not a role; "
            f"use one of {[r.value for r in Role]}") from exc
    if default_role is Role.AUTHOR:
        # Loud, because this makes every allowlisted chat id able to instruct an
        # agent with write access to the repository.
        log.warning("identity.default_role is 'author': anyone your channels let "
                    "through can queue new work")
    return IdentityPolicy(roles=roles, default_role=default_role)
