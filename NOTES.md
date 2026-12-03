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
| Answer latency p95 | ~0.05 s |
| Ingest, all five snapshots | ~17–21 s |

The one practice item not at full marks (`dup-005`) has an empty `must_include` list, so without the
optional LLM judge it scores 0 for every submission.

The hidden set rewords the practice questions, so I wrote two sets of my own rewordings and scored them with
the same scorer (`tests/reworded_eval.jsonl`, 78 rewordings plus the originals; `tests/reworded_eval_2.jsonl`,
48 more). On first run they scored 0.946 and 0.962; both now score 1.0 with 0 trap hits. The misses in both
were used to fix the system, so treat them as regression tests, not as an estimate of the hidden score.
`tests/smoke_test.py` checks the contract and edge cases (calls before ingest, odd `as_of` formats, empty or
non-English questions, determinism across two independent builds).

## Why no LLM

Two of the four pillars reward determinism and speed, and the accuracy pillar zeroes any answer that repeats a
stale number. A rules-and-retrieval system gives the same answer every time, answers in milliseconds, needs no
key on the grading machine, and — most importantly — can be made to *never* quote a value from a page it
has already judged stale. The cost is that free-form questions are answered extractively (quoted from the
site) rather than rephrased.

## How it works

**1. Ingest: keep history, not just the latest copy.** Every snapshot becomes its own knowledge base
(`knowledge/engine.py: SnapshotKB`); nothing is overwritten. Each page is parsed (`knowledge/pages.py`) into:

- **rate tables** → one structured row per fact, with its qualifiers made explicit (`knowledge/rates.py`):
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
and never sees September's 4.00%. A date written inside the question ("… as of June 2026") is honoured too.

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
7. **Stale values are never repeated in the answer text.** When sources disagree, the losing value and the
   reason go in `conflict_note`, not in `text`.

## Honesty

The system declines (`confident=False`, no numbers in the text) when: the rate tables have no row for what
was asked; a named branch has no hours or address on file; a "how much / how many / when" question finds no
passage containing an amount, count or date; or the best passage covers too little of the question.

## `conflicts()`

`knowledge/conflicts.py` reports contradictions in three families, each with every competing value, the
pages they came from, the value believed correct and why:

- **rate facts** shown with different values on different pages of the latest snapshot, or re-priced
  between snapshots (auto loans, mortgages, 1st Rate Checking, special certificates);
- **organisation facts** that differ across dated press releases (branch count);
- **recurring articles** whose editions disagree (Forbes recognition count).

It lists 14 contradictions rather than hundreds of table cells: the loan-amount tiers of one mortgage term
are one entry, and the long tail of a stale table (older model-year auto tiers, 15/20-year mortgage rows) is
one entry per table. Tiers and terms are never reported as conflicts with each other.

## Known limits

- Free-form answers are extractive: they quote the best passage(s), so wording is the site's, and a
  question whose words overlap an unrelated passage can still be answered with the wrong passage.
- "Does Dupaco offer X?" questions about things the site only mentions in a blog post are answered from
  that post rather than refused.
- Branch hours exist on the site only inside press releases for seven branches; other branches are refused.
- The product vocabulary (certificate, HELOC, 1st Rate Checking …) and the page-type trust order are
  written for a credit-union website; a different kind of site would need those two lists revisited.
- The conflict list is deliberately conservative; the gold list is hidden, so its granularity is a guess.

## Layout

```
solution/solution.py            build() + the three contract methods
solution/knowledge/engine.py    snapshot selection, handler chain, retrieval answers, refusals
solution/knowledge/pages.py     markdown -> tables, passages, links, page type / authority
solution/knowledge/rates.py     rate rows with explicit qualifiers, authority-aware lookup
solution/knowledge/rateqa.py    rate questions -> the right row(s), or "not listed"
solution/knowledge/retrieval.py BM25 + authority / recency priors, query-focused excerpts
solution/knowledge/branches.py  branch addresses, phones, hours
solution/knowledge/facts.py     routing number, contact facts, link index, fee schedule
solution/knowledge/conflicts.py contradiction detection and resolution
tests/smoke_test.py             contract / edge-case checks (python tests/smoke_test.py)
tests/reworded_eval*.jsonl      my own rewordings of the practice questions, same format as eval/
```

The supplied snapshots are not in this repository (they must not be redistributed). Copy the kit's
`snapshots_zip/` folder next to `harness/` before running; the scorer unpacks it on first run.
