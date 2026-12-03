"""Contract and edge-case smoke test for the submission in solution/.

Drives the system exactly the way harness/run_eval.py does (build -> ingest oldest-first -> answer ->
conflicts) and checks the things the scorer cannot: behaviour before any ingest, odd `as_of` values,
empty / non-English / very long questions, determinism across two independent builds.

    python tests/smoke_test.py            # needs the snapshots unpacked in snapshots/ (run the scorer once)
"""
import datetime
import importlib.util
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "harness"))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
from contract import Answer, Conflict, KnowledgeSystem, Page, Snapshot, Source


def load_solution():
    folder = ROOT / "solution"
    sys.path.insert(0, str(folder))
    spec = importlib.util.spec_from_file_location("solution", folder / "solution.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_snapshots():
    snaps = []
    for d in sorted(p for p in (ROOT / "snapshots").iterdir() if p.is_dir() and (p / "manifest.json").exists()):
        m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
        pages = [Page(url=p["url"], title=p.get("title", ""), markdown=(d / p["file"]).read_text(encoding="utf-8"),
                      fetched_at=p.get("fetched_at", m["taken_on"])) for p in m["pages"]]
        snaps.append(Snapshot(m["snapshot_id"], m["taken_on"], pages))
    return sorted(snaps, key=lambda s: s.taken_on)


def main() -> None:
    mod = load_solution()
    ks = mod.build()
    assert isinstance(ks, KnowledgeSystem), "build() must return an object with ingest / answer / conflicts"

    # nothing ingested yet: an honest "don't know", and no conflicts
    a = ks.answer("What is the routing number?")
    assert isinstance(a, Answer) and a.confident is False
    assert ks.conflicts() == []

    snaps = load_snapshots()
    assert snaps, "no snapshots found - run harness/run_eval.py once to unpack snapshots_zip/"
    t0 = time.time()
    for s in snaps:
        ks.ingest(s)
    print(f"ingested {len(snaps)} snapshots in {time.time() - t0:.1f}s")

    q = "What is the 17-month certificate special APY?"
    cases = [("", None), ("   ", None), (None, None), ("?", None), ("asdf qwer zxcv", None),
             (q, None), (q, "2026-05-31"), (q, "2026-06-09T12:00:00Z"), (q, "2026-06"), (q, "June 2026"),
             (q, "2020-01-01"), (q, "2030-01-01"), (q, "not a date"), (q, datetime.date(2026, 8, 30)),
             ("What's the 60-month auto loan rate? " * 40, None), ("¿Cuál es el número de ruta?", None)]
    worst = 0.0
    for question, as_of in cases:
        t = time.time()
        a = ks.answer(question, as_of)
        worst = max(worst, time.time() - t)
        assert isinstance(a, Answer) and isinstance(a.text, str) and a.text, (question, as_of)
        assert all(isinstance(s, Source) and s.url for s in a.sources)
    print(f"edge cases ok, worst latency {worst * 1000:.0f} ms")

    # a refusal must not contain a number (the scorer rejects refusals that state one)
    for question in ("What is your rate on a 7/1 adjustable-rate mortgage?",
                     "What interest rate do you charge on a construction loan?",
                     "Can you give me the lobby hours for the Mullan Avenue branch?"):
        a = ks.answer(question)
        assert a.confident is False and not any(ch.isdigit() for ch in a.text), question

    # the same fact at different dates
    may = ks.answer("What was the rate on the 10-month fixed jumbo special certificate?", "2026-05-31").text
    now = ks.answer("What is the rate on the 10-month fixed jumbo special certificate?").text
    assert "3.90%" in may and "4.00%" not in may, may
    assert "4.00%" in now and "3.90%" not in now, now

    # determinism: asked twice, and asked of a second independently built system
    assert ks.answer("How many branches does Dupaco have?").text == ks.answer("How many branches does Dupaco have?").text
    ks2 = mod.build()
    for s in snaps:
        ks2.ingest(s)
    items = [json.loads(line) for line in (ROOT / "eval" / "public_eval.jsonl").read_text(encoding="utf-8").splitlines()
             if line.strip()]
    diff = [it["id"] for it in items
            if ks.answer(it["question"], it.get("as_of")).text != ks2.answer(it["question"], it.get("as_of")).text]
    assert not diff, f"non-deterministic answers: {diff}"

    cs = ks.conflicts()
    assert cs and all(isinstance(c, Conflict) and c.topic and len(c.values) >= 2 and c.resolution and c.reason for c in cs)
    assert [c.topic for c in cs] == [c.topic for c in ks.conflicts()]
    print(f"{len(cs)} conflicts reported; all checks passed")


if __name__ == "__main__":
    main()
