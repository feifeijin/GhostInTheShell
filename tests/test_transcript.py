from __future__ import annotations

from shellmate.core.events import AgentEvent
from shellmate.sessions.transcript import TranscriptWriter


def test_transcript_appends_and_reads_back(tmp_path):
    w = TranscriptWriter(str(tmp_path / "transcripts"), "run_x")
    w.append(AgentEvent.output("mock", "s", "line one"))
    w.append(AgentEvent.done("mock", "s", result="ok"))
    back = w.read_events()
    assert len(back) == 2
    assert back[0].data["text"] == "line one"
    assert back[1].type.value == "done"
    assert TranscriptWriter(str(tmp_path / "transcripts"), "other").read_events() == []
