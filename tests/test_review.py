"""Phase D: review verdict parsing and the bounded review loop.

The governing rule is **fail closed** (ADR-0005): anything ShellMate cannot read as
an explicit approval is not an approval. A review loop that fails open would ship
unreviewed code the first time a reviewer crashed.
"""

from __future__ import annotations

import json

from shellmate.core.models import (
    FindingSeverity,
    FindingSource,
    ReviewKind,
    ReviewVerdict,
    TaskExecution,
)
from shellmate.services.review import (
    build_cycle,
    clear_verdict,
    iterations_exhausted,
    parse_review,
    pr_iterations_exhausted,
    read_verdict,
    rework_instructions,
)


def tx(**kw) -> TaskExecution:
    base = dict(sprint_execution_id="sx", project_id="p", provider="file",
                external_task_id="T-1")
    base.update(kw)
    return TaskExecution(**base)


def verdict_json(**kw) -> str:
    return json.dumps({"verdict": "approved", "summary": "", "findings": [], **kw})


# ── the happy paths ─────────────────────────────────────────────────────────
def test_approval_is_parsed_and_requires_no_rework():
    p = parse_review(verdict_json(summary="looks right"), "rev1")
    assert p.verdict is ReviewVerdict.APPROVED
    assert p.summary == "looks right"
    assert p.requires_rework() is False


def test_changes_requested_with_findings_triggers_rework():
    p = parse_review(verdict_json(
        verdict="changes_requested", summary="cache bypassed",
        findings=[{"severity": "blocking", "file": "a.ts", "line": 8,
                   "message": "retry() skips the cache"}]), "rev1")
    assert p.verdict is ReviewVerdict.CHANGES_REQUESTED
    assert p.requires_rework() is True
    assert p.blocking[0].file == "a.ts" and p.blocking[0].line == 8


def test_advisory_findings_alone_do_not_block():
    """Style nits must never stall the loop, or it never converges."""
    p = parse_review(verdict_json(
        findings=[{"severity": "advisory", "message": "extract a constant"}]), "rev1")
    assert p.verdict is ReviewVerdict.APPROVED
    assert p.advisory and not p.blocking
    assert p.requires_rework() is False


def test_json_is_found_inside_prose_or_a_code_fence():
    for wrapper in (f"Here is my review:\n```json\n{verdict_json()}\n```\nDone.",
                    f"I reviewed it.\n{verdict_json()}\nThanks!"):
        assert parse_review(wrapper, "rev1").verdict is ReviewVerdict.APPROVED


def test_verdict_synonyms_are_accepted():
    for word in ("approved", "APPROVE", "lgtm"):
        assert parse_review(json.dumps({"verdict": word}), "r").verdict \
            is ReviewVerdict.APPROVED
    for word in ("changes_requested", "request_changes", "rejected"):
        p = parse_review(json.dumps({"verdict": word,
                                     "findings": [{"message": "x"}]}), "r")
        assert p.verdict is ReviewVerdict.CHANGES_REQUESTED


# ── fail closed ─────────────────────────────────────────────────────────────
def test_missing_verdict_file_is_an_error_not_an_approval(tmp_path):
    p = read_verdict(str(tmp_path), "rev1")
    assert p.verdict is ReviewVerdict.ERROR
    assert p.requires_rework() is True


def test_empty_malformed_and_nonsense_verdicts_all_fail_closed():
    for raw in ("", "   ", "the code looks fine to me", "{not json",
                json.dumps({"verdict": "maybe"}), json.dumps(["not", "a", "dict"]),
                json.dumps({"summary": "no verdict key"})):
        p = parse_review(raw, "rev1")
        assert p.verdict is ReviewVerdict.ERROR, f"{raw!r} was not treated as an error"
        assert p.requires_rework() is True


def test_changes_requested_without_findings_is_an_error():
    """Otherwise the developer is told to fix nothing and the loop spins."""
    p = parse_review(json.dumps({"verdict": "changes_requested", "summary": "bad"}),
                     "rev1")
    assert p.verdict is ReviewVerdict.ERROR
    assert "no findings" in p.parse_error


def test_unknown_severity_defaults_to_blocking():
    """Asymmetric on purpose: a wasted iteration beats a shipped defect."""
    p = parse_review(verdict_json(verdict="changes_requested",
                                  findings=[{"severity": "spicy", "message": "x"}]),
                     "rev1")
    assert p.blocking and not p.advisory


def test_approval_contradicted_by_blocking_findings_still_reworks():
    """The specific claim wins over the vague one."""
    p = parse_review(verdict_json(
        findings=[{"severity": "blocking", "message": "this is broken"}]), "rev1")
    assert p.verdict is ReviewVerdict.APPROVED
    assert p.requires_rework() is True


def test_findings_without_a_message_are_dropped():
    p = parse_review(verdict_json(verdict="changes_requested",
                                  findings=[{"severity": "blocking", "message": ""},
                                            {"severity": "blocking", "message": "real"}]),
                     "rev1")
    assert len(p.blocking) == 1 and p.blocking[0].message == "real"


def test_a_stale_verdict_is_cleared_before_the_next_pass(tmp_path):
    """A crashed reviewer must not inherit the previous pass's approval."""
    d = tmp_path / ".shellmate"
    d.mkdir()
    (d / "REVIEW.json").write_text(verdict_json())
    assert read_verdict(str(tmp_path), "r").verdict is ReviewVerdict.APPROVED

    clear_verdict(str(tmp_path))
    assert read_verdict(str(tmp_path), "r").verdict is ReviewVerdict.ERROR
    clear_verdict(str(tmp_path))          # idempotent


# ── loop mechanics ──────────────────────────────────────────────────────────
def test_rework_prompt_lists_blocking_first_and_marks_advisory_optional():
    p = parse_review(verdict_json(
        verdict="changes_requested", summary="two problems",
        findings=[{"severity": "blocking", "file": "a.ts", "line": 8, "message": "leak"},
                  {"severity": "advisory", "message": "rename x"}]), "rev1")
    prompt = rework_instructions(p)
    assert "two problems" in prompt
    assert "a.ts:8" in prompt and "leak" in prompt
    assert "rename x" in prompt
    assert prompt.index("Blocking") < prompt.index("Advisory")
    assert "do not let these block completion" in prompt
    assert "Do not start other subtasks" in prompt


def test_iteration_bounds_are_per_task_and_separate_for_local_and_pr():
    t = tx(review_iterations=2, pr_review_iterations=1)
    assert iterations_exhausted(t, 3) is False
    assert iterations_exhausted(t, 2) is True
    assert pr_iterations_exhausted(t, 2) is False
    assert pr_iterations_exhausted(t, 1) is True


def test_cycle_records_the_verdict_and_falls_back_to_the_parse_error():
    t = tx()
    ok = build_cycle(t, parse_review(verdict_json(summary="fine"), "x"), 1)
    assert ok.verdict is ReviewVerdict.APPROVED and ok.summary == "fine"
    assert ok.kind is ReviewKind.LOCAL and ok.iteration == 1

    bad = build_cycle(t, parse_review("garbage", "x"), 2)
    assert bad.verdict is ReviewVerdict.ERROR
    assert bad.summary                      # the operator can see *why* it failed


def test_pr_findings_are_tagged_with_their_source():
    p = parse_review(verdict_json(verdict="changes_requested",
                                  findings=[{"message": "please split this PR"}]),
                     "rev1", source=FindingSource.HUMAN_REVIEW)
    assert p.findings[0].source is FindingSource.HUMAN_REVIEW
    assert p.findings[0].severity is FindingSeverity.BLOCKING
