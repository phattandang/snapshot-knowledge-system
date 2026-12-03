"""Find the places where the website contradicts itself, and say which value is right and why.

Three kinds of contradiction are reported:

1. Rate facts - the same fact (product + term + tier) shown with different values on different pages of
   the latest snapshot (a stale calculator / promo / guide page vs. the rate table), or changed between
   snapshots. Tiers and terms are part of the fact's identity, so "48-month vs 60-month" is never a conflict.
2. Organisation facts repeated in dated press-release boilerplate (e.g. the number of branches).
3. Recurring articles whose editions disagree ("the fourth time ..." / "the fifth time ...").

Resolution rule: the authoritative page in the newest snapshot wins (rate table > product page > promo /
calculator / guide > blog / news; newest effective date; newest dated article).
"""
from __future__ import annotations

import re
from typing import Optional

from .rates import DEPOSIT, PRODUCT_NAMES, RateRow, source_rank
from .textutil import pretty_date, uniq


def _pct(v: str) -> Optional[float]:
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", v or "")
    return float(m.group(1)) if m else None


def _sig(r: RateRow) -> tuple:
    """Comparable value signature of a row."""
    return tuple((k, _pct(r.vals.get(k, ""))) for k in ("div", "apy", "rate", "apr") if _pct(r.vals.get(k, "")) is not None)


def _differs(a: RateRow, b: RateRow) -> bool:
    da, db = dict(_sig(a)), dict(_sig(b))
    shared = set(da) & set(db)
    return bool(shared) and any(abs(da[k] - db[k]) > 1e-9 for k in shared)


def _vals(r: RateRow) -> list[str]:
    out = []
    for k in ("div", "rate", "apy", "apr"):
        v = r.vals.get(k, "")
        if _pct(v) is not None:
            m = re.search(r"\d+(?:\.\d+)?\s*%", v)
            out.append(m.group(0).replace(" ", ""))
    return out


def _fmt(r: RateRow) -> str:
    if r.product in DEPOSIT:
        d, a = r.vals.get("div", ""), r.vals.get("apy", "")
        return f"{a} APY" + (f" ({d} dividend rate)" if d else "") if a else f"{d} dividend rate"
    rate, apr = r.vals.get("rate", ""), r.vals.get("apr", "")
    return f"{rate} rate / {apr} APR" if rate and apr else (f"{apr} APR" if apr else f"{rate} rate")


def _topic(r: RateRow) -> str:
    p = r.product
    name = PRODUCT_NAMES.get(p, p)
    biz = "business " if r.business else ""
    if p == "auto":
        return (f"{r.term_months}-month auto loan APR, {r.label} ({r.term_months} month auto & motorcycle loan rate, "
                f"car / vehicle loan)")
    if p == "mortgage":
        kind = {"purchase": "purchase", "refinance": "refinance", "equity_refi": "home equity cash-out refinance"}.get(r.variant, "")
        yrs = (r.term_months or 0) // 12
        return (f"{yrs}-year fixed mortgage {kind} rate / APR ({yrs} year fixed conventional home loan {kind} rates)")
    if p in ("certificate", "ira"):
        t = f"{r.term_months}-month " if r.term_months else ""
        kind = "IRA certificate" if p == "ira" else "certificate"
        return (f"{biz}{r.label}: {t}{'jumbo ' if 'jumbo' in r.flags else ''}{kind} "
                f"{'special ' if r.variant == 'special' else ''}APY / dividend rate ({r.term_months} month CD rate)")
    if p in DEPOSIT:
        return f"{biz}{name} APY / dividend rate, balance tier {r.label} ({name.lower()} interest rate)"
    t = f"{r.term_months}-month " if r.term_months else ""
    return f"{biz}{t}{name} APR, {r.label} ({name.lower()} rate)"


def _src(r: RateRow, kb_id: str) -> tuple:
    eff = f", effective {r.table.eff_date}" if r.table.eff_date else ""
    return (r.page.url, kb_id, f"{r.label}: {_fmt(r)}{eff}")


# Rate changes between snapshots are reported for these products even when no stale copy survives on the
# live site (special certificates are re-priced in place). For everything else a change over time is only
# listed alongside a stale copy, which is what makes it a contradiction a member can actually run into.
_TEMPORAL_PRODUCTS = {"certificate"}
_HISTORY_WITH_STALE = {"auto", "first_rate_checking"}


def _rate_conflicts(engine) -> list[tuple]:
    kbs = engine.kbs
    latest = kbs[-1]
    book = latest.book
    entries: list[tuple[tuple, dict]] = []
    seen_keys = set()
    for product in sorted(book.products()):
        for business in (False, True):
            for cur in book.authoritative(product, business):
                key = cur.key
                if key in seen_keys or not _sig(cur):
                    continue
                seen_keys.add(key)
                # (a) other pages of the latest snapshot that state the same fact with a different value
                stale = [c for c in book.copies(cur) if c is not cur and _differs(cur, c)]
                # (b) what the authoritative table said in earlier snapshots
                history = []
                if not business and (product in _TEMPORAL_PRODUCTS or (stale and product in _HISTORY_WITH_STALE)):
                    for kb in kbs[:-1]:
                        old = next((o for o in kb.book.authoritative(product, business) if o.key == key), None)
                        if old is not None and _differs(cur, old):
                            history.append((kb, old))
                if not stale and not history:
                    continue
                values, sources = [], []
                values += _vals(cur)
                sources.append(_src(cur, latest.id))
                for c in sorted(stale, key=lambda r: source_rank(r.table)):
                    values += _vals(c)
                    sources.append(_src(c, latest.id))
                for kb, old in history:
                    values += _vals(old)
                    sources.append(_src(old, kb.id))
                values = uniq(values)
                why = []
                if stale:
                    pages = uniq(c.page.path for c in stale)
                    effs = uniq(c.table.eff_date for c in stale if c.table.eff_date)
                    why.append(f"{', '.join(pages[:4])} still show{'s' if len(pages) == 1 else ''} an older copy of the table"
                               + (f" (effective {', '.join(effs)})" if effs else ""))
                if history:
                    steps = uniq(f"{_fmt(o)} as of {kb.date}" for kb, o in history)
                    why.append("the rate changed between snapshots (" + "; ".join(steps[-4:]) + ")")
                eff = f", effective {cur.table.eff_date}" if cur.table.eff_date else ""
                reason = (f"{cur.page.path} is the authoritative, most recently updated rate table{eff} in the newest "
                          f"snapshot ({latest.date}); " + "; ".join(why) + ".")
                # salience: headline tiers / terms first, long tail (older model years, shorter terms) last
                long_tail = (cur.tier_rank > 0) or (product == "mortgage" and (cur.term_months or 0) < 360)
                order = {"auto": 0, "first_rate_checking": 1, "mortgage": 2, "certificate": 3}.get(product, 4)
                prio = (1 if long_tail else 0, order, 0 if stale else 1, cur.variant, cur.table.order, cur.idx)
                entries.append((prio, {"topic": _topic(cur), "values": values, "sources": sources[:8],
                                       "resolution": _fmt(cur), "reason": reason, "_row": cur}))
    # One entry per contradiction a member would run into, not one per table cell:
    #   * the loan-amount tiers of a 30-year mortgage are one published line item;
    #   * the long tail of a stale table (older model-year auto tiers, 15/20-year mortgage rows) is the
    #     same stale copy as the headline rows, so it is reported once per table rather than row by row.
    merged: list[tuple[tuple, dict]] = []
    groups: dict = {}
    for prio, e in entries:
        r = e.pop("_row")
        gkey = None
        if r.product == "mortgage" and (r.term_months or 0) >= 360:
            gkey = ("mortgage", r.variant, r.term_months, r.business)
        elif r.product == "mortgage":
            gkey = ("mortgage-shorter", r.business)
        elif r.product in ("auto", "atv") and r.tier_rank > 0:
            gkey = (r.product + "-older", r.business)
        if gkey is None:
            merged.append((prio, e))
            continue
        g = groups.setdefault(gkey, {"prio": prio, "e": e, "rows": []})
        g["rows"].append(r)
        if g["e"] is not e:
            g["e"]["values"] = uniq(g["e"]["values"] + e["values"])
            g["e"]["sources"] = uniq(g["e"]["sources"] + e["sources"])[:12]
            g["prio"] = min(g["prio"], prio)
    for gkey, g in groups.items():
        rows = g["rows"]
        if gkey[0] == "mortgage":
            rows = sorted(rows, key=lambda r: r.amount[1] if r.amount else 0)
            g["e"]["resolution"] = "; ".join(f"{_fmt(r)} ({re.sub(r'^.*Conventional ', '', r.label)})" for r in rows)
        elif gkey[0] == "mortgage-shorter":
            g["e"]["topic"] = ("15-year and 20-year fixed mortgage rate / APR, purchase and refinance "
                               "(15 year / 20 year fixed conventional home loan rates)")
            g["e"]["resolution"] = "; ".join(f"{r.label}: {_fmt(r)}" for r in rows)
        else:
            tiers = uniq(re.sub(r",.*$", "", r.label) for r in rows)
            g["e"]["topic"] = (f"Auto loan APR for older model-year tiers ({'; '.join(tiers)}), all terms "
                               f"(used car / vehicle loan rates)")
            g["e"]["resolution"] = "; ".join(f"{r.label}: {_fmt(r)}" for r in rows)
        merged.append((g["prio"], g["e"]))
    merged.sort(key=lambda x: x[0])
    return merged


# --------------------------------------------------------------------------- organisation facts

def _org_conflicts(engine) -> list[dict]:
    latest = engine.kbs[-1]
    stats = latest.facts.stats
    if len(stats) < 2:
        return []
    out = []
    cur = stats[-1]
    by_val: dict = {}
    for s in stats:
        by_val.setdefault(s.branches, []).append(s)
    if len(by_val) > 1:
        ordered = sorted(by_val.items(), key=lambda kv: kv[1][-1].page.article_date)        # oldest last-seen first
        values = [f"{v} branch office locations" for v, _ in ordered]
        sources = [(ss[-1].page.url, latest.id, f"{ss[-1].sentence} ({pretty_date(ss[-1].page.article_date)})")
                   for _, ss in ordered][-8:]
        out.append({
            "topic": "Number of Dupaco branch office locations (how many branches / branch count)",
            "values": values,
            "sources": sources,
            "resolution": f"{cur.branches} branch office locations",
            "reason": (f"The count is repeated in the 'About Dupaco' boilerplate of dated press releases; the newest release "
                       f"({pretty_date(cur.page.article_date)}) says {cur.branches}. Older releases and blog posts were never "
                       f"updated after branches opened or closed."),
        })
    return out


# --------------------------------------------------------------------------- recurring articles

_ORD = "first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|eleventh|twelfth"
_ORD_RE = re.compile(rf"\b(?:the|a|its)\s+({_ORD})\s+(consecutive\s+|straight\s+)?(time|year)\b[^.]{{0,80}}", re.I)


def _series_conflicts(engine) -> list[dict]:
    latest = engine.kbs[-1]
    out = []
    for key, pages in sorted(latest.series.items()):
        if len(pages) < 2 or not key.startswith("news:"):
            continue
        found = []
        for pg in pages:
            lead = " ".join(p.text for p in pg.passages[:2] if not p.boiler)
            m = _ORD_RE.search(lead)
            if m:
                found.append((pg, f"{m.group(1).lower()} {m.group(3).lower()}", m.group(0).strip()))
        if len({f[1] for f in found}) < 2:
            continue
        newest = found[-1]
        subject = re.sub(r"\s+", " ", newest[0].title)
        out.append({
            "topic": f"{subject} - how many times / which consecutive year (count stated in each edition of the article)",
            "values": uniq(f[1] for f in found),
            "sources": [(f[0].url, latest.id, f"{f[2]} ({pretty_date(f[0].article_date)})") for f in found],
            "resolution": newest[1],
            "reason": (f"The same announcement is re-published as new editions; the newest edition "
                       f"({pretty_date(newest[0].article_date)}) supersedes the earlier ones."),
        })
    return out


def find_conflicts(engine) -> list[dict]:
    if not engine.kbs:
        return []
    rates = _rate_conflicts(engine)
    head = [e for prio, e in rates if prio[0] == 0]
    tail = [e for prio, e in rates if prio[0] != 0]
    return head + _org_conflicts(engine) + _series_conflicts(engine) + tail
