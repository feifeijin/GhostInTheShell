"""Review verdict parsing and the bounded review loop (ADR-0005).

Agents emit prose; a review loop needs a decision. The reviewer therefore writes a
structured verdict to ``.shellmate/REVIEW.json`` and this module turns it into a
``ReviewCycle`` plus ``Finding``s.

**Fail closed.** A missing, unparseable or nonsense verdict is `ERROR` — counted as a
failed iteration, never as approval. Silence must never ship code.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from shellmate.core.models import (
    Finding,
    FindingSeverity,
    FindingSource,
    ReviewCycle,
    ReviewKind,
    ReviewVerdict,
    TaskExecution,
)

log = logging.getLogger(__name__)

REVIEW_PATH = ".shellmate/REVIEW.json"
MAX_MESSAGE = 500


@dataclass
class ParsedReview:
    verdict: ReviewVerdict
    summary: str
    findings: list[Finding]
    parse_error: str = ""

    @property
    def blocking(self) -> list[Finding]:
        return [f for f in self.findings if f.severity is FindingSeverity.BLOCKING]

    @property
    def advisory(self) -> list[Finding]:
        return [f for f in self.findings if f.severity is FindingSeverity.ADVISORY]

    def requires_rework(self) -> bool:
        """Only blocking findings force rework.

        An 'approved' verdict with blocking findings is contradictory; we treat the
        findings as authoritative because they are the specific claim, and approval
        is the vaguer one.
        """
        if self.verdict is ReviewVerdict.ERROR:
            return True
        return bool(self.blocking)


def _extract_json(text: str) -> str | None:
    """Find the JSON object even if the agent wrapped it in prose or a code fence."""
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if fenced:
        return fenced.group(1)
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        return text[start:end + 1]
    return None


def _severity(value: object) -> FindingSeverity:
    """Anything not explicitly advisory is blocking.

    Deliberately asymmetric: mislabelling a nit as blocking costs one wasted
    iteration, mislabelling a real defect as advisory ships a bug.
    """
    return (FindingSeverity.ADVISORY
            if str(value).strip().lower() in {"advisory", "advice", "nit", "minor",
                                              "suggestion", "info"}
            else FindingSeverity.BLOCKING)


def parse_review(raw_text: str, review_cycle_id: str,
                 source: FindingSource = FindingSource.AI_REVIEW) -> ParsedReview:
    """Parse a reviewer's verdict. Never raises; never silently approves."""
    if not raw_text or not raw_text.strip():
        return ParsedReview(ReviewVerdict.ERROR, "reviewer wrote no verdict", [],
                            parse_error="empty review file")

    blob = _extract_json(raw_text)
    if blob is None:
        return ParsedReview(ReviewVerdict.ERROR, "reviewer verdict was not JSON", [],
                            parse_error="no JSON object found")
    try:
        data = json.loads(blob)
    except json.JSONDecodeError as exc:
        return ParsedReview(ReviewVerdict.ERROR, "reviewer verdict was malformed JSON",
                            [], parse_error=str(exc)[:200])
    if not isinstance(data, dict):
        return ParsedReview(ReviewVerdict.ERROR, "reviewer verdict was not an object",
                            [], parse_error="top level is not a mapping")

    raw_verdict = str(data.get("verdict", "")).strip().lower()
    if raw_verdict in {"approved", "approve", "lgtm"}:
        verdict = ReviewVerdict.APPROVED
    elif raw_verdict in {"changes_requested", "changes", "request_changes", "rejected"}:
        verdict = ReviewVerdict.CHANGES_REQUESTED
    else:
        return ParsedReview(ReviewVerdict.ERROR,
                            f"unrecognised verdict {raw_verdict!r}", [],
                            parse_error=f"verdict={raw_verdict!r}")

    findings: list[Finding] = []
    for item in data.get("findings") or []:
        if not isinstance(item, dict):
            continue
        message = str(item.get("message") or "").strip()
        if not message:
            continue                      # a finding with no message is unactionable
        line = item.get("line")
        findings.append(Finding(
            review_cycle_id=review_cycle_id,
            severity=_severity(item.get("severity")),
            source=source,
            file=str(item.get("file") or ""),
            line=int(line) if isinstance(line, (int, float)) else None,
            message=message[:MAX_MESSAGE]))

    summary = str(data.get("summary") or "").strip()[:MAX_MESSAGE]
    if verdict is ReviewVerdict.CHANGES_REQUESTED and not findings:
        # Changes demanded with nothing actionable would loop forever.
        return ParsedReview(ReviewVerdict.ERROR,
                            summary or "changes requested without any finding", [],
                            parse_error="changes_requested with no findings")
    return ParsedReview(verdict, summary, findings)


def read_verdict(worktree_path: str, review_cycle_id: str) -> ParsedReview:
    """Read and parse the reviewer's file from a worktree."""
    path = Path(worktree_path) / REVIEW_PATH
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return ParsedReview(ReviewVerdict.ERROR, "reviewer produced no verdict file",
                            [], parse_error=f"{path}: {exc}")
    return parse_review(text, review_cycle_id)


def clear_verdict(worktree_path: str) -> None:
    """Remove a stale verdict before the next review pass.

    Without this, a reviewer that crashes would leave the previous pass's approval
    in place — the classic fail-open bug.
    """
    try:
        (Path(worktree_path) / REVIEW_PATH).unlink()
    except OSError:
        pass


def build_cycle(tx: TaskExecution, parsed: ParsedReview, iteration: int,
                kind: ReviewKind = ReviewKind.LOCAL,
                reviewer_run_id: str | None = None) -> ReviewCycle:
    return ReviewCycle(task_execution_id=tx.id, iteration=iteration, kind=kind,
                       reviewer_run_id=reviewer_run_id, verdict=parsed.verdict,
                       summary=parsed.summary or parsed.parse_error)


def from_findings(findings: list[Finding], summary: str = "") -> ParsedReview:
    """Wrap findings that did not come from a verdict file.

    PR comments and red CI checks arrive as `Finding`s already — this lets them reach
    the developer through exactly the same prompt path as an AI reviewer's verdict,
    which is the point of §6.6: one mechanism for gates, AI review, human review
    and CI.
    """
    return ParsedReview(ReviewVerdict.CHANGES_REQUESTED, summary, list(findings))


def rework_instructions(parsed: ParsedReview) -> str:
    """Turn blocking findings into a developer prompt."""
    lines = ["A review of your changes requested modifications. Fix every blocking "
             "finding below, then update the ledger.", ""]
    if parsed.summary:
        lines += [f"Reviewer summary: {parsed.summary}", ""]
    lines.append("## Blocking findings (must fix)")
    lines.append("")
    for f in parsed.blocking:
        where = f.file + (f":{f.line}" if f.line else "") if f.file else "general"
        lines.append(f"- [{where}] {f.message}")
    if parsed.advisory:
        lines += ["", "## Advisory (optional, do not let these block completion)", ""]
        for f in parsed.advisory:
            where = f.file + (f":{f.line}" if f.line else "") if f.file else "general"
            lines.append(f"- [{where}] {f.message}")
    lines += ["", "Do not start other subtasks. Fix only what is listed."]
    return "\n".join(lines)


def iterations_exhausted(tx: TaskExecution, max_iterations: int) -> bool:
    return tx.review_iterations >= max_iterations


def pr_iterations_exhausted(tx: TaskExecution, max_iterations: int) -> bool:
    return tx.pr_review_iterations >= max_iterations
