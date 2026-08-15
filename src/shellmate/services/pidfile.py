"""Knowing where the daemon is, so it can always be stopped.

Until now the only way to stop ShellMate was `run cancel`, which writes an intent
and waits for a supervisor to notice it — and a supervisor only notices between
agent stretches. When the thing you want to stop is the thing spending your quota,
"ask it nicely and wait" is the wrong shape.

That was not a theoretical gap. It cost a real operator 26k tokens: they cancelled a
run, watched the number keep climbing, and had no lever that worked.

So: the daemon records its pid, and `shellmate stop` uses signals.

- `SIGTERM` is the graceful path. The daemon already handles it: supervisors are
  cancelled, each checkpoints, nothing is lost. This is what you want almost always.
- `--now` escalates to `SIGKILL` after a grace period, and kills the daemon's whole
  **process group** so the agent subprocesses go with it. Work since the last
  checkpoint is lost, which is the price of stopping immediately, and the branch and
  every prior checkpoint survive regardless.

A stale pidfile — the daemon crashed, the machine rebooted — is detected rather than
trusted. Signalling a pid that has been recycled onto someone else's process is
exactly the kind of bug that makes people distrust a tool.
"""

from __future__ import annotations

import logging
import os
import signal
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

PIDFILE = "daemon.pid"


@dataclass
class StopResult:
    found: bool = False
    pid: int = 0
    signalled: str = ""
    stopped: bool = False
    detail: str = ""

    def __str__(self) -> str:
        if not self.found:
            return self.detail or "no daemon is running"
        if self.stopped:
            return f"daemon {self.pid} stopped ({self.signalled})"
        return f"daemon {self.pid}: {self.detail}"


def path_for(data_dir: str) -> Path:
    return Path(data_dir).expanduser() / PIDFILE


def write(data_dir: str) -> Path:
    target = path_for(data_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"{os.getpid()}\n")
    return target


def clear(data_dir: str) -> None:
    try:
        path_for(data_dir).unlink()
    except OSError:
        pass


def is_running(pid: int) -> bool:
    """Signal 0 asks the kernel 'does this pid exist and may I signal it?'"""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True          # exists, owned by someone else
    return True


def read(data_dir: str) -> int | None:
    """The recorded pid, or None if there is no live daemon.

    A pidfile pointing at a dead process is removed rather than reported: leaving it
    would make every future `stop` claim success against a corpse.
    """
    target = path_for(data_dir)
    try:
        pid = int(target.read_text().strip())
    except (OSError, ValueError):
        return None
    if not is_running(pid):
        log.info("removing stale pidfile at %s (pid %d is gone)", target, pid)
        clear(data_dir)
        return None
    return pid


def stop(data_dir: str, *, force: bool = False, grace_s: float = 10.0) -> StopResult:
    """Stop the daemon. Graceful by default; ``force`` guarantees it."""
    pid = read(data_dir)
    if pid is None:
        return StopResult(detail="no daemon is running (no live pidfile)")

    result = StopResult(found=True, pid=pid, signalled="SIGTERM")
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError as exc:
        return StopResult(found=True, pid=pid,
                          detail=f"could not signal: {exc}")

    deadline = time.monotonic() + (grace_s if force else 2.0)
    while time.monotonic() < deadline:
        if not is_running(pid):
            clear(data_dir)
            result.stopped = True
            return result
        time.sleep(0.2)

    if not force:
        result.detail = (
            f"still shutting down after {grace_s:.0f}s — it checkpoints before it "
            f"exits, so give it a moment. `shellmate stop --now` if you cannot wait")
        return result

    # Kill the process group, so the agent subprocesses die with the daemon — that
    # is the whole point of --now, since the agent is what spends the quota.
    #
    # But *only* if that group is not our own. A daemon started from the same shell
    # pipeline can share our process group, and killing it would take this command
    # (and its parent shell) with it. The test suite discovered this the direct way:
    # the first version of this function killed pytest halfway through the run.
    result.signalled = "SIGKILL"
    killed_group = False
    try:
        target_group = os.getpgid(pid)
        if target_group != os.getpgrp():
            os.killpg(target_group, signal.SIGKILL)
            killed_group = True
        else:
            log.warning("daemon %d shares our process group; killing the process "
                        "only, so its children may survive", pid)
    except OSError:
        pass
    if not killed_group:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError as exc:
            result.detail = f"could not kill: {exc}"
            return result

    # SIGKILL cannot be caught, so delivering it *is* the guarantee. Waiting for the
    # pid to vanish would be wrong: a killed process stays visible as a zombie until
    # its parent reaps it, and `kill(pid, 0)` succeeds on a zombie. Reporting "still
    # running" then would be a lie that sends the operator hunting for a live process
    # that is already dead.
    for _ in range(10):
        if not is_running(pid):
            break
        time.sleep(0.1)
    clear(data_dir)
    result.stopped = True
    result.detail = ("killed — work since the last checkpoint is lost; "
                     "the branch and every earlier checkpoint are intact")
    if is_running(pid):
        result.detail += (" (the pid is still visible, which means its parent has "
                          "not reaped it yet — it is not running)")
    return result
