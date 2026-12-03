"""Structured rate facts: every published rate table row becomes a RateRow with explicit qualifiers
(product, term, balance / loan-amount tier, model-year tier, jumbo, Roth/Traditional, business ...).

Keeping the qualifiers explicit is what stops "48-month vs 60-month" or "standard vs jumbo" from being
read as a contradiction, and lets us tell a stale copy of a table from the authoritative one.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Optional

from .pages import RATE_RANK, PageDoc, Table
from .textutil import fix_unicode, money_values

INF = float("inf")

# --------------------------------------------------------------------------- products

PRODUCT_NAMES = {
    "share_savings": "Share Savings",
    "bright_savings": "Bright Savings",
    "you_name_it": "You-Name-It Savings",
    "holiday_club": "Holiday Club Savings",
    "launchpad": "Launchpad Savings",
    "money_market": "Investor's Choice Money Market",
    "achieve_mm": "Achieve Money Market",
    "high_yield": "High-Yield Savings",
    "certificate": "certificate",
    "ira": "IRA",
    "hsa": "Health Savings Account",
    "free_checking": "Free Checking",
    "first_rate_checking": "1st Rate Checking",
    "auto": "auto & motorcycle loan",
    "credit_card": "credit card",
    "mortgage": "home loan",
    "heloc": "Home Equity Line of Credit (HELOC)",
    "home_equity_loan": "Home Equity Loan",
    "home_improvement": "Home Improvement Loan",
    "personal_loan": "Personal Loan",
    "boat_rv": "Boat & RV loan",
    "atv": "ATV, Snowmobile & Jet Ski loan",
}
DEPOSIT = {"share_savings", "bright_savings", "you_name_it", "holiday_club", "launchpad", "money_market",
           "achieve_mm", "high_yield", "certificate", "ira", "hsa", "free_checking", "first_rate_checking"}


@dataclass
class RateRow:
    product: str
    variant: str                 # special / regular / variable / purchase / refinance / equity_refi / card name ...
    business: bool
    label: str                   # human label of the row
    table: Table
    idx: int
    term_months: Optional[int] = None
    amount: Optional[tuple] = None        # (lo, hi) balance or loan-amount tier
    years: Optional[tuple] = None         # (lo, hi) model years
    flags: frozenset = frozenset()
    vals: dict = field(default_factory=dict)   # div / apy / apr / rate / points / payment / min_open / min_earn
    tier_rank: int = 0           # position of this row's tier among the table's tiers (0 = first listed)

    @property
    def page(self) -> PageDoc:
        return self.table.page

    @property
    def key(self) -> tuple:
        """Identity of the *fact* (independent of which page shows it)."""
        tier = None
        if self.years is not None:
            tier = ("yr", self.tier_rank)                     # model-year bands shift every year -> use rank
        elif self.amount is not None:
            lo, hi = self.amount
            tier = ("amt", round(lo), "inf" if hi == INF else round(hi))
        return (self.product, self.variant, self.business, self.term_months, tier,
                tuple(sorted(f for f in self.flags if f in KEY_FLAGS)))

    def main_value(self) -> Optional[str]:
        for k in ("apy", "apr", "rate", "div"):
            if self.vals.get(k):
                return self.vals[k]
        return None


KEY_FLAGS = {"jumbo", "roth", "traditional", "intro", "relief"}

# --------------------------------------------------------------------------- label parsing

_WORDNUM = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fifteen": 15, "seventeen": 17, "eighteen": 18, "twenty": 20,
    "twenty-four": 24, "twenty four": 24, "twenty-five": 25, "twenty five": 25, "thirty": 30, "thirty-six": 36,
    "thirty six": 36, "forty-eight": 48, "forty eight": 48, "sixty": 60, "seventy-two": 72, "seventy two": 72,
    "eighty-four": 84, "eighty four": 84, "ninety-six": 96, "ninety six": 96,
}
_WORDNUM_RE = re.compile(r"\b(" + "|".join(sorted(_WORDNUM, key=len, reverse=True)) + r")\b(?=[- ]?(?:month|year|yr|mo\b))", re.I)

_TERM_M = re.compile(r"(?<![\d$.,])(\d{1,3})\s*-?\s*(?:months?|mos?\b|mo\.|mth)", re.I)
_TERM_Y = re.compile(r"(?<![\d$.,/])(\d{1,2})\s*-?\s*(?:years?|yrs?\b|yr\.)(?!\s*-?\s*old)", re.I)


def digits_for_words(text: str) -> str:
    return _WORDNUM_RE.sub(lambda m: str(_WORDNUM[m.group(1).lower()]), text)


def parse_term(text: str) -> Optional[int]:
    t = digits_for_words(text)
    m = _TERM_M.search(t)
    if m:
        return int(m.group(1))
    m = _TERM_Y.search(t)
    if m:
        return int(m.group(1)) * 12
    return None


def _num(s: str) -> float:
    return float(s.replace(",", ""))


_RANGE_RE = re.compile(r"\$\s?([\d,]+(?:\.\d+)?)\s*(?:-|–|—|to)\s*\$?\s?([\d,]+(?:\.\d+)?)")
_PLUS_RE = re.compile(r"\$\s?([\d,]+(?:\.\d+)?)\s*(?:\+|and (?:up|over|above)|or more)")
_LESS_RE = re.compile(r"\$\s?([\d,]+(?:\.\d+)?)\s*or less")


def parse_amount_tier(text: str) -> Optional[tuple]:
    t = fix_unicode(text)
    m = _RANGE_RE.search(t)
    if m:
        return (_num(m.group(1)), _num(m.group(2)))
    m = _PLUS_RE.search(t)
    if m:
        return (_num(m.group(1)), INF)
    m = _LESS_RE.search(t)
    if m:
        return (0.0, _num(m.group(1)))
    return None


_YEARS_RE = re.compile(r"\b((?:19|20)\d{2})\s*(?:-|–|—|to)\s*((?:19|20)?\d{2})\b")
_YEAR1_RE = re.compile(r"\b((?:19|20)\d{2})\b")


def parse_model_years(text: str) -> Optional[tuple]:
    t = fix_unicode(text)
    if "model year" not in t.lower():
        return None
    m = _YEARS_RE.search(t)
    if m:
        a = int(m.group(1))
        b = int(m.group(2))
        if b < 100:
            b += (a // 100) * 100
        return (min(a, b), max(a, b))
    m = _YEAR1_RE.search(t)
    if m:
        y = int(m.group(1))
        if re.search(r"older|earlier|prior|before", t, re.I):
            return (0, y)
        return (y, y)
    return None


# --------------------------------------------------------------------------- table -> rows

def _role(header: str) -> str:
    h = header.lower()
    # a promotional table shows an introductory rate and the standard rate that follows it; the standard
    # rate is the comparable fact ("div"/"apy"), the introductory one is kept separately
    if "after promo" in h:
        return "apy" if ("apy" in h or "yield" in h) else "div"
    if re.search(r"for (?:the )?(?:1st|first) \d+ months|promotional|introductory", h):
        return "apy_promo" if ("apy" in h or "yield" in h) else "div_promo"
    if "dividend rate" in h:
        return "div"
    if "annual percentage yield" in h or re.search(r"\bapy\b", h):
        return "apy"
    if "annual percentage rate" in h or re.search(r"\bapr\b", h):
        return "apr"
    if h.strip() in ("rate", "interest rate"):
        return "rate"
    if "point" in h:
        return "points"
    if "payment" in h:
        return "payment"
    if "min" in h and "open" in h:
        return "min_open"
    if "min" in h and ("earn" in h or "balance" in h):
        return "min_earn"
    if "max" in h and "balance" in h:
        return "max_bal"
    if "balance" in h or "tier" in h:
        return "tier"
    if h.strip() in ("term", "term length"):
        return "term"
    return "label"


_SKIP_TITLE = re.compile(r"^(explore|learn more|apply|open my|see details|compare|category)", re.I)


def _table_product(tb: Table) -> Optional[tuple]:
    """(product, variant, business) for a table, or None if it is not a published rate table."""
    hdr0 = tb.headers[0].lower() if tb.headers else ""
    if hdr0 in ("category", "") or not any("%" in c or re.fullmatch(r"\d{1,2}\.\d{2}", c) for r in tb.rows for c in r):
        return None
    title = tb.title if not _SKIP_TITLE.match(tb.title or "") else ""
    group = tb.group if not _SKIP_TITLE.match(tb.group or "") else ""
    row0 = tb.rows[0][0] if tb.rows and tb.rows[0] else ""
    path = tb.page.path
    lab = f"{title} | {hdr0} | {row0}".lower()
    ctx = f"{lab} | {group} | {tb.heading} | {tb.page.title}".lower()
    business = "business" in lab or path.startswith("/business")
    roles = [_role(h) for h in tb.headers]

    def out(p, v=""):
        return (p, v, business)

    if "payment" in roles and "points" in roles:                      # mortgage-style table
        if "home equity" in title.lower():
            return out("mortgage", "equity_refi")
        if row0.lower().startswith("refinance") or "refinanc" in title.lower():
            return out("mortgage", "refinance")
        return out("mortgage", "purchase")
    if re.search(r"platinum|rewards|visa|credit card", lab):
        return out("credit_card", "")
    if "achieve" in lab:
        return out("achieve_mm")
    if re.search(r"investor'?s choice|money market", lab):
        return out("money_market")
    if "high-yield" in lab or "high yield" in lab:
        return out("high_yield")
    if re.search(r"\bira", lab):
        v = "special" if "special" in lab else ("variable" if "variable" in lab or "$" in row0 else "regular")
        return out("ira", v)
    if "certificate" in lab or (title.lower() in ("special", "regular") and "certificate" in ctx):
        v = "special" if "special" in lab else "regular"
        return out("certificate", v)
    if "health savings" in lab or ("health savings" in group.lower()):
        return out("hsa")
    if "bright savings" in lab or "online savings" in tb.page.title.lower() and "saving" in lab:
        return out("bright_savings")
    if re.search(r"you[- ]name[- ]it", lab):
        return out("you_name_it")
    if "holiday club" in lab:
        return out("holiday_club")
    if "launchpad" in lab:
        return out("launchpad")
    if "share savings" in lab:
        return out("share_savings")
    if "free checking" in lab:
        return out("free_checking")
    if "1st rate checking" in lab or "first rate checking" in lab:
        return out("first_rate_checking")
    if re.search(r"atv|snowmobile|jet ski", lab):
        return out("atv")
    if re.search(r"boat|\brv\b", lab):
        return out("boat_rv")
    if re.search(r"auto|motorcycle|vehicle", lab) or ("model year" in row0.lower() and "auto" in ctx):
        return out("auto")
    if "heloc" in lab or "home equity line" in lab:
        return out("heloc")
    if "home equity loan" in lab:
        return out("home_equity_loan")
    if "home improvement" in lab:
        return out("home_improvement")
    if "personal loan" in lab:
        return out("personal_loan")
    # promo pages that show the 1st Rate Checking tiers under a marketing heading
    if "checking" in ctx and "tier" in roles and ("apy" in roles):
        return out("first_rate_checking")
    return None


def rows_from_table(tb: Table) -> list[RateRow]:
    spec = _table_product(tb)
    if spec is None:
        return []
    product, variant, business = spec
    roles = [_role(h) for h in tb.headers]
    out: list[RateRow] = []
    for i, cells in enumerate(tb.rows):
        cells = cells + [""] * (len(roles) - len(cells))
        vals, labels = {}, []
        for role, cell, hdr in zip(roles, cells, tb.headers):
            c = cell.strip()
            if role in ("label", "tier", "term"):
                if c and c not in ("—", "-", "N/A"):
                    labels.append(c)
            else:
                if role in ("div", "apy", "apr", "rate") and re.fullmatch(r"\d{1,2}(\.\d+)?", c):
                    c += "%"
                vals[role] = c
        # some tables put "5.34% APR" under a mislabeled "Annual Percentage Yield" header
        if "apy" in vals and "apr" in vals["apy"].lower() and "apr" not in vals:
            vals["apr"] = vals.pop("apy")
        for k in ("apr", "apy", "div", "rate"):
            if k in vals:
                vals[k] = re.sub(r"\s*\b(APR|APY)\b\s*$", "", vals[k]).strip()
        if not any("%" in vals.get(k, "") for k in ("div", "apy", "apr", "rate")):
            # informational row (e.g. Free Checking "N/A") – keep it only for deposit products
            if product not in DEPOSIT:
                continue
        label = ", ".join(labels)
        full = f"{tb.title} {label}".lower()
        row_business = business or "business" in label.lower()
        p, v = product, variant
        flags = set()
        if "jumbo" in full:
            flags.add("jumbo")
        if "roth" in label.lower():
            flags.add("roth")
        if "traditional" in label.lower():
            flags.add("traditional")
        if re.search(r"intro", label, re.I):
            flags.add("intro")
        if "rate relief" in label.lower():
            flags.add("relief")
        if product == "credit_card":
            name = f"{tb.title} {tb.headers[0]} {label}".lower()
            v = ("business " if row_business else "") + ("rewards" if "rewards" in name else "platinum")
        if product in ("certificate", "ira") and "special" in label.lower():
            v = "special"
        term = parse_term(label)
        amount = parse_amount_tier(label)
        years = parse_model_years(label) if product in ("auto", "atv") else None
        out.append(RateRow(product=p, variant=v, business=row_business, label=label, table=tb, idx=i,
                           term_months=term, amount=amount, years=years, flags=frozenset(flags), vals=vals))
    # mortgage amount tiers are cumulative caps ("$100,000 or less", "$200,000 or less" ...) -> exact bands
    if product == "mortgage":
        by_term: dict = {}
        for r in out:
            if r.amount:
                by_term.setdefault(r.term_months, []).append(r)
        for rs in by_term.values():
            caps = sorted({r.amount[1] for r in rs})
            for r in rs:
                pos = caps.index(r.amount[1])
                r.amount = (caps[pos - 1] if pos > 0 else 0.0, r.amount[1])
    # tier rank for model-year bands: newest band = 0
    bands = sorted({r.years for r in out if r.years}, key=lambda y: -y[1])
    for r in out:
        if r.years:
            r.tier_rank = bands.index(r.years)
    return out


# --------------------------------------------------------------------------- the rate book

def _eff_ord(d: Optional[str]) -> int:
    if not d:
        return 0
    try:
        y, m, dd = (int(x) for x in d.split("-"))
        return y * 372 + m * 31 + dd
    except Exception:
        return 0


def source_rank(tb: Table) -> tuple:
    """Lower = more authoritative copy of a rate table."""
    pg = tb.page
    # a page the latest crawl did not refresh is probably orphaned: it ranks behind refreshed pages
    not_refreshed = 1 if pg.stale_days > 20 else 0
    return (RATE_RANK.get(pg.kind, 5), not_refreshed, -_eff_ord(tb.eff_date), pg.stale_days, len(pg.path), pg.path)


class RateBook:
    """All rate rows of one snapshot, with authority-aware lookup."""

    def __init__(self, pages: list[PageDoc]):
        self.rows: list[RateRow] = []
        for pg in pages:
            for tb in pg.tables:
                self.rows.extend(rows_from_table(tb))
        self.by_product: dict = {}
        for r in self.rows:
            self.by_product.setdefault(r.product, []).append(r)
        # authoritative table per (product, variant, business)
        self._best_table: dict = {}
        for r in self.rows:
            k = (r.product, r.variant, r.business)
            cur = self._best_table.get(k)
            if cur is None or source_rank(r.table) < source_rank(cur):
                self._best_table[k] = r.table

    def products(self) -> set:
        return set(self.by_product)

    def authoritative(self, product: str, business: Optional[bool] = False) -> list[RateRow]:
        """Rows of the most trusted table for each variant of a product."""
        out = []
        for r in self.by_product.get(product, []):
            if business is not None and r.business != business:
                continue
            if self._best_table.get((r.product, r.variant, r.business)) is r.table:
                out.append(r)
        out.sort(key=lambda r: (r.table.order, r.idx))
        return out

    def copies(self, row: RateRow) -> list[RateRow]:
        """Every row on any page that states the same fact (same key)."""
        k = row.key
        return [r for r in self.by_product.get(row.product, []) if r.key == k]

    def agreeing_pages(self, rows: list[RateRow], limit: int = 4) -> list[RateRow]:
        """Other pages that show the same value for the same fact (good extra citations)."""
        seen, out = {r.page.url for r in rows}, []
        for row in rows[:6]:
            for c in self.copies(row):
                if c.page.url in seen or c.main_value() != row.main_value():
                    continue
                seen.add(c.page.url)
                out.append(c)
        out.sort(key=lambda r: source_rank(r.table))
        return out[:limit]


# --------------------------------------------------------------------------- formatting

def money_short(s: str) -> str:
    s = (s or "").strip()
    return re.sub(r"\.00\b", "", s)


def _has_pct(v) -> bool:
    return bool(v) and bool(re.search(r"\d\s*%", v)) and not re.fullmatch(r"0(?:\.0+)?\s*%", v.strip())


def describe_values(r: RateRow, want: str = "") -> str:
    """Value phrase for a row. `want` in {"apy", "apr", "div", ""}."""
    v = r.vals
    parts = []
    if r.product in DEPOSIT:
        div, apy = v.get("div", ""), v.get("apy", "")
        if "%" not in div and "%" not in apy:
            return "no dividend rate is published (N/A)"
        if want == "apy" and apy:
            parts.append(f"{apy} APY")
        elif want == "div" and div:
            parts.append(f"{div} dividend rate" + (f" ({apy} APY)" if apy else ""))
        else:
            if div and apy:
                parts.append(f"{div} dividend rate, {apy} APY")
            elif apy:
                parts.append(f"{apy} APY")
            elif div:
                parts.append(f"{div} dividend rate")
        if _has_pct(v.get("apy_promo")) and v.get("apy_promo") != apy:
            parts.append(f"with a promotional {v.get('div_promo', '')} dividend rate / {v.get('apy_promo', '')} APY "
                         f"during the introductory period")
    else:
        rate, apr = v.get("rate", ""), v.get("apr", "")
        apr_txt = apr if re.search(r"\bAPR\b", apr, re.I) else f"{apr} APR"     # a sentence-like cell says "APR" itself
        if rate and apr:
            parts.append(apr_txt if want == "apr" else f"{rate} rate, {apr_txt}")
        elif apr:
            parts.append(apr_txt)
        elif rate:
            parts.append(f"{rate} rate")
    return ", ".join(p for p in parts if p)


def describe_min(r: RateRow) -> str:
    m = r.vals.get("min_earn") or ""
    if m and re.search(r"\d", m) and r.product in ("certificate", "ira"):
        return f" (minimum {money_short(m)})"
    return ""
