from __future__ import annotations

import pytest

from shellmate.core.fsm import (
    ADOPTABLE_STATES,
    TERMINAL_STATES,
    TRANSITIONS,
    WAIT_STATES,
    IllegalTransition,
    can,
    transition,
)
from shellmate.core.models import RunState as S


def test_every_state_has_a_row():
    assert set(TRANSITIONS) == set(S)


def test_happy_path_is_legal():
    path = [S.QUEUED, S.PREPARING, S.RUNNING, S.WAITING_QUOTA, S.RESUMING, S.RUNNING,
            S.FINALIZING, S.COMPLETED]
    for cur, nxt in zip(path, path[1:], strict=False):
        assert transition(cur, nxt) is nxt


def test_all_wait_states_can_resume_and_cancel():
    for w in WAIT_STATES:
        assert can(w, S.RESUMING)
        assert can(w, S.CANCELLED)


def test_terminal_states_exit_only_via_retry():
    assert TRANSITIONS[S.COMPLETED] == frozenset()
    assert TRANSITIONS[S.CANCELLED] == frozenset()
    assert TRANSITIONS[S.FAILED] == frozenset({S.QUEUED})


def test_illegal_transitions_raise():
    for cur, nxt in [(S.QUEUED, S.RUNNING), (S.COMPLETED, S.RUNNING),
                     (S.RUNNING, S.QUEUED), (S.PAUSED, S.RUNNING)]:
        with pytest.raises(IllegalTransition):
            transition(cur, nxt)


def test_gate_feedback_loop_edge_exists():
    assert can(S.FINALIZING, S.RUNNING)


def test_resume_may_rehit_quota_wall():
    assert can(S.RESUMING, S.WAITING_QUOTA)


def test_adoptable_states_cover_all_inflight():
    for st in S:
        if st in TERMINAL_STATES or st is S.QUEUED:
            assert st not in ADOPTABLE_STATES
        else:
            assert st in ADOPTABLE_STATES
            assert can(st, S.ADOPTING) or st is S.ADOPTING
