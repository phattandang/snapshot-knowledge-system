"""Small fact stores that sit beside the rate book: organisation facts and a link index."""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from types import MappingProxyType
from typing import Optional
from urllib.parse import urlparse

from .pages import AUTHORITY, PageDoc
from .textutil import tokens

_ROUTING = re.compile(r"routing (?:number|#|no\.?)[^0-9\n]{0,40}(\d{9})\b", re.I)
_TOLLFREE = re.compile(r"\b(?:1[-. ])?\(?(800|833|844|855|866|877|888)\)?[-. ](\d{3})[-. ](\d{4})\b")
_BOILER = re.compile(
    r"membership has grown to (?P<mq>more than|nearly|over|almost)?\s*(?P<members>[\d,]+) with assets exceeding "
    r"\$(?P<assets>[\d.]+) (?P<unit>billion|million)\. It has (?P<eq>more than|nearly|over|almost)?\s*(?P<employees>[\d,]+) "
    r"employees and (?P<branches>\d+) branch office locations", re.I)


_FOUNDED = re.compile(r"Founded in (\d{4}) by [^,.;]{3,80}")
_MAIL_ADDR = re.compile(r"Address:\s*(P\.?O\.? Box \d+)\s*\n\s*([A-Z][A-Za-z .]+, [A-Z]{2} \d{5}(?:-\d{4})?)")


@dataclass
class OrgStat:
    members: str
    members_q: str
    assets: str
    employees: str
    employees_q: str
    branches: str
    page: PageDoc
    sentence: str


class OrgFacts:
    def __init__(self, pages: list[PageDoc]):
        # --- routing number: the value most pages agree on (weighted by page authority)
        votes: Counter = Counter()
        self.routing_pages: dict = defaultdict(list)
        phone_votes: Counter = Counter()
        self.phone_pages: dict = defaultdict(list)
        self.stats: list[OrgStat] = []
        self.founded: Optional[tuple] = None          # (year, sentence, page)
        self.mail_address: Optional[tuple] = None     # (address, page)
        self.contact_phone: Optional[tuple] = None    # (phone, page)
        for pg in pages:
            if pg.kind == "listing":
                continue
            text = pg.text
            for m in set(_ROUTING.findall(text)):
                votes[m] += AUTHORITY.get(pg.kind, 0.5)
                self.routing_pages[m].append(pg)
            if pg.kind in ("product", "rates", "promo", "legal"):
                for m in _TOLLFREE.finditer(text):
                    num = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
                    phone_votes[num] += 1
                    if pg not in self.phone_pages[num]:
                        self.phone_pages[num].append(pg)
            if pg.article_date:
                for p in pg.passages:
                    if not p.boiler:
                        continue
                    m = _BOILER.search(p.text)
                    if m:
                        self.stats.append(OrgStat(members=m.group("members"), members_q=(m.group("mq") or "").lower(),
                                                  assets=f"${m.group('assets')} {m.group('unit')}",
                                                  employees=m.group("employees"), employees_q=(m.group("eq") or "").lower(),
                                                  branches=m.group("branches"), page=pg, sentence=m.group(0)))
                        f = _FOUNDED.search(p.text)
                        if f and (self.founded is None or pg.article_date >= self.founded[2].article_date):
                            self.founded = (f.group(1), f.group(0).strip(), pg)
                        break
            if pg.path == "/contact":
                a = _MAIL_ADDR.search(text)
                if a:
                    self.mail_address = (f"{a.group(1).strip()}, {a.group(2).strip()}", pg)
                ph = re.search(r"Phone:\s*\(?(\d{3})\)?[-. ](\d{3})[-. ](\d{4})", text)
                if ph:
                    self.contact_phone = (f"{ph.group(1)}-{ph.group(2)}-{ph.group(3)}", pg)
        self.routing: Optional[str] = votes.most_common(1)[0][0] if votes else None
        self.routing_votes = votes
        self.phone: Optional[str] = (self.contact_phone[0] if self.contact_phone
                                     else (phone_votes.most_common(1)[0][0] if phone_votes else None))
        self.stats.sort(key=lambda s: (s.page.article_date, s.page.url))

    @property
    def latest_stat(self) -> Optional[OrgStat]:
        return self.stats[-1] if self.stats else None


# --------------------------------------------------------------------------- links

_TRACKING = re.compile(r"[?&](utm_[a-z]+|hsLang|hsCtaTracking|__hs\w+|_hs\w+|redirect)=[^&#]*", re.I)


def norm_href(href: str) -> str:
    h = href.strip().replace("\\#", "#").replace("\\", "")
    h = _TRACKING.sub("", h)
    h = re.sub(r"\?$", "", h)
    h = re.sub(r"\?#", "#", h)
    return h


def href_base(href: str) -> str:
    p = urlparse(href)
    host = p.netloc.lower()
    host = host[4:] if host.startswith("www.") else host
    return host + p.path.rstrip("/").lower()


class LinkIndex:
    """anchor text / context -> where the site itself links to."""

    def __init__(self, pages: list[PageDoc]):
        self.pages = pages
        self.known = {href_base(p.url) for p in pages}
        self.entries = []           # (anchor tokens, ctx tokens, href, page)
        for pg in pages:
            if pg.kind == "listing":
                continue
            for anchor, href, ctx in pg.links:
                if not href.startswith("http"):
                    continue
                h = norm_href(href)
                if re.search(r"\.(svg|png|jpe?g|webp|gif)(\?|$)", h):
                    continue
                self.entries.append((set(tokens(anchor)), set(tokens(ctx)), h, pg))

    def rate_anchor_urls(self) -> dict:
        """page base -> the '#rates' deep link the site uses for that page (if any)."""
        out: dict = {}
        cnt: Counter = Counter()
        for _, _, h, _ in self.entries:
            if "#rates" in h.lower():
                cnt[h] += 1
        for h, _ in cnt.most_common():
            out.setdefault(href_base(h), h)
        return out

    # what members call things vs. what the site's buttons say
    _SYN = MappingProxyType({"member": ("join",), "sign": ("join", "enroll"), "signup": ("join", "enroll"), "enroll": ("join",),
            "register": ("join", "enroll"), "locator": ("location", "locate", "find"), "become": ("join",),
            "location": ("locator", "branch"), "atm": ("location",), "apply": ("application",),
            "login": ("log", "shine"), "mortgage": ("home",), "cd": ("certificate",), "car": ("auto",)})

    def search(self, query_tokens: list[str], idf, k: int = 5) -> list[tuple[float, str, list]]:
        q = set(query_tokens)
        if not q:
            return []
        total = sum(idf(t) for t in q) or 1.0
        agg: dict = defaultdict(float)
        pages: dict = defaultdict(list)
        full: dict = defaultdict(Counter)
        for atoks, ctoks, href, pg in self.entries:
            slug = set(tokens(re.sub(r"[-_/.#?=&]", " ", re.sub(r"^https?://", "", href))))
            s = 0.0
            for t in q:
                w = idf(t)
                if t in atoks:
                    s += w
                elif any(x in atoks for x in self._SYN.get(t, ())):
                    s += 0.85 * w
                elif t in slug:
                    s += 0.6 * w
                elif any(x in slug for x in self._SYN.get(t, ())):
                    s += 0.5 * w
                elif t in ctoks:
                    s += 0.15 * w
            if s <= 0:
                continue
            s /= total
            if len(atoks) > 8:
                s *= 0.7
            base = href_base(href)
            host = base.split("/")[0]
            if not host.endswith("dupaco.com"):
                s *= 0.45
            elif host == "dupaco.com" and base not in self.known:
                s *= 0.5                                  # link to a page that is no longer on the site
            s *= 0.5 + 0.5 * AUTHORITY.get(pg.kind, 0.5)
            if pg.stale_days > 20:
                s *= 0.8
            prev = max((x for x, p in pages[base] if p is pg), default=0.0)
            if s > prev:                                  # count each linking page once per target
                agg[base] += s - prev
                pages[base] = [(x, p) for x, p in pages[base] if p is not pg] + [(s, pg)]
            full[base][href] += 1
        ranked = sorted(agg.items(), key=lambda kv: (-_combine(pages[kv[0]]), kv[0]))
        out = []
        for base, _ in ranked[:k]:
            best = max(x for x, _ in pages[base])
            href = sorted(full[base].items(), key=lambda kv: (-kv[1], len(kv[0]), kv[0]))[0][0]
            out.append((best, href, [p for _, p in sorted(pages[base], key=lambda t: -t[0])]))
        return out


def _combine(pages: list) -> float:
    best = max((x for x, _ in pages), default=0.0)
    return best * (1.0 + 0.15 * min(len(pages), 6))


# --------------------------------------------------------------------------- fee schedule

_FEE_VALUE = re.compile(r"\$\s?\d|\bfree\b|\bno charge\b|\d\s?%|price varies", re.I)
_FEE_LINE = re.compile(
    r"^(?P<label>[A-Za-z(][^$]{2,110}?)\s+"
    r"(?P<value>\$\d[\d,]*(?:\.\d\d)?\*?(?:\s*\*?\s*(?:each|per [a-z/ ]{3,40}?|for [a-z-]{3,20}))?(?:\s*\([^)]{0,90}\))?"
    r"|Free(?: for members[^.]{0,80})?|Price varies|\d+% of Amount|Available at no charge[^.]{0,40})\s*$")
_FEE_Q_WORDS = {"fee", "cost", "charge", "much", "price", "pay", "amount", "expensive", "rate", "service", "get",
                "need", "money"}


@dataclass
class FeeItem:
    label: str
    value: str
    section: str
    page: PageDoc
    toks: frozenset


def _fee_clean(s: str) -> str:
    s = s.replace("\\*", "*").replace("\\", "")
    s = re.sub(r"(?<![A-Za-z0-9])_|_(?![A-Za-z0-9])", "", s)          # _emphasis_
    s = s.replace("&amp;", "&").replace("&#45;", "-")
    return re.sub(r"\s+", " ", s).strip()


class FeeBook:
    """Rows of the published fee schedule(s): 'Domestic wire' -> '$25.00 each'."""

    def __init__(self, pages: list[PageDoc]):
        self.items: list[FeeItem] = []
        self.docs: list[PageDoc] = []
        for pg in pages:
            if not re.search(r"fee[-_ ]schedule", pg.path + " " + pg.title.lower()):
                continue
            self.docs.append(pg)
            section, seen = "", set()
            for tb in pg.tables:
                for cells in [tb.headers] + tb.rows:
                    cells = [c for c in cells if c and not re.fullmatch(r"Col\d+", c)]
                    if not cells:
                        continue
                    if len(cells) == 1:
                        if len(cells[0]) < 60:
                            section = cells[0]
                        continue
                    label, value = cells[0], cells[1]
                    if not _FEE_VALUE.search(value) or len(label) > 140:
                        continue
                    self._add(label, value, section, pg, seen)
            prev = ""
            for ln in (pg.raw or pg.text).split("\n"):
                ln = _fee_clean(ln)
                if not ln or ln.startswith("|") or ln.startswith("*"):
                    prev = ""
                    continue
                m = _FEE_LINE.match(ln)
                if m and not re.match(r"(?i)you will|for fees|if you|we will|please", m.group("label")):
                    label = m.group("label")
                    if label.startswith("(") and prev:
                        label = f"{prev} {label}"          # label wrapped onto two lines
                    self._add(label, m.group("value"), section, pg, seen)
                    prev = ""
                elif len(ln) < 60 and "$" not in ln and not ln.endswith("."):
                    if re.search(r"(?i)charges?$|services? (consumer|business)$|fees$|box$", ln):
                        section = ln
                        prev = ""
                    else:
                        prev = ln
                else:
                    prev = ""
        self.df: Counter = Counter()
        for it in self.items:
            self.df.update(it.toks)

    def _add(self, label: str, value: str, section: str, pg: PageDoc, seen: set) -> None:
        label = re.sub(r"\s+", " ", _fee_clean(label)).strip(" -:")
        value = re.sub(r"\s*\*\s*", " ", _fee_clean(value)).strip()          # "*" = "sales tax may apply" footnote
        value = re.sub(r"\s+", " ", value)
        key = re.sub(r"[^a-z0-9]", "", label.lower())
        if key in seen or not label:
            return
        seen.add(key)
        self.items.append(FeeItem(label=label, value=value, section=section, page=pg,
                                  toks=frozenset(tokens(label))))

    def idf(self, t: str) -> float:
        import math
        n = len(self.items) or 1
        return math.log(1.0 + (n - self.df.get(t, 0) + 0.5) / (self.df.get(t, 0) + 0.5))

    def lookup(self, query_tokens: list[str], synonyms: dict) -> list[tuple[float, FeeItem, set]]:
        q = [t for t in dict.fromkeys(query_tokens) if t not in _FEE_Q_WORDS]
        if not q or not self.items:
            return []
        # words that describe the kind of line rather than the thing ("wire transfer", "debit card")
        w = {t: (0.3 if t in ("transfer", "item", "account", "card", "check", "use", "usage", "make", "send") and len(q) > 1
                 else 1.0) * self.idf(t) for t in q}
        total = sum(w.values()) or 1.0
        out = []
        for it in self.items:
            sec = set(tokens(it.section))
            got, hit = 0.0, set()
            for t in q:
                if t in it.toks:
                    got += w[t]
                    hit.add(t)
                elif any(s in it.toks for s in synonyms.get(t, ())):
                    got += 0.8 * w[t]
                    hit.add(t)
                elif t in sec:
                    got += 0.4 * w[t]
            if hit:
                out.append((got / total, it, hit))
        out.sort(key=lambda x: (-x[0], x[1].label))
        return out
