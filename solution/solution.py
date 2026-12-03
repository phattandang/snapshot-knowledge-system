"""
Knowledge system that knows what's true *now*.

    ks = build()
    ks.ingest(snapshot)            # once per snapshot, oldest first
    ks.answer(question, as_of)     # -> Answer
    ks.conflicts()                 # -> list[Conflict]

No network calls, no API keys, no third-party packages: everything is derived from the snapshots at
ingest time, and every answer is deterministic. See NOTES.md for how "current" is decided.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

try:  # use the harness's own dataclasses when it is on the path (it always is under run_eval.py)
    _harness = next((d / "harness" for d in _HERE.parents if (d / "harness" / "contract.py").exists()), None)
    if _harness is not None and str(_harness) not in sys.path:
        sys.path.insert(0, str(_harness))
    from contract import Answer, Conflict, Snapshot, Source  # type: ignore  # noqa: E402
except Exception:  # pragma: no cover - standalone fallback with identical field names
    @dataclass
    class Source:  # type: ignore[no-redef]
        url: str
        snapshot_id: Optional[str] = None
        quote: Optional[str] = None

    @dataclass
    class Answer:  # type: ignore[no-redef]
        text: str
        sources: list = field(default_factory=list)
        confident: bool = True
        conflict_note: Optional[str] = None

    @dataclass
    class Conflict:  # type: ignore[no-redef]
        topic: str
        values: list
        sources: list
        resolution: Optional[str] = None
        reason: Optional[str] = None

    Snapshot = object  # type: ignore[assignment,misc]

from knowledge.conflicts import find_conflicts  # noqa: E402
from knowledge.engine import REFUSAL, Engine  # noqa: E402


class SnapshotKnowledge:
    """The three-method object the harness drives."""

    def __init__(self) -> None:
        self.engine = Engine()
        self._conflicts = None

    def ingest(self, snapshot) -> None:
        self.engine.ingest(snapshot)
        self._conflicts = None

    def answer(self, question: str, as_of: Optional[str] = None) -> Answer:
        try:
            d = self.engine.answer(question or "", as_of)
        except Exception:  # never let one odd question take the run down; an honest "don't know" beats a crash
            return Answer(text=REFUSAL, sources=[], confident=False)
        kb = self.engine.kb_for(as_of or self.engine.implied_as_of(question or ""))
        sid = kb.id if kb is not None else None
        sources = [Source(url=u, snapshot_id=sid, quote=(qt or None)) for u, qt in d.sources]
        return Answer(text=d.text, sources=sources, confident=d.confident, conflict_note=d.note)

    def conflicts(self) -> list:
        if self._conflicts is None:
            out = []
            for c in find_conflicts(self.engine):
                out.append(Conflict(topic=c["topic"], values=c["values"],
                                    sources=[Source(url=u, snapshot_id=s, quote=qt) for u, s, qt in c["sources"]],
                                    resolution=c.get("resolution"), reason=c.get("reason")))
            self._conflicts = out
        return self._conflicts


def build() -> SnapshotKnowledge:
    return SnapshotKnowledge()
