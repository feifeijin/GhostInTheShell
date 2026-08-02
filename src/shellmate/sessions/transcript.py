"""Transcript capture: every AgentEvent of a run, as JSON lines on disk.

DB rows point at files; files are big, append-heavy, and greppable with `less`.
"""

from __future__ import annotations

from pathlib import Path

from shellmate.core.events import AgentEvent


class TranscriptWriter:
    def __init__(self, transcripts_dir: str, run_id: str) -> None:
        self.path = Path(transcripts_dir) / f"{run_id}.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def append(self, event: AgentEvent) -> None:
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(event.model_dump_json() + "\n")

    def read_events(self) -> list[AgentEvent]:
        if not self.path.exists():
            return []
        out: list[AgentEvent] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                out.append(AgentEvent.model_validate_json(line))
        return out
