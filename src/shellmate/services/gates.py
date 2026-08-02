"""FINALIZING gates: verification commands that must pass before COMPLETED.

The architectural answer to 'confidently wrong for 8 hours': autonomy earns
completion only through its gates.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

log = logging.getLogger(__name__)

TAIL_CHARS = 2000


@dataclass
class GateResult:
    passed: bool
    feedback: str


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
            return GateResult(False, f"$ {cmd}\ntimed out after {timeout_s:.0f}s")
        text = out.decode(errors="replace")
        if proc.returncode != 0:
            tail = text[-TAIL_CHARS:]
            return GateResult(False, f"$ {cmd}\nexit code {proc.returncode}\n{tail}")
        log.debug("gate passed: %s", cmd)
    return GateResult(True, f"all {len(commands)} gates passed")
