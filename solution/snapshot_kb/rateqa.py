"""Answer rate questions from the structured RateBook.

Question -> (product, qualifiers) -> rows of the authoritative table -> one short, tier-correct answer.
If the question pins down a tier / term / product that no published table contains, we refuse rather
than answer with a neighbouring tier.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from .rates import (DEPOSIT, INF, PRODUCT_NAMES, RateBook, RateRow, describe_min, describe_values, digits_for_words,
                    money_short, source_rank)
from .textutil import MONTHS, fix_unicode

RATE_WORDS = re.compile(r"\b(rates?|apr|aprs|apy|apys|interest|dividends?|yield|percent(?:age)?|earn(?:ing|s)?)\b|%", re.I)
MIN_WORDS = re.compile(r"\b(minimum|min\.?)\b.*\b(open|deposit|balance|earn|start)|\bhow much\b.*\b(to|do i need to) open\b"
                       r"|\bopening (deposit|balance)\b", re.I)

# order matters: first match wins
_PRODUCT_PATTERNS = [
    ("credit_card", r"credit cards?|\bvisa\b|platinum (?:visa|card)|rewards (?:visa|card)|balance transfers?|\bcards?' (?:apr|rate)"),
    ("heloc", r"\bhelocs?\b|home equity line|equity line of credit"),
    ("home_equity_loan", r"home equity"),
    ("home_improvement", r"home improvement"),
    ("mortgage", r"mortgages?|home loans?|\bhouse loan|home purchase loan|fixed conventional|"
                 r"\b(?:10|15|20|25|30|40)\s*-?\s*(?:year|yr)s?\b|\brefinanc\w*\b(?!.*\b(?:auto|car|vehicle|student)\b)"),
    ("boat_rv", r"\b(?:boats?|rvs?|campers?|motor ?homes?|recreational vehicles?|recreational loans?)\b"),
    ("atv", r"\b(?:atvs?|utvs?|snowmobiles?|jet ?skis?)\b"),
    ("auto", r"\b(?:auto|autos|car|cars|vehicle|vehicles|truck|trucks|motorcycle|motorcycles|suv)\b"),
    ("personal_loan", r"personal loans?|signature loans?|unsecured loans?"),
    ("ira", r"\biras?\b|\broth\b|individual retirement"),
    ("certificate", r"certificates?|\bcds?\b|term[- ]share|share certificates?|certificate of deposit"),
    ("hsa", r"health savings|\bhsas?\b"),
    ("achieve_mm", r"achieve money market|achieve\b"),
    ("money_market", r"money markets?|investor'?s choice"),
    ("high_yield", r"high[- ]yield"),
    ("bright_savings", r"bright savings|online[- ]only savings|online savings"),
    ("you_name_it", r"you[- ]name[- ]it"),
    ("holiday_club", r"holiday club|christmas club"),
    ("launchpad", r"launch ?pad"),
    ("first_rate_checking", r"1st rate|first rate checking"),
    ("free_checking", r"free checking"),
    ("checking", r"checking"),
    ("share_savings", r"share savings|\bsavings?\b"),
]
_PRODUCT_RES = [(p, re.compile(rx, re.I)) for p, rx in _PRODUCT_PATTERNS]

# Loan / account types the question may name that are NOT in any published rate table.
_UNLISTED = re.compile(
    r"\b(adjustable|arms?\b|\d+\s*/\s*\d+|fha|\bva loans?|\bva mortgage|usda|interest[- ]only|balloon|reverse mortgage|"
    r"construction|land loans?|lot loans?|bridge loans?|commercial|business loans?|small business|sba|equipment|"
    r"student|private student|payday|share[- ]secured|secured loans?|line of credit(?! \(heloc\))|"
    r"overdraft|jumbo (?:mortgage|home loan|loan)|mobile home|manufactured home|farm|agricultur\w*|"
    r"lease|leasing|investment property|second home|rental property)\b", re.I)


@dataclass
class RateQuery:
    products: list = field(default_factory=list)
    business: Optional[bool] = False
    term: Optional[int] = None            # months
    amounts: list = field(default_factory=list)
    model_year: Optional[int] = None
    flags: set = field(default_factory=set)        # jumbo special regular roth traditional purchase refinance intro new used
    want: str = ""                                  # apy / apr / div / ""
    superlative: str = ""                           # max / min
    asked_pct: Optional[float] = None
    wants_min: bool = False
    unlisted: Optional[str] = None


_TERM_SPECIAL = re.compile(r"\b\d{1,2}\s*-?\s*months?\b.*\b(?:specials?|jumbo)\b|\b(?:specials?|jumbo)\b.*\b\d{1,2}\s*-?\s*months?\b", re.I)


def _find_products(low: str) -> list:
    found = []
    for p, rx in _PRODUCT_RES:
        if rx.search(low):
            found.append(p)
    # "the 10-month fixed jumbo special" names a certificate without saying "certificate"
    if not found and _TERM_SPECIAL.search(low) and not re.search(r"loan|mortgage|card|checking", low):
        found.append("certificate")
    # resolve overlaps
    if "heloc" in found and "home_equity_loan" in found:
        found.remove("home_equity_loan")
    if "home_equity_loan" in found and "mortgage" in found and not re.search(r"mortgage|home loan", low):
        found.remove("mortgage")
    if "home_improvement" in found and "mortgage" in found and not re.search(r"mortgage|home loans?\b(?! improvement)", low):
        found.remove("mortgage")
    for specific in ("bright_savings", "you_name_it", "holiday_club", "launchpad", "hsa", "high_yield", "money_market",
                     "achieve_mm", "certificate", "ira"):
        if specific in found and "share_savings" in found and not re.search(r"share savings", low):
            found.remove("share_savings")
    if "achieve_mm" in found and "money_market" in found:
        found.remove("money_market")
    if "checking" in found and ("first_rate_checking" in found or "free_checking" in found):
        found.remove("checking")
    if "ira" in found and "certificate" in found:
        found.remove("certificate")
    if "credit_card" in found and "share_savings" in found:
        found.remove("share_savings")
    for loan in ("auto", "boat_rv", "atv", "personal_loan", "mortgage", "heloc", "home_equity_loan", "home_improvement"):
        if loan in found and "share_savings" in found and not re.search(r"share savings|savings account", low):
            found.remove("share_savings")
    return found


_AMOUNT_RE = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?\s*(k\b|thousand|million|mil\b|m\b)?", re.I)
_BARE_AMOUNT_RE = re.compile(r"(?<![\w$.,/-])(\d{1,3}(?:,\d{3})+|\d{4,7})(?![\d%/-]|\s*(?:month|year|model|-))\s*(k\b|thousand|million)?", re.I)
_K_AMOUNT_RE = re.compile(r"(?<![\w$.,])(\d{1,4})\s*(k\b|thousand|million|mil\b)", re.I)


def _amounts(low: str) -> list:
    out = []
    spans = []
    for m in _AMOUNT_RE.finditer(low):
        v = float(m.group(1).replace(",", "") + ("." + m.group(2) if m.group(2) else ""))
        suf = (m.group(3) or "").lower()
        v *= 1000 if suf in ("k", "thousand") else (1_000_000 if suf in ("million", "mil", "m") else 1)
        out.append(v)
        spans.append(m.span())
    for m in _K_AMOUNT_RE.finditer(low):
        if any(a <= m.start() < b for a, b in spans):
            continue
        v = float(m.group(1)) * (1000 if m.group(2).lower() in ("k", "thousand") else 1_000_000)
        out.append(v)
        spans.append(m.span())
    if re.search(r"balance|deposit|borrow|loan of|loan for|invest|have|put|between|worth|amount", low):
        for m in _BARE_AMOUNT_RE.finditer(low):
            if any(a <= m.start() < b for a, b in spans):
                continue
            v = float(m.group(1).replace(",", ""))
            if 1900 <= v <= 2035 and "," not in m.group(1):
                continue                              # a year, not money
            if v >= 100:
                out.append(v)
    return out


_MONTH_ALT = "|".join(sorted(MONTHS, key=len, reverse=True))
_DATE_YEAR = re.compile(rf"\b(?:{_MONTH_ALT})\.?,?\s+(?:\d{{1,2}},?\s+)?((?:19|20)\d{{2}})\b|\b(?:in|of|during|since|for|by|as of|"
                        rf"back in|late|early|mid|year)\s+((?:19|20)\d{{2}})\b(?!\s*(?:model|vehicle|car|truck|or (?:newer|older)))", re.I)
_YEAR = re.compile(r"\b((?:19|20)\d{2})\b")


def parse_rate_query(question: str, known_products: set) -> RateQuery:
    low = digits_for_words(fix_unicode(question).lower())
    rq = RateQuery()
    rq.products = _find_products(low)
    rq.wants_min = bool(MIN_WORDS.search(low))
    if re.search(r"\bbusiness|commercial\b", low):
        rq.business = True
    m = _UNLISTED.search(low)
    if m:
        rq.unlisted = m.group(0)
    # metric
    if re.search(r"\bapys?\b|annual percentage yield|\byield\b", low):
        rq.want = "apy"
    elif re.search(r"\baprs?\b|annual percentage rate", low):
        rq.want = "apr"
    elif re.search(r"dividend rate", low):
        rq.want = "div"
    # term
    tm = re.search(r"(?<![\d$.,])(\d{1,3})\s*-?\s*(?:months?|mos?\b|mo\.)", low)
    ty = re.search(r"(?<![\d$.,/])(\d{1,2})\s*-?\s*(?:years?|yrs?\b)(?!\s*-?\s*old)", low)
    if tm:
        rq.term = int(tm.group(1))
    elif ty:
        rq.term = int(ty.group(1)) * 12
    # model year (auto / atv): a 4-digit year that is not part of a date expression
    date_years = {g for mm in _DATE_YEAR.finditer(low) for g in mm.groups() if g}
    if re.search(r"auto|car\b|cars\b|vehicle|truck|motorcycle|atv|snowmobile|jet ?ski|model", low):
        for ym in _YEAR.finditer(low):
            y = ym.group(1)
            ctx = low[max(0, ym.start() - 12): ym.end() + 22]
            if y in date_years and not re.search(r"model|vehicle|car|truck|motorcycle", ctx):
                continue
            if 1980 <= int(y) <= 2035:
                rq.model_year = int(y)
                break
    if re.search(r"\b(?:brand[- ]new|new (?:car|auto|vehicle|truck|motorcycle)s?|new model)\b", low):
        rq.flags.add("new")
    if re.search(r"\bused (?:car|auto|vehicle|truck|motorcycle)s?|pre[- ]owned", low):
        rq.flags.add("used")
    # amounts
    rq.amounts = _amounts(low)
    # flags
    if "jumbo" in low:
        rq.flags.add("jumbo")
    if re.search(r"\bspecials?\b|promo(?:tional)?\b", low):
        rq.flags.add("special")
    if re.search(r"\bregular\b|non-?special|standard (?:certificate|cd|term)", low):
        rq.flags.add("regular")
    if "roth" in low:
        rq.flags.add("roth")
    if re.search(r"traditional", low):
        rq.flags.add("traditional")
    if re.search(r"refinanc|\brefi\b", low):
        rq.flags.add("refinance")
    if re.search(r"\b(purchase|buy|buying|purchasing|new home|first home)\b", low):
        rq.flags.add("purchase")
    if re.search(r"cash[- ]?out", low):
        rq.flags.add("cashout")
    if re.search(r"\bintro(?:ductory)?\b|balance transfer|promotional rate", low):
        rq.flags.add("intro")
    if re.search(r"\b(platinum)\b", low):
        rq.flags.add("platinum")
    if re.search(r"\brewards?\b", low):
        rq.flags.add("rewards")
    if re.search(r"\bpersonal (?:credit )?cards?|consumer cards?", low):
        rq.flags.add("personal_only")
    if re.search(r"\bvariable\b", low):
        rq.flags.add("variable")
    if re.search(r"\b(highest|best|top|maximum|max|most)\b", low):
        rq.superlative = "max"
    elif re.search(r"\b(lowest|cheapest|minimum rate|smallest|least)\b", low):
        rq.superlative = "min"
    pm = re.search(r"(\d+(?:\.\d+)?)\s*(?:%|percent)", low)
    if pm:
        rq.asked_pct = float(pm.group(1))
    return rq


# --------------------------------------------------------------------------- answering

@dataclass
class RateAnswer:
    text: str
    rows: list
    refused: bool = False
    note: Optional[str] = None
    # why it was refused: "unlisted" (a product the site publishes no rate for), "no_rows" (no rate table on
    # this site covers the product at all), "qualifier" (the product is there, but not that term / tier)
    reason: str = ""


def _refuse(what: str = "", reason: str = "qualifier") -> RateAnswer:
    thing = f" for {what}" if what else ""
    return RateAnswer(text=(f"I don't know the rate{thing}: it isn't listed in Dupaco's published rate tables, and I don't "
                            "want to guess. Please contact Dupaco or speak with a lender for a current quote."),
                      rows=[], refused=True, reason=reason)


def _eff_text(rows: list) -> str:
    effs = sorted({r.table.eff_date for r in rows if r.table.eff_date})
    if not effs:
        return ""
    d = effs[-1]
    return f" (Rates effective {d[5:7]}/{d[8:10]}/{d[:4]}.)"


def _tier_label(r: RateRow) -> str:
    if r.amount is None:
        return ""
    lo, hi = r.amount
    m = re.search(r"\$[\d,.]+\s*(?:[-–—]|to)\s*\$?[\d,.]+|\$[\d,.]+\s*\+|\$[\d,.]+ or less", fix_unicode(r.label))
    if m:
        return re.sub(r"\.00\b", "", m.group(0))
    return f"${lo:,.0f}+" if hi == INF else f"${lo:,.0f} – ${hi:,.0f}"


def _name(r: RateRow) -> str:
    n = PRODUCT_NAMES.get(r.product, r.product)
    if r.business and r.product != "credit_card" and "business" not in n.lower():
        n = "Business " + n
    return n


def _row_phrase(r: RateRow, want: str) -> str:
    """'<label>: <values>' for list-style answers."""
    vals = describe_values(r, want)
    p = r.product
    if p in ("certificate", "ira"):
        lab = r.label
        if p == "certificate" and re.fullmatch(r"\d+ Months?", lab.strip()):
            lab = f"{lab.strip()} certificate"
        if r.business and "business" not in lab.lower():
            lab = "Business " + lab
        if p == "ira" and r.variant == "variable":
            lab = f"Variable IRA, {lab}"
        elif p == "ira" and "special" not in lab.lower():
            lab = f"{lab} IRA certificate"
        return f"{lab}: {vals}{describe_min(r)}"
    if p == "mortgage":
        return f"{r.label}: {vals}"
    if p in ("auto", "atv", "boat_rv", "personal_loan", "home_improvement", "home_equity_loan", "heloc"):
        return f"{r.label}: {vals}"
    tier = _tier_label(r)
    return f"{tier or r.label}: {vals}"


def _select(rows: list, pred) -> Optional[list]:
    sel = [r for r in rows if pred(r)]
    return sel or None


def answer_rate(book: RateBook, rq: RateQuery, question: str) -> Optional[RateAnswer]:
    """None -> not a structured-rate question we can place; RateAnswer(refused=True) -> honest "not listed"."""
    low = fix_unicode(question).lower()
    products = [p for p in rq.products]
    if not products:
        return None

    # product named in the question that has no published rate (construction loan, 7/1 ARM, student loan ...)
    if rq.unlisted and not rq.wants_min:
        u = rq.unlisted.lower()
        keep = False
        if u in ("commercial", "business loans", "business loan", "small business") and any(p in DEPOSIT or p == "credit_card" for p in products):
            keep = True
        if u.startswith("line of credit") and "heloc" in products:
            keep = True
        if u in ("student", "private student") and "auto" not in products and "mortgage" not in products and not any(
                p in ("credit_card",) for p in products):
            keep = False
        if not keep:
            return _refuse("that product", reason="unlisted")

    answers, all_rows, notes = [], [], []
    for prod in products:
        res = _answer_product(book, rq, prod, low)
        if res is None:
            continue
        if res.refused:
            return res
        answers.append(res.text)
        all_rows.extend(res.rows)
        if res.note:
            notes.append(res.note)
    if not answers:
        return None
    return RateAnswer(text=" ".join(answers), rows=all_rows, note=" ".join(notes) or None)


def _answer_product(book: RateBook, rq: RateQuery, prod: str, low: str) -> Optional[RateAnswer]:
    want = rq.want
    if prod == "checking":
        rows = book.authoritative("free_checking", rq.business) + book.authoritative("first_rate_checking", rq.business)
        if not rows and rq.business:
            rows = book.authoritative("first_rate_checking", True)
    elif prod == "credit_card":
        # "the Platinum Visa" / "the Rewards card" without "business" means the personal card
        named = ("platinum" in rq.flags) != ("rewards" in rq.flags)
        biz = True if rq.business else (False if ("personal_only" in rq.flags or named) else None)
        rows = book.authoritative("credit_card", biz)
    else:
        rows = book.authoritative(prod, rq.business)
        if not rows and rq.business:
            return _refuse(f"a business {PRODUCT_NAMES.get(prod, prod)}")
    if not rows:
        return _refuse(PRODUCT_NAMES.get(prod, prod), reason="no_rows") if prod not in ("checking",) else None

    if rq.wants_min:
        return _answer_minimum(rows, prod)

    # ---------------- qualifier filtering (a hard qualifier that matches nothing => not published)
    if prod == "mortgage":
        if "cashout" in rq.flags or ("home equity" in low and "refinanc" in low):
            rows = _select(rows, lambda r: r.variant == "equity_refi") or rows
        elif "refinance" in rq.flags:
            rows = _select(rows, lambda r: r.variant == "refinance") or rows
        else:
            rows = _select(rows, lambda r: r.variant == "purchase") or rows
        if "relief" not in low:
            rows = _select(rows, lambda r: "relief" not in r.flags) or rows
        else:
            rows = _select(rows, lambda r: "relief" in r.flags)
            if not rows:
                return _refuse("the Mortgage Rate Relief program")
    if prod in ("certificate", "ira"):
        if "special" in rq.flags or "jumbo" in rq.flags:
            sel = _select(rows, lambda r: r.variant == "special")
            if sel is None:
                return _refuse("a special certificate")
            rows = sel
        elif "regular" in rq.flags:
            rows = _select(rows, lambda r: r.variant == "regular") or rows
        if "variable" in rq.flags and prod == "ira":
            rows = _select(rows, lambda r: r.variant == "variable") or rows
        if "jumbo" in rq.flags:
            sel = _select(rows, lambda r: "jumbo" in r.flags)
            if sel is None:
                return _refuse("a jumbo certificate")
            rows = sel
        if "roth" in rq.flags and "traditional" not in rq.flags:
            rows = _select(rows, lambda r: "roth" in r.flags) or rows
        if "traditional" in rq.flags and "roth" not in rq.flags:
            rows = _select(rows, lambda r: "traditional" in r.flags) or rows
    if prod == "heloc" and "intro" in rq.flags:
        # an introductory HELOC rate is its own fact: never answer it with the standard rate
        sel = _select(rows, lambda r: "intro" in r.flags)
        if sel is None:
            return _refuse("an introductory HELOC rate")
        rows = sel
    if prod == "credit_card":
        if "platinum" in rq.flags and "rewards" not in rq.flags:
            rows = _select(rows, lambda r: "platinum" in r.variant) or rows
        if "rewards" in rq.flags and "platinum" not in rq.flags:
            rows = _select(rows, lambda r: "rewards" in r.variant) or rows

    if rq.term is not None and any(r.term_months for r in rows):
        sel = _select(rows, lambda r: r.term_months == rq.term)
        if sel is None:
            return _refuse(f"that term")
        rows = sel
    elif rq.term is not None and prod in ("certificate", "ira", "auto", "mortgage", "personal_loan", "boat_rv", "atv",
                                          "home_equity_loan", "home_improvement"):
        return _refuse("that term")

    if prod in ("auto", "atv") and (rq.model_year or "new" in rq.flags):
        if rq.model_year:
            sel = _select(rows, lambda r: r.years and r.years[0] <= rq.model_year <= r.years[1])
            if sel is None:
                return _refuse("that model year")
            rows = sel
        else:
            rows = _select(rows, lambda r: r.tier_rank == 0) or rows

    if rq.amounts and any(r.amount for r in rows) and prod not in ("certificate", "ira"):
        lo_a, hi_a = min(rq.amounts), max(rq.amounts)
        sel = _select(rows, lambda r: r.amount is None or (r.amount[1] >= lo_a and r.amount[0] <= hi_a
                                                           and not (prod == "mortgage" and r.amount[0] >= hi_a)))
        if prod == "mortgage" and sel:
            # cumulative caps: keep the band that contains the amount; untiered terms stay
            sel = [r for r in sel if r.amount is None or (r.amount[0] < hi_a <= r.amount[1])] or sel
        if sel is None or not any(r.amount for r in sel):
            return _refuse("that amount")
        rows = [r for r in sel if r.amount] if prod != "mortgage" else sel
    elif rq.amounts and prod in ("certificate", "ira"):
        amt = max(rq.amounts)
        def min_of(r):
            mv = re.sub(r"[^\d.]", "", r.vals.get("min_earn", "") or "0")
            return float(mv) if mv else 0.0
        ok = [r for r in rows if min_of(r) <= amt]
        if ok:
            # among special rows of the same term keep the best tier the amount qualifies for
            best = {}
            for r in ok:
                k = (r.variant, r.term_months, tuple(sorted(f for f in r.flags if f in ("roth", "traditional"))))
                if k not in best or min_of(r) > min_of(best[k]):
                    best[k] = r
            rows = sorted(best.values(), key=lambda r: (r.table.order, r.idx))

    if not rows:
        return _refuse()

    # ---------------- render
    if rq.asked_pct is not None and rq.superlative == "" and re.search(r"\b(any|do|does|is|are|which|still)\b", low):
        return _render_yes_no(rows, rq, prod)
    if rq.superlative:
        return _render_superlative(rows, rq, prod)
    if prod == "credit_card":
        return _render_cards(rows, rq)
    return _render_rows(rows, rq, prod, want)


def _num_of(val: str) -> Optional[float]:
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", val or "")
    return float(m.group(1)) if m else None


def _metric_val(r: RateRow, want: str) -> Optional[float]:
    order = [want] if want else []
    order += ["apy", "apr", "rate", "div"]
    for k in order:
        v = _num_of(r.vals.get(k, ""))
        if v is not None:
            return v
    return None


def _metric_name(r: RateRow, want: str) -> str:
    for k in ([want] if want else []) + ["apy", "apr", "rate", "div"]:
        if _num_of(r.vals.get(k, "")) is not None:
            return {"apy": "APY", "apr": "APR", "rate": "rate", "div": "dividend rate"}[k]
    return "rate"


def _render_superlative(rows, rq, prod) -> RateAnswer:
    scored = [(r, _metric_val(r, rq.want)) for r in rows]
    scored = [(r, v) for r, v in scored if v is not None]
    if not scored:
        return _refuse()
    pick = max(scored, key=lambda x: x[1]) if rq.superlative == "max" else min(scored, key=lambda x: x[1])
    r, v = pick
    same = [x for x, vv in scored if vv == v]
    r = same[0]
    word = "highest" if rq.superlative == "max" else "lowest"
    name = _name(r)
    metric = _metric_name(r, rq.want)
    val = r.vals.get({"APY": "apy", "APR": "apr", "rate": "rate", "dividend rate": "div"}[metric], "")
    tier = _tier_label(r)
    if prod in ("certificate", "ira"):
        where = f"the {r.label}{describe_min(r)}"
    elif tier:
        where = f"balances of {tier}" if prod in DEPOSIT else f"loans of {tier}"
        if r.term_months:
            where += f" ({r.term_months} months)"
    else:
        where = r.label
    text = f"The {word} {name} {metric} is {val}, for {where}.{_eff_text([r])}"
    return RateAnswer(text=text, rows=[r])


def _render_yes_no(rows, rq, prod) -> RateAnswer:
    match = [r for r in rows if any(_num_of(r.vals.get(k, "")) == rq.asked_pct for k in ("apy", "apr", "div", "rate"))]
    name = _name(rows[0]) if len({r.product for r in rows}) == 1 else "these accounts"
    if match:
        body = "; ".join(_row_phrase(r, rq.want) for r in match[:6])
        return RateAnswer(text=f"Yes. {name}: {body}.{_eff_text(match)}", rows=match)
    vals = [(r, _metric_val(r, rq.want or ("apy" if prod in DEPOSIT else "apr"))) for r in rows]
    vals = [(r, v) for r, v in vals if v is not None]
    if not vals:
        return _refuse()
    if prod not in DEPOSIT and prod != "checking":
        low_r, _ = min(vals, key=lambda x: x[1])
        metric = _metric_name(low_r, rq.want)
        key = {"APY": "apy", "APR": "apr", "rate": "rate", "dividend rate": "div"}[metric]
        text = (f"No. That rate is not in Dupaco's current published {name} rates. The lowest published {name} rate "
                f"is {low_r.vals.get(key, '')} {metric}" + (f" ({low_r.label})" if low_r.label else "") + f".{_eff_text([low_r])}")
        return RateAnswer(text=text, rows=[low_r])
    top_r, top_v = max(vals, key=lambda x: x[1])
    metric = _metric_name(top_r, rq.want)
    key = {"APY": "apy", "APR": "apr", "rate": "rate", "dividend rate": "div"}[metric]
    tier = _tier_label(top_r)
    where = f" (balances of {tier})" if tier and prod in DEPOSIT else (f" ({top_r.label})" if top_r.label and not tier else "")
    text = (f"No. None of the published {name} tiers pays that. The {name} tiers top out at "
            f"{top_r.vals.get(key, '')} {metric}{where}.{_eff_text([top_r])}")
    return RateAnswer(text=text, rows=[top_r])


def _render_cards(rows, rq) -> RateAnswer:
    cards: dict = {}
    for r in rows:
        cards.setdefault(r.variant, []).append(r)
    order = ["platinum", "rewards", "business platinum", "business rewards"]
    parts, used = [], []
    for name in order + [c for c in cards if c not in order]:
        rs = cards.get(name)
        if not rs:
            continue
        std = [r for r in rs if "intro" not in r.flags]
        intro = [r for r in rs if "intro" in r.flags]
        disp = " ".join(w.capitalize() for w in name.split()) + " Visa"
        if "intro" in rq.flags and intro and len(cards) == 1:
            seg = f"{disp}: introductory balance-transfer rate {intro[0].vals.get('apr', '')} APR"
            if std:
                seg += f" (the standard rate is {std[0].vals.get('apr', '')} APR)"
            used += intro + std
        elif std:
            seg = f"{disp}: {std[0].vals.get('apr', '')} APR"
            if intro and len(cards) <= 2:
                iv = re.match(r"\s*(\d+(?:\.\d+)?%)", intro[0].vals.get("apr", ""))
                if iv:
                    seg += f" standard rate ({iv.group(1)} is only the introductory balance-transfer APR)"
            used += std + (intro if len(cards) <= 2 else [])
        else:
            continue
        parts.append(seg)
    if not parts:
        return _refuse()
    lead = "Dupaco's credit card APRs: " if len(parts) > 1 else ""
    return RateAnswer(text=lead + "; ".join(parts) + "." + _eff_text(used), rows=used)


def _render_rows(rows, rq, prod, want) -> RateAnswer:
    by_prod: dict = {}
    for r in rows:
        by_prod.setdefault((r.product, r.business), []).append(r)
    segs = []
    for (p, biz), rs in by_prod.items():
        name = _name(rs[0])
        if p in ("certificate", "ira"):
            body = "; ".join(_row_phrase(r, want) for r in rs)
            lead = "" if len(rs) <= 2 else ("Current certificate rates: " if p == "certificate" else "Current IRA rates: ")
            segs.append(f"{lead}{body}.")
        elif p == "mortgage":
            kind = {"purchase": "purchase", "refinance": "refinance", "equity_refi": "home equity (cash-out) refinance"}.get(rs[0].variant, "")
            rs_sorted = sorted(rs, key=lambda r: (-(r.term_months or 0), r.amount[1] if r.amount else 0))
            body = "; ".join(_row_phrase(r, want) for r in rs_sorted)
            segs.append(f"Current home loan {kind} rates: {body}.")
        elif p in DEPOSIT:
            if len(rs) == 1:
                r = rs[0]
                tier = _tier_label(r)
                vals = describe_values(r, want)
                if vals.startswith("no dividend"):
                    segs.append(f"{name}: {vals}.")
                elif tier and (rq.amounts or r.amount and r.amount[1] != INF and len(rs) == 1 and _tiers_in_table(r) > 1):
                    segs.append(f"{name} pays {vals} on balances of {tier}.")
                elif tier and _tiers_in_table(r) > 1:
                    segs.append(f"{name} pays {vals} on balances of {tier}.")
                else:
                    segs.append(f"{name} pays {vals}." + (f" (Balance tier: {tier}.)" if tier else ""))
            else:
                body = "; ".join(_row_phrase(r, want) for r in rs)
                segs.append(f"{name} rates by balance: {body}.")
        else:
            if len(rs) == 1:
                r = rs[0]
                v = describe_values(r, want).rstrip(". ")
                segs.append(f"The {name} rate for {r.label} is as low as {v}." if r.label
                            else f"The {name} rate is as low as {v}.")
            else:
                body = "; ".join(_row_phrase(r, want) for r in rs)
                segs.append(f"Current {name} rates (as low as): {body}.")
    return RateAnswer(text=" ".join(segs) + _eff_text(rows), rows=rows)


def _tiers_in_table(r: RateRow) -> int:
    return sum(1 for cells in r.table.rows if cells)


def _answer_minimum(rows, prod) -> Optional[RateAnswer]:
    segs, used = [], []
    seen = set()
    for r in rows:
        mo, me = money_short(r.vals.get("min_open", "")), money_short(r.vals.get("min_earn", ""))
        if not re.search(r"\d", mo + me):
            continue
        name = r.label if r.product in ("certificate", "ira") else _name(r)
        key = (name, mo, me if r.product in ("certificate", "ira") else "")
        if key in seen:
            continue
        seen.add(key)
        bits = []
        if re.search(r"\d", mo):
            bits.append(f"{mo} minimum to open")
        if re.search(r"\d", me) and r.product in ("certificate", "ira"):
            bits.append(f"{me} minimum")
        if bits:
            segs.append(f"{name}: {', '.join(bits)}")
            used.append(r)
    if not segs:
        return None
    return RateAnswer(text="; ".join(segs[:10]) + ".", rows=used)
