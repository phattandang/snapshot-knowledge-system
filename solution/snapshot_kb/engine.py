"""The question-answering engine: one knowledge base per snapshot, a chain of handlers per question."""
from __future__ import annotations

import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Optional

from .branches import extract_branches
from .facts import FeeBook, LinkIndex, OrgFacts, href_base
from .pages import PageDoc, Passage, parse_page
from .rateqa import MIN_WORDS, answer_rate, parse_rate_query
from .rates import DEPOSIT, PRODUCT_NAMES, RateBook, digits_for_words
from .retrieval import Hit, PassageIndex, is_expired_offer, qtokens
from .textutil import (MONTHS, first_sentences, fix_unicode, month_end, pretty_date, split_sentences, tokens, uniq, words)

REFUSAL = ("I don't know. That isn't listed on Dupaco's website, so I can't confirm it. "
           "Please contact Dupaco directly for help.")

RATE_INTENT = re.compile(
    r"\b(rates?|aprs?|apys?|yields?)\b|\bpercent(?:age)?\b(?!\s+of\b)|%|\binterest\b(?! in\b)(?!ed\b)|\bdividends?\b|"
    r"how much (?:will|would|do|does|can) (?:i|my|it|we) (?:earn|make)", re.I)


@dataclass
class Draft:
    text: str
    sources: list = field(default_factory=list)      # (url, quote)
    confident: bool = True
    note: Optional[str] = None
    tag: str = ""                                    # which handler answered (debugging aid)
    snapshot_id: Optional[str] = None                # the snapshot the answer was read from


class SnapshotKB:
    def __init__(self, snapshot_id: str, taken_on: str, pages: list[PageDoc], carried: Optional[list] = None):
        self.id = snapshot_id
        self.date = taken_on
        self.pages = pages
        # Pages an earlier crawl had but this one does not. They are searched as a last resort (and the answer
        # says so), but never used for rates, links, branch data or contradictions: a page that vanished may
        # simply be out of date.
        self.carried = carried or []
        self.carried_ids = {id(p) for p in self.carried}
        self.by_base = {href_base(p.url): p for p in pages}
        self.book = RateBook(pages)
        self.index = PassageIndex(pages + self.carried, carried_ids=self.carried_ids)
        self.branches = extract_branches(pages)
        self.facts = OrgFacts(pages)
        self.links = LinkIndex(pages)
        self.fees = FeeBook(pages)
        if not self.fees.items and self.carried:
            self.fees = FeeBook(self.carried)
        # recurring articles ("... results", "... results-2", "... results-3"): editions of the same story
        self.series: dict = {}
        for p in pages:
            if p.kind in ("news", "blog", "resource") and p.article_date:
                self.series.setdefault(_series_key(p), []).append(p)
        for k in list(self.series):
            self.series[k].sort(key=lambda p: (p.article_date, p.url))
        self.glossary = _build_glossary(pages)

    def editions(self, page: PageDoc) -> list:
        return self.series.get(_series_key(page), [page]) if page.article_date else [page]


class Query:
    def __init__(self, text: str):
        self.raw = text or ""
        self.text = fix_unicode(self.raw).strip()
        self.low = self.text.lower()
        self.toks = qtokens(self.text)
        self.wordset = set(words(self.text))
        self.kb = None
        self.rate_fallback = None        # set when a rate question must be answered from page text


# =========================================================================== engine

class Engine:
    CACHE_SIZE = 4096

    def __init__(self):
        self.kbs: list[SnapshotKB] = []
        self._cache: OrderedDict = OrderedDict()
        # The scorer abandons an answer that times out and moves on, and the console serves several requests:
        # either way two threads can reach the engine at once, so the cache and ingest are guarded.
        self._lock = threading.RLock()
        self.skipped_pages = 0               # malformed pages left out at ingest (reported, never fatal)

    # ----------------------------------------------------------------- ingest
    _ENDED = re.compile(r"this offer has ended|this offer has expired|offer is no longer available", re.I)

    def ingest(self, snapshot) -> None:
        with self._lock:
            self._ingest(snapshot)

    def _ingest(self, snapshot) -> None:
        sid = str(getattr(snapshot, "snapshot_id", "") or "")
        taken_on = str(getattr(snapshot, "taken_on", "") or "")[:10]
        docs = []
        for p in list(getattr(snapshot, "pages", None) or []):
            try:
                url = getattr(p, "url", None)
                if not url or not isinstance(url, str):
                    continue
                md = getattr(p, "markdown", "") or ""
                docs.append(parse_page(url, str(getattr(p, "title", "") or ""), md if isinstance(md, str) else str(md),
                                       str(getattr(p, "fetched_at", "") or taken_on), sid, taken_on))
            except Exception:                  # one malformed page must not abort the whole snapshot
                self.skipped_pages += 1
                continue
        earlier = [k for k in self.kbs if k.date < taken_on and k.id != sid]
        # the newest earlier version of every page, current or itself carried
        prev: dict = {}
        for k in sorted(earlier, key=lambda k: k.date):
            for pg in k.carried + k.pages:
                prev[href_base(pg.url)] = pg
        self._mark_ended_offers(docs, earlier)
        here = {href_base(d.url) for d in docs}
        carried = [pg for base, pg in sorted(prev.items())
                   if base not in here and pg.kind not in ("listing", "promo") and not self._ENDED.search(pg.text[:400])]
        kb = SnapshotKB(sid, taken_on, docs, carried)
        self.kbs = [k for k in self.kbs if k.id != sid] + [kb]      # re-ingesting a snapshot replaces it
        self.kbs.sort(key=lambda k: k.date)
        self._cache.clear()

    def _mark_ended_offers(self, docs: list, earlier: list) -> None:
        """A promotion that ended: the URL now only says "this offer has ended". Remember what the page used to
        promote (from the newest earlier snapshot in which it was live) so a question about that promotion is
        answered with "it has ended" instead of with whatever stale copy still mentions it."""
        for d in docs:
            if not self._ENDED.search(d.text[:400]) or d.path.endswith("offer-expired"):
                continue
            base = href_base(d.url)
            live = None              # the newest earlier version in which the promotion was still live
            for k in sorted(earlier, key=lambda k: k.date, reverse=True):
                cand = next((pg for pg in k.pages + k.carried if href_base(pg.url) == base), None)
                if cand is not None and not self._ENDED.search(cand.text[:400]):
                    live = cand
                    break
            if live is None:
                continue
            what = live.h1 or live.title
            gist = " ".join(x for ps in live.passages[:6] for x in split_sentences(ps.text.replace("\n", " "))
                            if not re.search(r"\d|https?://", x))[:700]
            d.passages.insert(0, Passage(
                page=d, heading=d.title, order=-1,
                text=(f"Sorry ... this offer has ended. The promotion that used to be on this page "
                      f"(\"{what}\") is no longer available; the page was replaced by an "
                      f"\"offer has ended\" notice. What the promotion was about: {gist}")))

    # ----------------------------------------------------------------- snapshot selection
    @classmethod
    def _norm_date(cls, s: str) -> Optional[str]:
        """ISO date for the many ways a caller might write `as_of` (None if it cannot be read or is not a date)."""
        d = cls._parse_date(s)
        if d is None:
            return None
        try:
            import datetime
            datetime.date(int(d[:4]), int(d[5:7]), int(d[8:10]))
        except ValueError:
            return None
        return d

    @staticmethod
    def _parse_date(s: str) -> Optional[str]:
        s = s.strip()
        m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", s)
        if m:
            return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
        m = re.match(r"^(\d{4})-(\d{1,2})$", s)
        if m:
            return month_end(int(m.group(1)), int(m.group(2)))
        m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", s)
        if m:
            return f"{int(m.group(3)):04d}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
        m = re.match(r"^([A-Za-z]+)\.? (\d{1,2}),? (\d{4})$", s)
        if m and m.group(1).lower() in MONTHS:
            return f"{int(m.group(3)):04d}-{MONTHS[m.group(1).lower()]:02d}-{int(m.group(2)):02d}"
        m = re.match(r"^([A-Za-z]+)\.?,? (\d{4})$", s)
        if m and m.group(1).lower() in MONTHS:
            return month_end(int(m.group(2)), MONTHS[m.group(1).lower()])
        m = re.match(r"^(\d{4})$", s)
        if m:
            return f"{m.group(1)}-12-31"
        return None

    def kb_for(self, as_of: Optional[str]) -> Optional[SnapshotKB]:
        if not self.kbs:
            return None
        if not as_of:
            return self.kbs[-1]
        d = self._norm_date(str(as_of))
        if d is None:
            return self.kbs[-1]
        best = None
        for kb in self.kbs:
            if kb.date[:10] <= d:
                best = kb
        return best or self.kbs[0]

    _ASOF_Q = re.compile(r"\b(?:as of|back in|in|during|at the end of|end of|for|from)\s+(" +
                         "|".join(sorted(MONTHS, key=len, reverse=True)) + r")\.?,?\s+(?:of\s+)?(20\d{2})\b", re.I)
    _ASOF_ISO = re.compile(r"\bas of\s+(20\d{2})-(\d{2})-(\d{2})\b", re.I)

    def implied_as_of(self, question: str) -> Optional[str]:
        """'... as of May 2026' inside the question (when the caller passed no as_of)."""
        if not self.kbs:
            return None
        m = self._ASOF_ISO.search(question)
        d = None
        if m:
            d = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
        else:
            m = self._ASOF_Q.search(question)
            if m:
                d = month_end(int(m.group(2)), MONTHS[m.group(1).lower()])
        if not d:
            return None
        first, last = self.kbs[0].date[:10], self.kbs[-1].date[:10]
        if d < first[:8] + "01" or d >= last:
            return None
        if not re.search(r"\b(was|were|did|as of|back in|at the end of)\b", question, re.I):
            return None
        return d

    # ----------------------------------------------------------------- public
    def answer(self, question: str, as_of: Optional[str] = None) -> Draft:
        key = (question, None if as_of is None else str(as_of))
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]
            d = self._answer(question, as_of)
            self._cache[key] = d
            if len(self._cache) > self.CACHE_SIZE:
                self._cache.popitem(last=False)
            return d

    def _answer(self, question: str, as_of: Optional[str]) -> Draft:
        if not self.kbs:
            return Draft(REFUSAL, confident=False)
        q = Query(question)
        if not q.toks and not q.low.strip():
            return Draft(REFUSAL, confident=False)
        eff_as_of = as_of or self.implied_as_of(q.text)
        kb = self.kb_for(eff_as_of)
        q.kb = kb
        for handler in (self.h_routing, self.h_org_stats, self.h_contact, self.h_hours, self.h_branch_info, self.h_link,
                        self.h_fees,
                        self.h_rates, self.h_generic):
            d = handler(kb, q)
            if d is not None:
                d.tag = d.tag or handler.__name__
                d.snapshot_id = kb.id
                asked = self._norm_date(str(eff_as_of)) if eff_as_of else None
                if asked and asked < self.kbs[0].date:
                    early = (f"No snapshot is that old; answered from the earliest one ({self.kbs[0].date}), so this "
                             f"may not reflect the website on {asked}.")
                    d.note = f"{d.note} {early}" if d.note else early
                return d
        return Draft(REFUSAL, confident=False, snapshot_id=kb.id)

    # ----------------------------------------------------------------- handlers: routing number
    def h_routing(self, kb: SnapshotKB, q: Query) -> Optional[Draft]:
        if not re.search(r"\brouting\b|\baba\b", q.low):
            return None
        num = kb.facts.routing
        if not num:
            return Draft(REFUSAL, confident=False)
        pages = sorted(kb.facts.routing_pages[num], key=lambda p: (_cite_rank(p), p.url))
        srcs = [(p.url, f"routing number {num}") for p in pages[:6]]
        note = None
        others = [v for v in kb.facts.routing_votes if v != num]
        if others:
            note = f"Most pages state {num}; ignored outlier value(s) {', '.join(others)}."
        return Draft(f"Dupaco's routing number is {num}.", srcs, True, note)

    # ----------------------------------------------------------------- handlers: organisation statistics
    _STAT_FILLER = frozenset({"branch", "location", "office", "member", "employee", "staff", "number", "total", "work", "operate",
                    "serve", "count", "asset", "big", "large", "size", "people", "person", "owner", "currently",
                    "altogether", "overall", "employ", "physical", "full", "service", "exist", "run", "own", "worth",
                    "hold", "manage", "member-owner"})

    def h_org_stats(self, kb: SnapshotKB, q: Query) -> Optional[Draft]:
        low = q.low
        kind = None
        if re.search(r"how many (?:\w+ ){0,3}(?:branch|branches|locations|offices)\b|number of (?:\w+ ){0,2}(?:branch|branches|locations|offices)", low):
            kind = "branches"
        elif re.search(r"how many (?:\w+ ){0,2}(?:members|member-owners)\b|number of members|membership (?:size|count|total)", low):
            kind = "members"
        elif re.search(r"how many (?:\w+ ){0,2}(?:employees|staff|people work)\b|number of (?:employees|staff)", low):
            kind = "employees"
        elif re.search(r"\b(?:total )?assets?\b", low) and re.search(r"how (?:much|many|big|large)|what (?:is|are)|total", low):
            kind = "assets"
        if not kind:
            return None
        rest = [t for t in q.toks if t not in self._STAT_FILLER]
        if rest:
            return None                      # a narrower question ("... used Volunteer Time Off") -> retrieval
        st = kb.facts.latest_stat
        if not st:
            return None
        when = pretty_date(st.page.article_date)
        if kind == "branches":
            text = f"Dupaco has {st.branches} branch office locations."
        elif kind == "members":
            text = f"Dupaco's membership is {st.members_q + ' ' if st.members_q else ''}{st.members}."
        elif kind == "employees":
            text = f"Dupaco has {st.employees_q + ' ' if st.employees_q else ''}{st.employees} employees."
        else:
            text = f"Dupaco's assets exceed {st.assets}."
        text += f" (Per Dupaco's most recent press release, {when}.)"
        current = getattr(st, kind)
        others = [v for v in uniq(getattr(s, kind) for s in kb.facts.stats) if v != current]
        note = None
        if others:
            note = (f"Older press releases and blog posts give other figures ({', '.join(others[-6:])}); "
                    f"the newest dated release ({when}) is treated as current.")
        return Draft(text, [(st.page.url, st.sentence)], True, note)

    # ----------------------------------------------------------------- handlers: contact facts
    _PHONE_Q = re.compile(r"\b(?:phone|telephone|contact|toll[- ]free|customer service|member service|1-800|800) (?:number|line|#)|"
                          r"\bnumber (?:to|should i|do i|can i) call\b|\bwhat number\b|\bhow (?:do|can) i (?:call|phone|reach) (?:you|dupaco)\b",
                          re.I)
    _MAIL_Q = re.compile(r"\bmailing address\b|\bpostal address\b|\bp\.?o\.? box\b|\bwhere (?:do|can|should) i (?:mail|send)\b|"
                         r"\bmail (?:a|my|the) (?:check|payment|letter|form)\b|\baddress (?:to|for) (?:mail|send)", re.I)
    _FOUNDED_Q = re.compile(r"\b(?:founded|established|founding|founders?|how old is|origins?)\b|"
                            r"\bwhen (?:was|did) dupaco (?:start|begin|open|form|created|chartered)|\bhow long has dupaco\b", re.I)

    def h_contact(self, kb: SnapshotKB, q: Query) -> Optional[Draft]:
        low = q.low
        f = kb.facts
        if re.search(r"\bbranch\b|learning lab|\boffice\b", low):
            return None
        if self._MAIL_Q.search(low) and f.mail_address:
            addr, pg = f.mail_address
            return Draft(f"Dupaco's mailing address is {addr}.", [(pg.url, addr)], True)
        if self._PHONE_Q.search(low) and f.phone and not re.search(r"\b(lost|stolen|fraud|card|loan|mortgage|insurance|invest)", low):
            pg = f.contact_phone[1] if f.contact_phone else (f.phone_pages.get(f.phone) or [None])[0]
            srcs = [(pg.url, f"Phone: {f.phone}")] if pg is not None else []
            return Draft(f"You can reach Dupaco by phone at {f.phone}.", srcs, True)
        if self._FOUNDED_Q.search(low) and f.founded:
            year, sent, pg = f.founded
            return Draft(f"Dupaco was founded in {year}. ({sent}.)", [(pg.url, sent)], True)
        return None

    # ----------------------------------------------------------------- handlers: fee schedule
    _FEE_Q = re.compile(r"\b(fees?|charges?|cost|costs|price|how much (?:is|are|does|do|would|will|for))\b", re.I)

    def h_fees(self, kb: SnapshotKB, q: Query) -> Optional[Draft]:
        low = q.low
        if not self._FEE_Q.search(low) or not kb.fees.items:
            return None
        if re.search(r"\b(apr|apy|interest|dividend|rate|rates|borrow|afford|monthly payment|down payment|assistance|grant|"
                     r"scholarship|save|earn|worth|closing costs?|insurance|loan|mortgage|house|home|car|college)\b", low):
            return None
        from .retrieval import SYN
        syn = dict(SYN)
        syn.update({"cashier": ["official"], "cashiers": ["official"], "nsf": ["overdraft"], "notarize": ["notary"],
                    "international": ["foreign"], "copy": ["document"], "copies": ["document"],
                    "expedite": ["rush"], "expedited": ["rush"], "garnish": ["garnishment"]})
        res = kb.fees.lookup(q.toks, syn)
        if not res or res[0][0] < 0.75:
            return None
        best = res[0][0]
        # every schedule line about the same thing ("wire" -> incoming, domestic, international)
        picks = [it for s, it, hit in res if s >= max(0.6, best - 0.3)][:7]
        # the same item can appear in two copies of the schedule: keep one line per label, note disagreements
        by_label: dict = {}
        for it in picks:
            by_label.setdefault(re.sub(r"[^a-z0-9]", "", it.label.lower()), []).append(it)
        parts, srcs, notes = [], [], []
        for its in by_label.values():
            its.sort(key=lambda it: (it.page.stale_days, it.page.url))
            it = its[0]
            parts.append(f"{it.label}: {it.value}")
            srcs.append((it.page.url, f"{it.label} {it.value}"))
            vals = {x.value for x in its}
            if len(vals) > 1:
                notes.append(f"Fee schedule copies disagree on '{it.label}' ({', '.join(sorted(vals))}); using the most "
                             f"recently crawled copy.")
        text = "According to Dupaco's fee schedule: " + "; ".join(parts) + "."
        return Draft(text, uniq(srcs)[:4], True, " ".join(notes) or None)

    # ----------------------------------------------------------------- handlers: hours
    # "hours", "what time ...", or the lobby / drive-up opening or closing. A *branch* closing is not an hours
    # question ("When does the Hy-Vee branch close?" is about a permanent closure) and goes to retrieval.
    _HOURS_Q = re.compile(r"\bhours?\b|what time (?:do|does|is|are)|when (?:do|does|is|are) you\b.*\b(?:open|close)\b"
                          r"|\b(?:lobby|lobbies|drive[- ]?(?:up|thru|through))\b.*\b(?:open|opens|close|closes|closed)\b"
                          r"|\bwhen (?:is|are) (?:the |your |dupaco's )?(?:lobby|lobbies|drive[- ]?(?:up|thru|through))"
                          r"|\bopen (?:on )?(?:saturdays?|sundays?|weekends?)|open late", re.I)
    _HOURS_OTHER = re.compile(r"\b(?:call center|contact center|phone|support|customer service|video teller|chat|reply|respond|"
                              r"volunteer|credit hours|after[- ]hours|24[- ]hour|business days?)\b", re.I)

    def h_hours(self, kb: SnapshotKB, q: Query) -> Optional[Draft]:
        low = q.low
        if not self._HOURS_Q.search(low) or self._HOURS_OTHER.search(low):
            return None
        if re.search(r"\b(?:volunteer|work|worked|study)\w*\b", low) and "branch" not in low and "lobby" not in low:
            return None
        recs = [b for b in kb.branches if b.lobby or b.drive]
        if not recs:
            return None
        want_drive = bool(re.search(r"drive[- ]?(?:up|thru|through|in)", low))
        want_lobby = "lobby" in low or not want_drive
        named, candidate = self._named_branches(q, recs)
        if candidate and not named:
            # a specific branch was asked for and we hold no hours for it -> do not invent any
            return Draft("I don't know the hours for that branch: they aren't listed on Dupaco's website, and I don't "
                         "want to guess. Please contact Dupaco or check the branch locator.", [], False)
        if named:
            parts, srcs = [], []
            for b in named[:3]:
                seg = []
                if want_lobby and b.lobby:
                    seg.append("Lobby: " + b.lobby_text())
                if (want_drive or not want_lobby or "hours" in low and "lobby" not in low) and b.drive:
                    seg.append("Drive-up: " + b.drive_text())
                if not seg:
                    seg.append("Lobby: " + b.lobby_text() if b.lobby else "Drive-up: " + b.drive_text())
                parts.append(f"{b.name} branch hours. " + ". ".join(seg) + ".")
                srcs.append((b.page.url, (b.lobby_text() or b.drive_text())[:200]))
            return Draft(" ".join(parts), srcs, True)
        # general question: summarise every distinct schedule on file
        which = "drive" if want_drive and "lobby" not in low else "lobby"
        groups: dict = {}
        for b in recs:
            sched = b.drive_text() if which == "drive" else b.lobby_text()
            if sched:
                groups.setdefault(sched, []).append(b)
        if not groups:
            return None
        ordered = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        label = "Drive-up" if which == "drive" else "Lobby"
        lines = []
        for i, (sched, bs) in enumerate(ordered):
            names = ", ".join(uniq(b.city or b.label for b in bs if (b.city or b.label)))
            lead = "Most common schedule" if i == 0 and len(ordered) > 1 else ("Schedule" if i == 0 else "Other branches")
            lines.append(f"{lead} ({names}): {sched}." if names else f"{lead}: {sched}.")
        if len(ordered) > 1:
            head = f"{label} hours vary by branch, so not every Dupaco branch keeps the same hours. "
        else:
            head = f"{label} hours: "
        text = head + " ".join(lines) + " Which branch would you like hours for?"
        srcs = [(b.page.url, (b.drive_text() if which == "drive" else b.lobby_text())[:200])
                for b in sorted(recs, key=lambda b: (b.page.article_date or "", b.page.url))]
        contact = kb.by_base.get("dupaco.com/contact")
        if contact:
            srcs.append((contact.url, "Find a Location Near You"))
        home = kb.by_base.get("dupaco.com")
        if home:
            srcs.append((home.url, "Find a location"))
        return Draft(text, srcs, True)

    _BRANCH_NAME = re.compile(r"\b(?:the|at|for|in|of|near|your|dupaco's|dupaco)\s+((?:[A-Z0-9][\w'.&-]*\s+){1,4})(?:[Bb]ranch|[Ll]ocation|[Oo]ffice|[Ll]earning [Ll]ab)\b")
    _BRANCH_IN = re.compile(r"\b(?:branch|location|office|learning lab|lobby|hours)\s+(?:in|at|on|for|near)\s+(?:the\s+)?((?:[A-Z][\w'.&-]*\s*){1,3})")
    _GENERIC_NAMES = frozenset({"dupaco", "your", "the", "a", "any", "each", "every", "all", "nearest", "closest", "local", "main",
                      "which", "what", "lobby", "drive", "branch", "credit", "union", "community", "new", "newest", "my"})

    def _named_branches(self, q: Query, recs: list) -> tuple[list, Optional[str]]:
        """(matching branch records, the specific branch name the question used or None)."""
        cand = None
        for rx in (self._BRANCH_NAME, self._BRANCH_IN):
            m = rx.search(q.text)
            if m:
                name = m.group(1).strip()
                ws = [w for w in re.findall(r"[A-Za-z][\w'-]*", name) if w.lower() not in self._GENERIC_NAMES]
                if ws:
                    cand = " ".join(ws)
                    break
        qwords = {w for w in re.findall(r"[a-z]+", q.low)}
        scored = []
        for b in recs:
            nt = b.name_tokens()
            city = {w for w in re.findall(r"[a-z]+", b.city.lower())}
            hit = nt & qwords
            if not hit:
                continue
            if city and city <= qwords:
                s = 2 + len(hit)
            elif hit - city:
                s = 1 + len(hit - city)
            else:
                continue                           # partial city match only ("cedar" for Cedar Falls / Rapids)
            scored.append((s, b))
        if not scored:
            return [], cand
        top = max(s for s, _ in scored)
        return [b for s, b in scored if s == top], cand

    # ----------------------------------------------------------------- handlers: branch address / phone
    def h_branch_info(self, kb: SnapshotKB, q: Query) -> Optional[Draft]:
        low = q.low
        want_addr = bool(re.search(r"\baddress\b|\bwhere(?:'s| is| are)\b.*\b(?:branch|location|office|learning lab)\b|"
                                   r"\blocated\b.*\b(?:branch|office|learning lab)|\b(?:branch|office|learning lab)\b.*\blocated\b|"
                                   r"\bdirections\b", low))
        want_phone = bool(re.search(r"phone|telephone|\bcall\b", low)) and bool(re.search(r"branch|learning lab|office", low))
        if not (want_addr or want_phone):
            return None
        named, cand = self._named_branches(q, kb.branches)
        if not named:
            if not cand:
                return None                           # not about one specific branch -> retrieval
            # a specific branch we hold no record for: only answer if some page states it outright
            pat = (r"\(?\d{3}\)?[-. ]\d{3}[-. ]\d{4}" if want_phone and not want_addr else
                   r"\b\d{2,5} [A-Z0-9][\w.']*(?: [A-Z][\w.']*){0,3} (?:St|Street|Ave|Avenue|Rd|Road|Blvd|Dr|Drive|Ln|Lane|Way|Highway|Hwy|Ct|Pkwy)\b")
            cl = cand.lower()
            for h in kb.index.search(q.text, k=8):
                t = h.passage.text
                if cl in t.lower() and re.search(pat, t) and h.passage.page.kind != "listing":
                    return Draft(kb.index.focus(t, q.text, 500), [(h.passage.page.url, t[:200])], True)
            return Draft("I don't know that branch's details: they aren't listed on Dupaco's website, and I don't want "
                         "to guess. Please contact Dupaco or check the branch locator.", [], False)
        parts, srcs = [], []
        for b in named[:4]:
            bits = []
            if want_addr or not want_phone:
                if b.address:
                    bits.append(f"is located at {b.address}")
            if want_phone and b.phone:
                bits.append(f"phone number is {b.phone}")
            if not bits:
                continue
            title = f"The {b.city or b.label} branch" if (b.city or b.label) else "The branch"
            parts.append(f"{title} " + " and its ".join(bits) + ".")
            srcs.append((b.page.url, b.address or b.phone))
        if not parts:
            return None
        return Draft(" ".join(uniq(parts)), uniq(srcs), True)

    # ----------------------------------------------------------------- handlers: links
    _LINK_Q = re.compile(r"\b(link|links|url|urls|website|web ?site|web ?page|web address|webpage|site address)\b", re.I)
    # softer signals: "where can I find the branch locator?", "where do I apply online?"
    _LINK_SOFT = re.compile(r"\bwhere (?:can|do|could|would|should) (?:i|we|you|a member) (?:find|go|apply|sign up|enroll|"
                            r"register|log ?in|access|download|see|view|get)\b|\b(?:apply|sign up|enroll|register) online\b|"
                            r"\blocator\b", re.I)
    _LINK_WORDS = frozenset({"link", "url", "website", "web", "site", "page", "webpage", "address", "use", "see", "find", "go",
                   "visit", "online", "send", "share", "provide", "direct", "point", "click", "access", "view", "check"})

    def h_link(self, kb: SnapshotKB, q: Query) -> Optional[Draft]:
        hard = bool(self._LINK_Q.search(q.low))
        if not hard and not self._LINK_SOFT.search(q.low):
            return None
        rate_urls = kb.links.rate_anchor_urls()
        # 1) "link to the X rates" -> the page that publishes that rate table
        if RATE_INTENT.search(q.low):
            rq = parse_rate_query(q.text)
            for prod in rq.products:
                lookup = ["free_checking", "first_rate_checking"] if prod == "checking" else [prod]
                rows = []
                for lp in lookup:
                    rows += kb.book.authoritative(lp, None if prod == "credit_card" else rq.business)
                if not rows:
                    continue
                pages = [rows[0].page] + [c.page for c in kb.book.agreeing_pages(rows[:3], limit=8)]
                pages = [p for p in pages if p.kind == "product"] or pages
                pages.sort(key=lambda p: (0 if href_base(p.url) in rate_urls else 1, len(p.path), p.path))
                best = pages[0]
                url = rate_urls.get(href_base(best.url), best.url)
                name = PRODUCT_NAMES.get(prod, prod) if prod != "checking" else "checking account"
                all_rates = kb.by_base.get("dupaco.com/rates")
                text = f"You can see Dupaco's current {name} rates here: {url}"
                srcs = [(best.url, f"{name} rates")]
                if all_rates is not None and all_rates is not best:
                    text += f" (all deposit and loan rates are also listed at {all_rates.url})."
                    srcs.append((all_rates.url, "Rates"))
                else:
                    text += "."
                return Draft(text, srcs, True)
        # 2) anything else -> what the site itself links to with matching anchor text
        qt = [t for t in q.toks if t not in self._LINK_WORDS]
        res = kb.links.search(qt, kb.index.idf_of)
        if res and res[0][0] >= (0.62 if hard else 0.75):
            score, href, pages = res[0]
            srcs = [(p.url, href) for p in pages[:4]]
            target = kb.by_base.get(href_base(href))
            text = f"Here is the link on Dupaco's website: {href}"
            if target is not None:
                srcs.insert(0, (target.url, target.title))
                # that page's own call-to-action for the same thing (e.g. the online application it links to)
                best_cta, best_s = None, 0.0
                syn = kb.links._SYN
                qs = set(qt)
                for anchor, h2, _ in target.links:
                    if not h2.startswith("http") or href_base(h2) == href_base(href):
                        continue
                    host = href_base(h2).split("/")[0]
                    if not host.endswith("dupaco.com") or host == "dupaco.com":
                        continue
                    at = set(tokens(anchor))
                    s = sum(1.0 for t in qs if t in at or any(x in at for x in syn.get(t, ())))
                    if s > best_s:
                        best_cta, best_s = h2, s
                if best_cta:
                    text += f" (you can start directly at {best_cta})"
            return Draft(text + ".", uniq(srcs), True)
        return None

    # ----------------------------------------------------------------- handlers: rates
    _PAY_WORDS = re.compile(r"\b(pays?|paying|paid|earn\w*|yield\w*|return)\b", re.I)
    _PAYMENT_Q = re.compile(r"\bhow (?:do|can|could|should) (?:i|we) (?:pay|make)\b|\bpay (?:my|off|down|a bill|bills)\b|"
                            r"\bmake a payment\b|\bpayment (?:due|options?|methods?)\b", re.I)

    def h_rates(self, kb: SnapshotKB, q: Query) -> Optional[Draft]:
        rq = parse_rate_query(q.text)
        intent = bool(RATE_INTENT.search(q.low) or MIN_WORDS.search(q.low))
        if not intent and rq.products and all(p in DEPOSIT or p == "checking" for p in rq.products):
            # "what does the 17-month jumbo certificate pay?" asks for a rate without saying "rate"
            intent = bool(self._PAY_WORDS.search(q.low)) and not self._PAYMENT_Q.search(q.low)
        if (not intent and rq.products and self._STILL_Q.search(q.low) and not rq.unlisted
                and (rq.term or rq.flags & {"special", "jumbo"}) and not rq.amounts
                and not re.search(r"\b(?:promotion|offer|bonus|cash|reward|giveaway)s?\b", q.low)):
            # "is the 25-month special still offered?" -> the current rate tables answer it (or it is gone)
            intent = True
        if not intent:
            return None
        if not rq.products:
            if rq.unlisted and re.search(r"\b(rates?|aprs?|apys?|interest)\b|%", q.low):
                return Draft("I don't know the rate for that product: Dupaco's website doesn't publish one, and I don't want "
                             "to guess. Please contact Dupaco or speak with a lender for a current quote.", [], False)
            if RATE_INTENT.search(q.low):
                q.rate_fallback = rq         # a rate for something no rate table names: only a stated % will do
            return None
        res = answer_rate(kb.book, rq, q.text)
        if res is None:
            return None
        if res.refused:
            if res.reason == "no_rows":
                # no rate table on this site covers the product: look for a rate stated in the page text,
                # but only accept an answer that actually contains one (see _rate_from_text)
                q.rate_fallback = rq
                return None
            gone = self._listed_before(kb, rq, q)
            if gone is not None:
                return gone
            return Draft(res.text, [], False)
        srcs = []
        seen = set()
        for r in res.rows:
            if r.page.url not in seen:
                seen.add(r.page.url)
                srcs.append((r.page.url, f"{r.label}: {r.main_value()}"))
        for c in kb.book.agreeing_pages(res.rows, limit=4):
            if c.page.url not in seen:
                seen.add(c.page.url)
                srcs.append((c.page.url, f"{c.label}: {c.main_value()}"))
        note = self._rate_conflict_note(kb, res.rows)
        text = res.text
        if self._CHANGE_Q.search(q.low) and len(res.rows) <= 4:
            hist = self._rate_history(kb, res.rows)
            if hist:
                text = hist
        return Draft(text, srcs[:7], True, note)

    def _listed_before(self, kb: SnapshotKB, rq, q: Query) -> Optional[Draft]:
        """A rate the current tables no longer have, but an earlier snapshot did (an ended special, a dropped
        term): say it is no longer listed. No digits in the text, so it still reads as a clean refusal and never
        repeats the old value."""
        for k in sorted((k for k in self.kbs if k.date < kb.date), key=lambda k: k.date, reverse=True):
            try:
                old = answer_rate(k.book, rq, q.text)
            except Exception:  # noqa: S112 - an older snapshot that cannot answer is simply not evidence
                continue
            if old is not None and not old.refused and old.rows:
                page = old.rows[0].page
                text = ("That rate is no longer listed. It appeared in Dupaco's published rates in earlier versions of "
                        "the website, but the current rate tables no longer include it, so the offer has most likely "
                        "ended. Please contact Dupaco for the rates available today.")
                note = (f"Last seen in the {pretty_date(k.date)} snapshot on {page.path}; absent from the rate tables "
                        f"of the {pretty_date(kb.date)} snapshot.")
                return Draft(text, [(page.url, "no longer listed in current rates")], False, note,
                             tag="h_rates no longer listed")
        return None

    # Only an explicit question about change gets history; "what is the rate?" never repeats old values.
    _CHANGE_Q = re.compile(
        r"\b(?:has|have|had|did)\b[^?]*\b(?:chang|increas|decreas|gone up|gone down|go up|go down|ris|rose|drop|fall|fell|mov)\w*|"
        r"\bhow (?:much )?(?:has|have|did)\b[^?]*\b(?:chang|increas|decreas|mov|gone|go|ris|rose|drop)\w*|"
        r"\b(?:history|over time|trend(?:ed|ing)?)\b|\bused to be\b|"
        r"\bwhat (?:was|were)\b[^?]*\b(?:before|previous(?:ly)?|prior|originally|earlier)\b|"
        r"\bwhen did\b[^?]*\b(?:chang|increas|decreas|go up|go down|ris|drop)\w*|"
        r"\bcompared? (?:to|with)\b[^?]*\b(?:may|june|july|august|september|last|earlier|previous|before)\b", re.I)

    def _rate_history(self, kb: SnapshotKB, rows: list) -> Optional[str]:
        """'<fact>: A as of d1; B as of d2; now C' across the snapshots up to `kb`."""
        from .rates import describe_min, describe_values
        kbs = [k for k in self.kbs if k.date <= kb.date]
        if len(kbs) < 2:
            return None
        lines = []
        for r in rows:
            steps = []
            for k in kbs:
                old = next((o for o in k.book.authoritative(r.product, r.business) if o.key == r.key), None)
                if old is None:
                    continue
                val = describe_values(old, "") + describe_min(old)
                if not steps or steps[-1][1] != val:
                    steps.append((k.date, val))
            if not steps:
                continue
            label = r.label or PRODUCT_NAMES.get(r.product, r.product)
            if len(steps) == 1:
                lines.append(f"{label}: unchanged across the snapshots on file ({pretty_date(kbs[0].date)} to "
                             f"{pretty_date(kb.date)}) at {steps[0][1]}.")
            else:
                past = "; ".join(f"{v} as of {pretty_date(d)}" for d, v in steps[:-1])
                lines.append(f"{label}: yes, it changed. Earlier snapshots: {past}. It is now {steps[-1][1]} "
                             f"(since the {pretty_date(steps[-1][0])} snapshot).")
        return " ".join(lines) or None

    def _rate_conflict_note(self, kb: SnapshotKB, rows: list) -> Optional[str]:
        notes = []
        for r in rows[:8]:
            mine = r.main_value()
            others = {}
            for c in kb.book.copies(r):
                v = c.main_value()
                if v and mine and _pct(v) != _pct(mine):
                    others.setdefault(v, c)
            for v, c in others.items():
                eff = f", effective {c.table.eff_date}" if c.table.eff_date else ""
                notes.append(f"{c.page.path} still shows {v} for {r.label}{eff}; using {mine} from {r.page.path}"
                             f"{' (effective ' + r.table.eff_date + ')' if r.table.eff_date else ''}, the authoritative, "
                             f"most recently updated rate table.")
        return " ".join(uniq(notes)[:4]) or None

    # ----------------------------------------------------------------- handlers: generic retrieval
    _HOWTO = re.compile(r"^\s*(?:how (?:do|can|could|would|should) (?:i|we|you|a member|someone|my)|what(?:'s| is) the (?:best )?way to|"
                        r"can i|where (?:do|can) i|who (?:do|can|should) i|i (?:need|want|would like|'d like) to)\b|"
                        r"\bhow\s*\??\s*$|\bhow (?:do|can) i\b", re.I)

    _RELATIVE_TIME = re.compile(r"\b(last|this|past|previous|prior) (year|quarter)\b|\bannual(?:ly)?\b|\beach year\b|\bper year\b|"
                                r"\byear[- ]to[- ]date\b|\bso far\b", re.I)

    _STILL_Q = re.compile(r"\b(?:still|anymore|any longer|any more)\b|\b(?:ended|expired|discontinued|over yet)\b|"
                          r"\b(?:is|are) (?:the|your|that|this) .{0,60}\b(?:available|running|valid|going on|active|open)\b", re.I)

    # what kind of thing the answer must contain
    _TYPE_AMOUNT =re.compile(r"\bhow much\b|\b(?:fee|fees|cost|costs|price|charge|charges)\b", re.I)
    _TYPE_COUNT = re.compile(r"\bhow many\b|\bnumber of\b", re.I)
    _TYPE_WHEN = re.compile(r"^\s*when\b|\bwhat (?:date|year|day)\b|\bdeadline\b|\bhow long\b", re.I)
    _HAS_AMOUNT = re.compile(r"\$\s?\d|\d\s?%|\d (?:percent|dollars?|cents?)\b|\bfree\b|\bno (?:fee|charge|cost)s?\b|\bat no charge\b", re.I)
    _HAS_COUNT = re.compile(r"\d|\b(?:one|two|three|four|five|six|seven|eight|nine|ten|dozen|hundreds?|thousands?|millions?)\b", re.I)
    _HAS_TIME = re.compile(r"\b(?:19|20)\d{2}\b|\b(?:january|february|march|april|may|june|july|august|september|october|"
                           r"november|december|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b|"
                           r"\b\d{1,2}(?::\d\d)?\s?(?:a\.?m|p\.?m)\b|\b\d+\s?(?:business )?(?:days?|weeks?|months?|years?|hours?|minutes?)\b|"
                           r"\b(?:daily|weekly|monthly|quarterly|annually|immediately|instantly)\b", re.I)

    def _type_ok(self, q: Query, text: str) -> bool:
        if self._TYPE_AMOUNT.search(q.low):
            return bool(self._HAS_AMOUNT.search(text))
        if self._TYPE_COUNT.search(q.low):
            return bool(self._HAS_COUNT.search(text))
        if self._TYPE_WHEN.search(q.low):
            return bool(self._HAS_TIME.search(text))
        return True

    def h_generic(self, kb: SnapshotKB, q: Query) -> Optional[Draft]:
        prior = None
        if self._HOWTO.search(q.text):
            # "how do I ..." is answered by the site's own product / service pages before news coverage
            def prior(p):
                return 1.12 if p.kind in ("product", "promo") else (0.9 if p.kind == "news" else 1.0)
        elif self._STILL_Q.search(q.low):
            # "is the X offer still available?" -> a page that now says "this offer has ended" is the answer
            def prior(p):
                return 1.8 if self._ENDED.search(p.passages[0].text[:200] if p.passages else "") else 1.0
        expired_factor = 1.0 if self._STILL_Q.search(q.low) else None
        hits = kb.index.search(q.text, k=10, prior=prior, expired_factor=expired_factor)
        if not hits:
            return Draft(REFUSAL, confident=False)
        if q.rate_fallback is not None:
            return self._rate_from_text(kb, q, hits)
        # the answer has to be of the right kind (an amount for "how much", a date for "when" ...)
        typed = [h for h in hits[:6] if h.score >= 0.5 * hits[0].score and self._type_ok(q, h.passage.text)]
        if not typed:
            lead_ok = self._type_ok(q, self._compose(kb, q, hits[0], hits))
            if not lead_ok:
                return Draft(REFUSAL, confident=False, tag="h_generic no answer of the asked type")
        elif typed[0] is not hits[0]:
            hits = [typed[0]] + [h for h in hits if h is not typed[0]]
        top = hits[0]
        note = None
        # A recurring article (yearly results, repeat awards ...) -> the newest edition is the current one.
        eds = kb.editions(top.passage.page)
        older_hit = None
        if len(eds) > 1:
            newest = eds[-1]
            if top.passage.page is not newest:
                alt = kb.index.search(q.text, k=1, page_filter=lambda p: p is newest)
                if alt and alt[0].coverage >= top.coverage - 0.12:
                    note = (f"Several editions of this article exist; using the newest one ({pretty_date(newest.article_date)}) "
                            f"rather than {top.passage.page.path} ({pretty_date(top.passage.page.article_date)}).")
                    top = alt[0]
            cur = top.passage.page
            if self._RELATIVE_TIME.search(q.low):
                prev = [p for p in eds if p.article_date < cur.article_date]
                if prev:
                    alt = kb.index.search(q.text, k=1, page_filter=lambda p: p is prev[-1])
                    if alt and alt[0].coverage >= top.coverage - 0.4:
                        older_hit = alt[0]
        if not self._confident(kb, q, top):
            return Draft(REFUSAL, confident=False, tag=f"h_generic cov={top.coverage:.2f} low")
        text = self._compose(kb, q, top, hits)
        srcs = [(top.passage.page.url, top.passage.text[:200])]
        if older_hit is not None:
            # "last year" is relative to when each report was written: give the two most recent reports, labelled
            text = (f"Most recent report ({pretty_date(top.passage.page.article_date)}): {text}\n"
                    f"Previous report ({pretty_date(older_hit.passage.page.article_date)}): "
                    f"{kb.index.focus(older_hit.passage.text, q.text, 520)}")
            srcs.append((older_hit.passage.page.url, older_hit.passage.text[:200]))
        for h in hits[:6]:
            if h.score >= 0.55 * top.score and h.passage.page.url not in {u for u, _ in srcs}:
                srcs.append((h.passage.page.url, h.passage.text[:200]))
            if len(srcs) >= 4:
                break
        # terms the site defines elsewhere (e.g. "charter area")
        low_text = text.lower()
        for key, (defn, urls) in kb.glossary.items():
            if key in low_text and defn[:25].lower() not in low_text and len(text) + len(defn) < 1300:
                text += f"\n({key.capitalize()}: {defn}.)"
                srcs.append((urls[0], defn[:200]))
        if self._HOWTO.search(q.text) and kb.facts.phone and kb.facts.phone not in text:
            text += f"\nFor help, you can also call Dupaco at {kb.facts.phone}."
        if id(top.passage.page) in kb.carried_ids:
            seen = pretty_date(top.passage.page.snapshot_date)
            text += (f"\n(Note: this comes from a page that was on the website in the {seen} crawl but is missing from "
                     f"the latest one, so it may be out of date.)")
            note = ((note + " ") if note else "") + f"Source page last seen in the {seen} snapshot."
        return Draft(text, srcs, True, note, tag=f"h_generic cov={top.coverage:.2f}")

    def _rate_from_text(self, kb: SnapshotKB, q: Query, hits: list) -> Draft:
        """A rate question no rate table answers: quote the line of a current page that states it, if any."""
        rq = q.rate_fallback
        term_rx = None
        if rq.term:
            n = rq.term
            alts = [rf"{n}\s*-?\s*(?:months?|mo\b)"]
            if n % 12 == 0:
                alts.append(rf"{n // 12}\s*-?\s*(?:years?|yr\b)")
            term_rx = re.compile(r"(?<![\d.])(?:" + "|".join(alts) + ")", re.I)
        pct = re.compile(r"\d\s*%")
        core = set(q.toks)
        for h in hits[:6]:
            p = h.passage
            if id(p.page) in kb.carried_ids or h.score < 0.4 * hits[0].score or h.coverage < 0.45:
                continue
            units = [u for u in kb.index.units(p.text) if pct.search(u)]
            if term_rx is not None:
                units = [u for u in units if term_rx.search(digits_for_words(u))]
            units = [u for u in units if not is_expired_offer(u, kb.date)]
            # the line itself must be about the question, not merely sit on a page that is
            head = set(qtokens(p.heading)) if p.heading not in (p.page.title, p.page.h1) else set()
            units = [u for u in units if len(core & (set(qtokens(u)) | head)) >= min(2, len(core))]
            if not units:
                continue
            units.sort(key=lambda u: -sum(kb.index.idf_of(t) for t in core if t in set(qtokens(u))))
            best = re.sub(r"^\d\s+(?=[A-Z])", "", units[0])          # leading footnote marker ("1 For a ...")
            best = best if len(best) <= 400 else first_sentences(best, 400)
            return Draft(best, [(p.page.url, best[:200])], True,
                         "No rate table on the site covers this product; quoted from the page text.",
                         tag="h_generic rate from text")
        return Draft("I don't know the rate for that: it isn't listed in Dupaco's published rates, and I don't want to "
                     "guess. Please contact Dupaco for a current quote.", [], False, tag="h_generic rate not found")

    def _confident(self, kb: SnapshotKB, q: Query, top: Hit) -> bool:
        if top.coverage < 0.55:
            return False
        # every rare, specific term of the question (a name, a product) should be supported by the passage
        idx = kb.index
        missing = [t for t in set(q.toks) if t not in top.matched]
        rare_missing = [t for t in missing if idx.idf_of(t) >= 0.72 * idx.max_idf]
        if rare_missing and top.coverage < 0.75:
            return False
        return True

    def _compose(self, kb: SnapshotKB, q: Query, top: Hit, hits: list) -> str:
        p = top.passage
        page = p.page
        idx = kb.index
        body = p.text
        # extend a short passage with what follows it on the same page
        extended = False
        if len(body) < 260:
            nxt = [x for x in page.passages if x.order == p.order + 1 and not x.boiler]
            if nxt and len(body) + len(nxt[0].text) < 900:
                body = body + "\n" + nxt[0].text
                extended = True
        body = idx.focus(body, q.text, 640) if extended else idx.excerpt(p, q.text, 640)
        if p.heading and p.heading != page.title and p.heading.lower() not in body.lower() and len(p.heading) < 100:
            body = f"{p.heading}: {body}"
        # A dated article states its news in the lead paragraph. A question that only names a topic
        # ("what has Forbes said about Dupaco?") is answered by that lead alone: quoting further paragraphs
        # of an old article only adds dated detail (survey years, earlier figures) that may be stale.
        core = set(q.toks)
        lead = next((x for x in page.passages if not x.boiler), None) if page.article_date else None
        if lead is not None and len(core) <= 2 and idx.unit_coverage(lead, q.text) >= idx.unit_coverage(p, q.text):
            return idx.focus(lead.text, q.text, 640)
        # otherwise a press release's lead is quoted first, then the passage that matched
        if page.kind == "news" and p.order > 0 and lead is not None and lead is not p:
            ttoks = idx.page_title_toks.get(id(page), set())
            tcov = sum(idx.idf_of(t) for t in core if t in ttoks) / (sum(idx.idf_of(t) for t in core) or 1.0)
            if tcov >= 0.35:
                lead_txt = idx.focus(lead.text, q.text, 420)
                if lead_txt[:60] not in body:
                    body = lead_txt + "\n" + body
        # supporting passages: the best complementary passage of the same page, and of one other
        # current (undated) page whose title is about the question
        used = {id(p)}
        extras: list = []
        same = [x for x in page.passages if id(x) not in used and not x.boiler and x.text[:50] not in body]
        if same:
            qset = set(q.toks)

            def head_hit(x) -> int:          # a section whose own heading names the topic beats a passing mention
                if x.heading in (page.title, page.h1):
                    return 0
                return len(qset & set(tokens(x.heading)))

            best = max(same, key=lambda x: (round(idx.unit_coverage(x, q.text), 3), head_hit(x), -x.order))
            if idx.unit_coverage(best, q.text) >= 0.6:
                extras.append(best)
                used.add(id(best))
        core = set(q.toks)
        for h in hits:
            hp = h.passage.page
            if hp is page or id(h.passage) in used or h.score < 0.6 * top.score:
                continue
            if hp.kind not in ("product", "rates", "promo", "legal") or hp.stale_days > 20:
                continue
            if not (core & idx.page_title_toks.get(id(hp), set())):
                continue
            cands = [x.passage for x in hits if x.passage.page is hp]
            best = max(cands, key=lambda x: (round(idx.unit_coverage(x, q.text), 3), -x.order))
            if idx.unit_coverage(best, q.text) >= 0.6 and best.text[:50] not in body:
                extras.append(best)
            break
        for x in extras[:2]:
            seg = idx.excerpt(x, q.text, 420)
            if x.heading and x.heading not in (x.page.title, x.page.h1) and x.heading.lower() not in seg.lower() \
                    and len(x.heading) < 100:
                seg = f"{x.heading}: {seg}"
            if len(body) + len(seg) <= 1250:
                body += "\n" + seg
        return body


def _pct(v: str) -> Optional[float]:
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", v or "")
    return float(m.group(1)) if m else None


def _series_key(p: PageDoc) -> str:
    slug = p.path.rsplit("/", 1)[-1]
    return p.kind + ":" + re.sub(r"-\d{1,2}$", "", slug)


_GLOSS_RE = re.compile(r"\b([a-z]+ [a-z]+):\s*\n((?:- [A-Z][A-Za-z ]{1,20}: [^\n]{2,220}(?:\n|$)){2,6})")


def _build_glossary(pages: list) -> dict:
    """Terms the site defines the same way on several pages, e.g. 'charter area' -> list of states / counties."""
    seen: dict = {}
    for pg in pages:
        if pg.kind == "listing":
            continue
        for m in _GLOSS_RE.finditer(pg.text):
            key = m.group(1).lower()
            items = [re.sub(r"\s+", " ", ln[2:]).strip() for ln in m.group(2).strip().split("\n") if ln.startswith("- ")]
            defn = "; ".join(items)
            seen.setdefault(key, {}).setdefault(defn, set()).add(pg.url)
    out = {}
    for key, defs in seen.items():
        defn, urls = max(defs.items(), key=lambda kv: (len(kv[1]), kv[0]))
        if len(urls) >= 2 and key.split()[0] not in ("the", "following", "these", "those", "and", "or", "for", "of"):
            out[key] = (defn, sorted(urls))
    return out


def _cite_rank(p: PageDoc) -> tuple:
    order = {"product": 0, "rates": 0, "promo": 1, "legal": 2, "blog": 3, "news": 3, "resource": 3, "file": 4,
             "calculator": 5, "listing": 9}
    return (order.get(p.kind, 5), p.stale_days, len(p.path))
