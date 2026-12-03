"""Robustness checks the scorer never exercises: malformed / empty snapshots, hostile page markup and
pathological questions. Every call must return a well-formed result quickly and never raise.

    python tests/robustness_test.py
"""
import importlib.util
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "harness"))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
from contract import Answer, Page, Snapshot  # noqa: E402

LIMIT_S = 2.0          # the scorer's "full marks" latency


def load():
    folder = ROOT / "solution"
    sys.path.insert(0, str(folder))
    spec = importlib.util.spec_from_file_location("solution", folder / "solution.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class LoosePage:                      # a page object missing fields / with wrong types
    url = "https://example-cu.test/loose"
    title = None
    markdown = None
    fetched_at = None


def timed(label, fn):
    t = time.time()
    out = fn()
    dt = time.time() - t
    flag = "SLOW" if dt > LIMIT_S else "ok"
    print(f"  [{flag:4s}] {dt:6.3f}s  {label}")
    assert dt <= LIMIT_S * 5, f"{label} took {dt:.1f}s"
    return out, dt


def main() -> None:
    mod = load()
    ks = mod.build()
    hostile = [
        Page("https://example-cu.test/empty", "", "", "2026-01-01T00:00:00Z"),
        Page("https://example-cu.test/pipes", "Pipes", "|\n|---|\n" + "| | |\n" * 2000, "2026-01-01"),
        Page("https://example-cu.test/brackets", "B", "[" * 50000 + "](" * 20000, "2026-01-01"),
        Page("https://example-cu.test/longline", "L", "rate " * 200000, "2026-01-01"),
        Page("https://example-cu.test/links", "K", "[a](http://x) " * 20000, "2026-01-01"),
        Page("https://example-cu.test/unicode", "U", "\u202e\u0000\ufeff 🇺🇸 % $ | ** __ \\ " * 3000, "not-a-date"),
        Page("https://example-cu.test/table", "T", "Rates\n\n| Term | APY |\n| --- | --- |\n| 6 Month | 3.50% |\n",
             "2026-01-01"),
        LoosePage(),
    ]
    _, dt = timed("ingest snapshot of hostile pages", lambda: ks.ingest(Snapshot("01_x", "2026-01-01", hostile)))
    timed("ingest empty snapshot", lambda: ks.ingest(Snapshot("02_empty", "2026-02-01", [])))
    timed("re-ingest the same snapshot id", lambda: ks.ingest(Snapshot("02_empty", "2026-02-01", [])))

    questions = [
        "", "?", "rate", "has " * 3000 + "changed?", "lobby " * 5000 + "open", "[" * 20000,
        "What is the 6 month APY?", "a" * 100000, "What " + "is the rate of the " * 2000 + "loan?",
        "\u0000\u202e", "How many branches? " * 1000, "When did the rate go up " * 800,
    ]
    for q in questions:
        a, _ = timed(f"answer {q[:30]!r}... ({len(q)} chars)", lambda q=q: ks.answer(q))
        assert isinstance(a, Answer) and isinstance(a.text, str) and a.text
    for bad in (None, 123, b"bytes", ["list"], {"q": 1}):
        a, _ = timed(f"answer({bad!r})", lambda bad=bad: ks.answer(bad))
        assert isinstance(a, Answer)
    for as_of in (None, "", "2026-13-45", "2026-02-30", "garbage", 20260101, object(), "2026-01-01T00:00:00Z"):
        a, _ = timed(f"as_of={as_of!r}", lambda as_of=as_of: ks.answer("What is the 6 month APY?", as_of))
        assert isinstance(a, Answer)
    cs, _ = timed("conflicts()", ks.conflicts)
    assert isinstance(cs, list)
    print("ALL ROBUSTNESS CHECKS PASSED")


if __name__ == "__main__":
    main()
