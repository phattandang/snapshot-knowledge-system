# NOTES — how this knowledge system decides what's true *now*

**Submission folder:** `solution/` (entry point `solution/solution.py`, `build()`).
**API keys:** none. **Paid APIs / LLMs:** none. **Network calls:** none.
**Packages:** Python standard library only (`requirements.txt` is intentionally empty). Tested on Python 3.11 and 3.13.

```bash
python harness/run_eval.py --submission solution --eval eval/public_eval.jsonl
```

| Public practice set (40 questions) | Result |
|---|---|
| Accuracy (`qa_score`) | 0.969 (starter: 0.093) |
| Stale-trap hits | 0 |
| Consistency (paraphrase groups / repeat pass) | 1.0 / 1.0 |
| Answer latency p95 | ~0.04 s |
| Ingest, all five snapshots | ~16 s |
| Harness self-test site (`harness/selftest`, a different, synthetic site) | 1.0 overall (answers and conflicts) |

The one practice item not at full marks (`dup-005`) has an empty `must_include` list, so without the
optional LLM judge it scores 0 for every submission.

The hidden set rewords the practice questions, so I wrote two sets of my own rewordings and scored them with
the same scorer (`tests/reworded_eval.jsonl`, 78 rewordings plus the originals; `tests/reworded_eval_2.jsonl`,
48 more). On first run they scored 0.946 and 0.962; both now score 1.0 with 0 trap hits. The misses in both
were used to fix the system, so treat them as regression tests, not as an estimate of the hidden score.
`tests/smoke_test.py` checks the contract and edge cases (calls before ingest, odd `as_of` formats, empty or
non-English questions, determinism across two independent builds). `tests/robustness_test.py` feeds hostile
input — malformed page objects, empty snapshots, 100,000-character questions, markup built to stress the
regular expressions, non-string questions and dates — and checks that every call returns quickly without
raising.

The harness self-test site matters because it is *not* the credit union's site: it states rates as plain
text lines, not tables, and drops a page between snapshots. An audit run against it scored 0.20, which led to
the text-based fallbacks below; it now scores 1.0.

## Console (optional local UI)

`app/` is a local web console for trying the system by hand. It is **not** part of the graded submission:
the scorer only imports `solution/`, and the console only calls the same `build()` / `answer()` /
`conflicts()` the scorer does.

```bash
python app/server.py          # then open http://127.0.0.1:8765
```

It loads the snapshots in the background (same loader as the scorer), then offers a **Workbench** (ask a
question, pick an "as of" snapshot, see the answer, its sources and the raw `Answer` JSON), a
**Contradictions** page, a **Snapshots** page and a summary of the rules. Light and dark themes follow the
system setting, with a toggle. `?q=...&as_of=YYYY-MM-DD` pre-fills and runs a question, so a question can
be shared as a link. Standard library only; the page uses no frameworks and loads nothing from other sites.

Security model (a single-user tool for your own machine):
- binds to 127.0.0.1 and answers only requests whose `Host` names it, which defeats DNS-rebinding pages
  (`--allow-host` adds a name explicitly if you choose to expose it);
- `POST` must be same-origin JSON: a foreign `Origin` or `Sec-Fetch-Site`, or a non-JSON content type, is
  refused, so another website cannot submit to it;
- bodies are capped at 16 KiB, sockets time out, errors never return tracebacks, and a request refused before
  its body is read closes the connection, so a second request hidden in that body is never parsed;
- only a fixed list of in-memory assets is served (no path can reach the file system);
- every response carries a strict Content-Security-Policy (no inline script, nothing third-party), `nosniff`,
  `no-referrer`, frame denial and cross-origin isolation headers; the page builds all content as text nodes,
  never as HTML, and only `http(s)` URLs become links.

## Why no LLM

Two of the four pillars reward determinism and speed, and the accuracy pillar zeroes any answer that repeats a
stale number. A rules-and-retrieval system gives the same answer every time, answers in milliseconds, needs no
key on the grading machine, and — most importantly — can be made to *never* quote a value from a page it
has already judged stale. The cost is that free-form questions are answered extractively (quoted from the
site) rather than rephrased.

## How it works

**1. Ingest: keep history, not just the latest copy.** Every snapshot becomes its own knowledge base
(`snapshot_kb/engine.py: SnapshotKB`); nothing is overwritten. Each page is parsed (`snapshot_kb/pages.py`) into:

- **rate tables** → one structured row per fact, with its qualifiers made explicit (`snapshot_kb/rates.py`):
  product, variant (special / regular, purchase / refinance), term in months, balance or loan-amount band,
  model-year band, jumbo, Roth / Traditional, personal / business, plus the table's own
  "Rates are effective as of …" date;
- **passages** for retrieval, grouped by section, with web-form and navigation noise removed;
- **links**, **branch records** (address, phone, lobby and drive-up hours), **fee-schedule lines**, and
  organisation facts (routing number, phone, the "About Dupaco" press-release boilerplate).

**2. Answer: structured facts first, retrieval second** (`Engine._answer`). A question goes down a chain of
handlers — routing number, organisation facts, contact facts, hours, branch address / phone, links, fee
schedule, rates, and finally BM25 passage retrieval. The first handler that recognises the question answers it.
Answers are cached per `(question, as_of)`, so asking twice is identical by construction.

**3. `as_of`.** A dated question is answered from the newest snapshot taken on or before that date, using
exactly the same code path — so "the 10-month jumbo special as of May 2026" reads the May tables (3.90% APY)
and never sees September's 4.00%. A date written inside the question ("… as of June 2026") is honoured too,
and is not treated as a word the answer must contain. A date before the first snapshot is answered from the
earliest one, and the answer's note says so; an unreadable date means "now".

**4. Pages that vanish.** A page an earlier crawl had but a later one does not is kept as background for that
later snapshot. It is searched only as a last resort (its passages score at 0.45×), the answer says the page
was missing from the latest crawl, and it is never used for rates, links, branch data or contradictions.
Promotional pages are not carried forward: a promotion that disappears has most likely ended.

## How "current" is decided (the rules)

1. **Newest snapshot wins** for questions without a date.
2. **Within a snapshot, the official rate table wins.** Trust order for a rate:
   `/rates` → product page → document → promo / landing page → calculator → blog / news.
   Ties are broken by whether the page was actually re-crawled in this snapshot (an un-refreshed page is
   probably orphaned), then by the table's own effective date. So the vehicle-affordability calculator's
   5.34% (table effective 01/01/2026) loses to the rate table's 5.39% (effective 08/31/2026), and the
   stale mortgage tables on `/homebuying-guidance` and `/mortgage-refi` lose to `/rates`.
3. **Qualifiers are part of a fact's identity.** Two rows are the same fact only if product, variant, term,
   tier and flags all match. 48- vs 60-month, standard vs jumbo, rate vs APY, personal vs business are
   different facts and are never compared. Model-year bands shift each year ("2023–26" → "2024–27"), so they
   are matched by rank (newest band, next band, …) rather than by label.
4. **A question's qualifiers must be matched exactly.** A 2025 vehicle selects the band containing 2025; a
   $15,000 balance selects the tier containing it; "APY" returns the APY only. If the question names a
   term, tier or product that no published table contains (7/1 ARM, construction loan, a 9-month
   certificate), the answer is "not listed — please contact us", never the nearest neighbour.
5. **For facts repeated in dated articles, the newest article wins.** The "About Dupaco" boilerplate gives
   19, 20, 22, 23 and 24 branches depending on the release date; the newest release says 22. Recurring
   press releases published as `…`, `…-2`, `…-3` are treated as editions of one story and the latest
   edition is used (Forbes: "fifth time", not "fourth").
6. **Ended promotions are remembered as ended.** When a URL that used to carry an offer now says "this
   offer has ended", the system keeps what the page was about and answers with the ended notice.
7. **Expired offers rank last.** A passage saying an offer "ended" or "expired", or giving an end date that
   is already past at that snapshot's date, scores at 0.3× — unless the question asks whether something is
   still available, when that passage is exactly the answer.
8. **A rate that disappeared is reported as gone.** If the current tables lack a rate an earlier snapshot
   listed (the 25-month certificate special, the HELOC introductory rate), the answer says it is no longer
   listed and has most likely ended. It does not repeat the old value.
9. **Rates stated only in text.** When no rate table covers the product, the answer must be a line of a
   current page that actually states a percentage (and the asked term, if any); otherwise "I don't know".
10. **Stale values are never repeated in the answer text.** When sources disagree, the losing value and the
   reason go in `conflict_note`, not in `text`.

## Honesty

The system declines (`confident=False`, no numbers in the text) when: the rate tables have no row for what
was asked; a named branch has no hours or address on file; a "how much / how many / when" question finds no
passage containing an amount, count or date; or the best passage covers too little of the question.

## `conflicts()`

`snapshot_kb/conflicts.py` reports contradictions in four families, each with every competing value, the
pages they came from, the value believed correct and why:

- **rate facts** shown with different values on different pages of the latest snapshot, or re-priced
  between snapshots (auto loans, mortgages, 1st Rate Checking, special certificates);
- **organisation facts** that differ across dated press releases (branch count);
- **recurring articles** whose editions disagree (Forbes recognition count);
- **facts stated as plain text** (`label: value` lines with a rate or fee) that a page changed between
  snapshots, or that two current pages state differently. None occur on the credit union's site; this is
  what finds the self-test site's contradiction.

It lists 14 contradictions rather than hundreds of table cells: the loan-amount tiers of one mortgage term
are one entry, and the long tail of a stale table (older model-year auto tiers, 15/20-year mortgage rows) is
one entry per table. Tiers and terms are never reported as conflicts with each other.

## Known limits

- Free-form answers are extractive: they quote the best passage(s), so wording is the site's, and a
  question whose words overlap an unrelated passage can still be answered with the wrong passage. For
  example "What's Dupaco's stock price?" or "What is the CEO's salary?" get a loosely related passage
  instead of "I don't know". I measured a stricter rule (all key words in one sentence) on 160 questions: it
  does not separate these from questions that must be answered, so I did not add it.
- "Does Dupaco offer X?" questions about things the site only mentions in a blog post are answered from
  that post rather than refused.
- Branch hours exist on the site only inside press releases for seven branches; other branches are refused.
- The product vocabulary (certificate, HELOC, 1st Rate Checking …) and the page-type trust order are
  written for a credit-union website; a different kind of site would need those two lists revisited.
- The conflict list is deliberately conservative; the gold list is hidden, so its granularity is a guess.

## Layout

```
solution/solution.py              build() + the three contract methods
solution/snapshot_kb/engine.py    snapshot selection, handler chain, retrieval answers, refusals
solution/snapshot_kb/pages.py     markdown -> tables, passages, links, page type / authority
solution/snapshot_kb/rates.py     rate rows with explicit qualifiers, authority-aware lookup
solution/snapshot_kb/rateqa.py    rate questions -> the right row(s), or "not listed"
solution/snapshot_kb/retrieval.py BM25 + authority / recency / expiry priors, query-focused excerpts
solution/snapshot_kb/branches.py  branch addresses, phones, hours
solution/snapshot_kb/facts.py     routing number, contact facts, link index, fee schedule
solution/snapshot_kb/conflicts.py contradiction detection and resolution
tests/smoke_test.py               contract / edge-case checks
tests/robustness_test.py          hostile input: malformed pages, huge questions, odd types
tests/app_test.py                 console server: API, security headers and every defence listed above
app/server.py                     local console server (optional; not used by the scorer)
app/static/                       console page: index.html, app.css, app.js
tests/reworded_eval*.jsonl        my own rewordings of the practice questions, same format as eval/
```

The supplied snapshots are not in this repository (they must not be redistributed). Copy the kit's
`snapshots_zip/` folder next to `harness/` before running; the scorer unpacks it on first run. Then:

```bash
python harness/run_eval.py --submission solution --eval eval/public_eval.jsonl
python harness/run_eval.py --submission solution --snapshots harness/selftest/snapshots \
    --eval harness/selftest/eval.jsonl --conflicts-gold harness/selftest/conflicts_gold.json
python tests/smoke_test.py && python tests/robustness_test.py && python tests/app_test.py
```

Security: the solution reads only the snapshot objects it is given. It makes no network calls, runs no
`eval`/`exec`/`pickle`/subprocess, writes no files, and needs no secrets. Every `answer()` and `conflicts()`
call is guarded so a bad input yields an honest "I don't know" rather than an exception, and questions are
capped at 2,000 characters to bound regular-expression work. The engine guards its answer cache and ingest
with a lock, because the scorer abandons a timed-out answer and starts the next one, so two threads can reach
it at once.

The code is checked with `ruff` (bug, security and correctness rules) and `bandit` (security). Both report
no findings; neither is needed to run anything.
