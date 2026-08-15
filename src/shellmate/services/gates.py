"""FINALIZING gates: verification commands that must pass before COMPLETED.

The architectural answer to 'confidently wrong for 8 hours': autonomy earns
completion only through its gates.

**A gate can fail for two completely different reasons**, and conflating them is
expensive. Either the code is wrong — feed the output back, the agent fixes it — or
the *environment* is wrong: the command does not exist, the toolchain is not
installed, a service is unreachable. Telling an agent "your code failed the gate"
when the truth is `sh: run-p: command not found` sends it to fix a defect that is
not there, and it will burn a quota window reasoning about code that was fine.

This was not hypothetical. ShellMate's first real sprint ran `npm run build` in a
worktree with no `node_modules`, got exit 127, and reported it as a code failure.
The agent then hand-verified its types against `tsconfig.app.json` because it had no
compiler and had been told its work was broken. That is the most expensive way to
discover a missing symlink.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

log = logging.getLogger(__name__)

TAIL_CHARS = 2000


#: Signals that the command never really ran. Exit 127 is the shell's own "command
#: not found"; 126 is "found but not executable". The strings catch the same thing
#: reported by a wrapper (npm, make, poetry) that swallows the real exit code.
ENV_EXIT_CODES = {126, 127}
ENV_MARKERS = (
    "command not found",
    "no such file or directory",
    "is not recognized as an internal or external command",
    "cannot find module",
    "modulenotfounderror",
    "executable not found",
    "permission denied",
    "could not determine executable",
)


@dataclass
class GateResult:
    passed: bool
    feedback: str
    #: True when the gate could not run at all. The caller must NOT treat this as
    #: "the code is wrong" — there is nothing for an agent to fix.
    environment_failure: bool = False
    command: str = ""


def looks_like_environment_failure(exit_code: int, output: str) -> bool:
    """Did this command fail because it could not run, rather than because it ran
    and disagreed with the code?

    Deliberately conservative on the string side: every marker here means the shell
    or a runtime could not find something to execute. A test that fails with the
    words "command not found" inside its own assertion message would be a false
    positive, but that costs one escalation, whereas the reverse costs a quota
    window of an agent chasing a defect that is not there.
    """
    if exit_code in ENV_EXIT_CODES:
        return True
    low = output.lower()
    return any(marker in low for marker in ENV_MARKERS)


async def run_gates(commands: list[str], cwd: str, timeout_s: float = 600.0) -> GateResult:
    if not commands:
        return GateResult(True, "no gates configured")
    for cmd in commands:
        proc = await asyncio.create_subprocess_shell(
            cmd, cwd=cwd,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except asyncio.TimeoutError:
            proc.kill()
            # A timeout is not a code failure either — it is usually a gate that
            # waits on something that never arrives.
            return GateResult(False, f"$ {cmd}\ntimed out after {timeout_s:.0f}s",
                              environment_failure=True, command=cmd)
        text = out.decode(errors="replace")
        if proc.returncode != 0:
            tail = text[-TAIL_CHARS:]
            env = looks_like_environment_failure(proc.returncode, text)
            if env:
                log.error("gate %r could not run (exit %d): %s",
                          cmd, proc.returncode, tail[-200:].strip())
            return GateResult(
                False, f"$ {cmd}\nexit code {proc.returncode}\n{tail}",
                environment_failure=env, command=cmd)
        log.debug("gate passed: %s", cmd)
    return GateResult(True, f"all {len(commands)} gates passed")
