"""BM25 passage retrieval with authority / recency priors. Pure Python, deterministic."""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from typing import Callable, Optional

from .pages import AUTHORITY, PageDoc, Passage
from .rates import digits_for_words
from .textutil import STOP, parse_num_date, stem, tokens, words

# query-side synonyms (stemmed form -> extra stemmed terms, weighted lower than the original)
SYN = {
    "cd": ["certificate"], "certificate": ["cd"],
    "car": ["auto", "vehicle"], "auto": ["vehicle", "car"], "vehicle": ["auto", "car"], "truck": ["auto", "vehicle"],
    "mortgage": ["home", "homebuy"], "house": ["home"], "homebuyer": ["homebuy", "home"],
    "phone": ["call", "telephone"], "telephone": ["phone", "call"],
    "update": ["change"], "change": ["update"], "edit": ["change", "update"],
    "eligible": ["join", "eligibility", "qualify"], "qualify": ["eligible", "join"], "become": ["join"],
    "join": ["become", "eligible"], "signup": ["join", "enroll"], "enroll": ["join", "signup"],
    "wallet": ["pay"], "kid": ["child", "youth"], "child": ["kid", "youth"], "teen": ["youth", "student"],
    "lost": ["stolen", "lose"], "stolen": ["lost"], "fee": ["cost", "charge"], "cost": ["fee"], "charge": ["fee"],
    "staff": ["employee"], "employee": ["staff"], "worker": ["employee"],
    "job": ["career"], "career": ["job"], "hire": ["career"],
    "scholarship": ["student"], "college": ["student", "university"], "university": ["college", "student"],
    "grant": ["award"], "donate": ["donation", "give"], "charity": ["nonprofit", "community"],
    "app": ["mobile", "shine"], "online": ["shine", "digital"], "login": ["log", "shine"],
    "ceo": ["president", "chief"], "president": ["ceo"],
    "start": ["begin", "found"], "founded": ["found"], "establish": ["found"],
    "insurance": ["insure", "coverage"], "invest": ["investment"], "retire": ["retirement", "ira"],
    "zelle": ["transfer", "pay"], "wire": ["transfer"], "deposit": ["direct"],
    "fraud": ["scam", "identity"], "scam": ["fraud"], "identity": ["fraud"],
    "refinance": ["refi"], "heloc": ["equity"], "debit": ["moneycard", "card"], "moneycard": ["debit"],
    "award": ["recognize", "honor", "rank", "name"], "recognize": ["award", "rank", "name", "honor"],
    "honor": ["award", "recognize"], "rank": ["recognize", "name"],
    "close": ["closure"], "open": ["opening"], "location": ["branch"], "office": ["branch"],
    "shut": ["close"], "end": ["close", "expire"], "expire": ["end"], "locator": ["location", "find"],
    "staff": ["employee"], "info": ["information"], "detail": ["information"],
    "amount": ["much"], "apply": ["application"], "skip": ["defer"], "overdraft": ["courtesy", "nsf"],
    "budget": ["money", "spend"], "save": ["saving"], "bonus": ["reward", "giveback"], "reward": ["point"],
}


# How members say things -> the words the site uses. Applied to the question before tokenising.
_REWRITES = [
    (re.compile(r"\bmembership (?:eligibility|requirements?|criteria|qualifications?)\b|"
                r"\beligib\w+ (?:for|to) (?:membership|join|become)\b|\bqualif\w+ (?:for|to) (?:membership|join)\b|"
                r"\b(?:become|becoming) a (?:dupaco )?member\b|\bwho can (?:join|be a member)\b|"
                r"\b(?:am|are|is) (?:i|we|he|she|they) eligible\b", re.I), " join eligible "),
    (re.compile(r"\bsign(?:ing)?[- ]up\b|\bsignup\b", re.I), " join enroll "),
    (re.compile(r"\bshut(?:s|ting)?[- ]?down\b|\bshutter(?:ed|ing)?\b|\bclos(?:e|es|ing) (?:its|their) doors\b", re.I), " close "),
    (re.compile(r"\bdrive[- ]?(?:thru|through|in)\b", re.I), " drive-up "),
    (re.compile(r"\bvto\b", re.I), " volunteer time off vto "),
    (re.compile(r"\b(?:contact|personal|account) info\b", re.I), " contact information "),
    (re.compile(r"\bcashier'?s? checks?\b", re.I), " official check cashier "),
    (re.compile(r"\b(?:e-?statements?|paperless statements?)\b", re.I), " estatements "),
    (re.compile(r"\bfirst[- ]time (?:home ?buyers?|buyers?)\b", re.I), " first-time homebuyer "),
]


_MONTH_ALT = ("jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|"
              "oct(?:ober)?|nov(?:ember)?|dec(?:ember)?")
# "as of May 2026", "in January 2026", "on June 9, 2026", "2026-05-31": which snapshot to read, not what to match
_DATE_PHRASE = re.compile(r"\b(?:(?:as of|in|during|on|for|from|by|since|back in|at the end of|end of)\s+)?"
                          rf"(?:{_MONTH_ALT})\.?\s+(?:\d{{1,2}}(?:st|nd|rd|th)?,?\s+)?(?:19|20)\d\d\b|"
                          r"\b(?:as of\s+)?(?:19|20)\d\d-\d\d(?:-\d\d)?\b", re.I)


def qtokens(query: str) -> list[str]:
    """Tokens of a question after mapping member vocabulary onto site vocabulary."""
    q = _DATE_PHRASE.sub(" ", query)         # dates choose the snapshot; they are not words to look for
    q = digits_for_words(q)                  # "six month" -> "6 month", as the site writes it
    for rx, rep in _REWRITES:
        if rx.search(q):
            q = q + rep
    out = []
    for t in tokens(q):
        if t not in out:
            out.append(t)
    return out


# "offer ended 2025-09-30", "this promotion has expired", "expires 7/31/26" (when that date has passed)
_EXPIRED_RE = re.compile(r"\b(?:offers?|promotions?|promos?|specials?|deals?|sales?)\b[^.\n]{0,40}?\b(?:has |had |have )?"
                         r"(?:ended|expired)\b|\b(?:offer|promotion|promo) (?:has |is )?(?:ended|expired|over)\b|"
                         r"\bno longer (?:available|offered)\b", re.I)
_EXPIRES_ON = re.compile(r"\b(?:expire[sd]?|ends?|ended|valid (?:through|until)|good (?:through|until)|through)\s+(?:on\s+)?"
                         r"(\d{1,2}/\d{1,2}/\d{2,4}|20\d\d-\d\d-\d\d)", re.I)


def is_expired_offer(text: str, as_of: str) -> bool:
    """True if the passage says an offer has ended, or gives an end date that is before `as_of`."""
    for m in _EXPIRED_RE.finditer(text):
        if not re.search(r"\b(?:not|never|yet to)\b|n't\b", m.group(0), re.I):
            return True
    for m in _EXPIRES_ON.finditer(text):
        raw = m.group(1)
        d = raw if "-" in raw else parse_num_date(raw)
        if d and as_of and d < as_of[:10]:
            return True
    return False


_PHRASE_RE = re.compile(r"(?<![\w$])([A-Z][\w$'&-]*(?:\s+(?:of|the|and|for|&)\s+[A-Z][\w$'&-]*|\s+[A-Z0-9][\w$'&-]*){1,4})")
_PHRASE_SKIP = {"dupaco", "dupaco's", "i", "what", "how", "who", "when", "where", "why", "which", "can", "do", "does",
                "is", "are", "tell", "give", "please", "credit", "union", "community"}


def proper_phrases(query: str) -> list[str]:
    """Multi-word names in the question ("Thank Use", "Money Makeover", "Gift of Innovation"), lower-cased."""
    out = []
    for m in _PHRASE_RE.finditer(query):
        ws = m.group(1).split()
        while ws and ws[0].lower().strip("'s") in _PHRASE_SKIP:
            ws = ws[1:]
        while ws and ws[-1].lower() in _PHRASE_SKIP:
            ws = ws[:-1]
        if len(ws) >= 2:
            ph = " ".join(ws).lower().replace("’", "'")
            ph = re.sub(r"'s$", "", ph)
            if ph not in out:
                out.append(ph)
    return out


def expand(qtoks: list[str]) -> dict[str, float]:
    w: dict[str, float] = {}
    for t in qtoks:
        w[t] = max(w.get(t, 0.0), 1.0)
    for t in qtoks:
        for s in SYN.get(t, ()):
            if s not in w:
                w[s] = 0.45
    return w


def _slug_tokens(url: str) -> list[str]:
    path = re.sub(r"^https?://[^/]+", "", url)
    return tokens(re.sub(r"[-_/.]", " ", path))


def recency_factor(page: PageDoc) -> float:
    """Dated articles: the newer, the more likely still true. 0.80 (<=2016) .. 1.0 (snapshot date)."""
    if page.kind not in ("news", "blog", "resource") or not page.article_date:
        return 1.0
    try:
        y, m = int(page.article_date[:4]), int(page.article_date[5:7])
        sy, sm = int(page.snapshot_date[:4]), int(page.snapshot_date[5:7])
    except ValueError:
        return 0.9
    age = max(0.0, (sy - y) + (sm - m) / 12.0)
    return max(0.72, 1.0 - 0.035 * age)


class Hit:
    __slots__ = ("score", "passage", "coverage", "matched")

    def __init__(self, score, passage, coverage, matched):
        self.score, self.passage, self.coverage, self.matched = score, passage, coverage, matched


class PassageIndex:
    K1, B = 1.4, 0.6

    CARRIED_FACTOR = 0.45      # a page the latest crawl no longer has: last resort only
    EXPIRED_FACTOR = 0.3       # a passage announcing that an offer ended / expired

    def __init__(self, pages: list[PageDoc], carried_ids: Optional[set] = None):
        self.pages = pages
        self.carried = carried_ids or set()
        self.passages: list[Passage] = []
        self.expired: set = set()            # ids of passages about an offer that has ended
        # boilerplate ("About Dupaco ...") is repeated on ~100 press releases with different numbers;
        # only the newest dated copy is a statement about *now*.
        newest_boiler: Optional[Passage] = None
        for pg in pages:
            for p in pg.passages:
                if p.boiler:
                    if id(pg) in self.carried:
                        continue
                    if pg.article_date and (newest_boiler is None or pg.article_date > newest_boiler.page.article_date):
                        newest_boiler = p
                    continue
                self.passages.append(p)
                if is_expired_offer(p.text, pg.snapshot_date):
                    self.expired.add(id(p))
        self.newest_boiler = newest_boiler
        if newest_boiler is not None:
            self.passages.append(newest_boiler)

        self.doc_tf: list[Counter] = []
        self.doc_len: list[float] = []
        self.postings: dict[str, list[int]] = defaultdict(list)
        self.page_title_toks: dict[int, set] = {}
        self.page_tf: dict[int, Counter] = {}
        self.page_len: dict[int, int] = {}
        self.page_name_toks: dict[int, set] = {}
        self.page_title_low: dict[int, str] = {}
        df: Counter = Counter()
        for i, p in enumerate(self.passages):
            toks = tokens(p.text)
            head = tokens(p.heading) if p.heading else []
            tf = Counter(toks)
            if p.heading not in (p.page.title, p.page.h1):
                for h in head:           # a section heading says what the passage is about
                    tf[h] += 3
            self.doc_tf.append(tf)
            self.doc_len.append(len(toks) + len(head) + 1)
            for t in tf:
                self.postings[t].append(i)
                df[t] += 1
            pid = id(p.page)
            if pid not in self.page_title_toks:
                self.page_title_toks[pid] = (set(tokens(p.page.title)) | set(_slug_tokens(p.page.url))
                                             | set(tokens(p.page.h1)))
                last = p.page.path.rsplit("/", 1)[-1]
                self.page_name_toks[pid] = set(tokens(re.sub(r"[-_.]", " ", re.sub(r"-(lp|\d{1,2})$", "", last))))
                self.page_title_low[pid] = f"{p.page.title} | {p.page.h1}".lower()
            # page-level term counts: is the whole page about the query's topic?
            ptf = self.page_tf.setdefault(pid, Counter())
            ptf.update(toks)
            self.page_len[pid] = self.page_len.get(pid, 0) + len(toks)
        for pid, ttoks in self.page_title_toks.items():
            for t in ttoks:
                self.page_tf[pid][t] += 4
        self.page_df: Counter = Counter()
        for ptf in self.page_tf.values():
            self.page_df.update(ptf.keys())
        self.n_pages = max(1, len(self.page_tf))
        self.avg_page_len = ((sum(self.page_len.values()) / self.n_pages) if self.page_len else 1.0) or 1.0
        self.N = max(1, len(self.passages))
        self.avg_len = sum(self.doc_len) / self.N if self.passages else 1.0
        self.idf = {t: math.log(1.0 + (self.N - n + 0.5) / (n + 0.5)) for t, n in df.items()}
        self.max_idf = math.log(1.0 + (self.N + 0.5) / 0.5)
        # corpus vocabulary including titles (for "does the site mention X at all?")
        self.vocab = set(df)
        for s in self.page_title_toks.values():
            self.vocab |= s

    def idf_of(self, t: str) -> float:
        return self.idf.get(t, self.max_idf)

    def search(self, query: str, k: int = 12, page_filter: Optional[Callable[[PageDoc], bool]] = None,
               prior: Optional[Callable[[PageDoc], float]] = None, extra_terms: Optional[dict] = None,
               expired_factor: Optional[float] = None) -> list[Hit]:
        expired_factor = self.EXPIRED_FACTOR if expired_factor is None else expired_factor
        qtoks = qtokens(query)
        phrases = proper_phrases(query)
        if not qtoks and phrases:                # a name made only of common words ("Thank Use")
            qtoks = [t for ph in phrases for t in tokens(ph, keep_stop=True) if t in self.vocab]
        if not qtoks:
            return []
        weights = expand(qtoks)
        if extra_terms:
            for t, w in extra_terms.items():
                weights[t] = max(weights.get(t, 0.0), w)
        core = {t for t in qtoks}
        core_idf = sum(self.idf_of(t) for t in core) or 1.0
        scores: dict[int, float] = defaultdict(float)
        for t, w in weights.items():
            post = self.postings.get(t)
            if not post:
                continue
            idf = self.idf[t]
            for i in post:
                tf = self.doc_tf[i][t]
                denom = tf + self.K1 * (1 - self.B + self.B * self.doc_len[i] / self.avg_len)
                scores[i] += w * idf * tf * (self.K1 + 1) / denom
        # page-level BM25 (topicality of the whole page), normalised to [0, 1]
        page_score: dict[int, float] = {}
        for pid in {id(self.passages[i].page) for i in scores}:
            ptf = self.page_tf[pid]
            plen = self.page_len.get(pid, 1)
            ps = 0.0
            for t, w in weights.items():
                f = ptf.get(t, 0)
                if not f:
                    continue
                pidf = math.log(1.0 + (self.n_pages - self.page_df[t] + 0.5) / (self.page_df[t] + 0.5))
                ps += w * pidf * f * 2.2 / (f + 1.2 * (0.4 + 0.6 * plen / self.avg_page_len))
            page_score[pid] = ps
        max_ps = max(page_score.values()) if page_score else 1.0
        hits = []
        for i, s in scores.items():
            p = self.passages[i]
            pg = p.page
            if page_filter and not page_filter(pg):
                continue
            s *= 0.75 + 0.5 * (page_score.get(id(pg), 0.0) / (max_ps or 1.0))
            ttoks = self.page_title_toks[id(pg)]
            tf = self.doc_tf[i]
            in_text = {t for t in core if t in tf}
            in_syn = {t for t in core if t not in in_text and any(sy in tf for sy in SYN.get(t, ()))}
            in_title = {t for t in core if t in ttoks and t not in in_text and t not in in_syn}
            title_bonus = sum(self.idf_of(t) for t in core if t in ttoks)
            matched = in_text | in_syn | in_title
            # what the passage itself says counts fully; a synonym or a title-only match counts partly
            coverage = (sum(self.idf_of(t) for t in in_text) + 0.6 * sum(self.idf_of(t) for t in in_syn)
                        + 0.5 * sum(self.idf_of(t) for t in in_title)) / core_idf
            s = (s + 0.30 * title_bonus) * (0.25 + 0.75 * coverage)
            s *= AUTHORITY.get(pg.kind, 0.7) * recency_factor(pg)
            if pg.kind in ("news", "blog", "resource") and p.order <= 1 and title_bonus > 0:
                s *= 1.12                    # the lead paragraph of an article is its summary
            # the page *named after* what was asked ("/money-makeover", "/foundation") is the page about it
            name = self.page_name_toks.get(id(pg), ())
            if pg.form_lines >= 8 and self.page_len.get(id(pg), 0) < 260:
                s *= 0.5                     # the page is essentially a sign-up form, not information
            elif name and len(name) <= 4:
                hit_n = sum(1 for t in name if t in weights)
                if hit_n == len(name):
                    s *= 1.5 if pg.kind in ("product", "promo", "rates") else 1.2
                elif hit_n >= 2:
                    s *= 1.2
            # a proper name from the question appearing verbatim
            if phrases:
                low_text = p.text.lower()
                tl = self.page_title_low.get(id(pg), "")
                for ph in phrases:
                    if ph in low_text or ph in p.heading.lower():
                        s *= 1.6
                    elif ph in tl:
                        s *= 1.3
            if pg.stale_days > 20:
                s *= 0.9
            if id(pg) in self.carried:
                s *= self.CARRIED_FACTOR
            if id(p) in self.expired:
                s *= expired_factor
            if prior:
                s *= prior(pg)
            hits.append(Hit(s, p, coverage, matched))
        hits.sort(key=lambda h: (-h.score, h.passage.page.url, h.passage.order))
        # de-duplicate identical text shown on several pages
        seen, out = set(), []
        for h in hits:
            sig = re.sub(r"\W+", "", h.passage.text.lower())[:160]
            if sig in seen:
                continue
            seen.add(sig)
            out.append(h)
            if len(out) >= k:
                break
        return out

    def mentions(self, word: str) -> bool:
        return stem(word.lower()) in self.vocab

    # ------------------------------------------------------------------ query-focused excerpt
    @staticmethod
    def units(text: str) -> list[str]:
        """Answer-sized pieces of a passage: list items, FAQ question+answer pairs, sentences."""
        raw: list[str] = []
        for ln in text.split("\n"):
            ln = ln.strip()
            if not ln:
                continue
            if len(ln) > 260 and not ln.startswith("- "):
                raw.extend(_sentences(ln))
            else:
                raw.append(ln)
        out: list[str] = []
        for u in raw:
            if out and out[-1].rstrip().endswith("?") and len(out[-1]) < 160 and not u.rstrip().endswith("?"):
                out[-1] = out[-1] + " " + u           # FAQ: keep the answer with its question
            else:
                out.append(u)
        return out

    def unit_coverage(self, passage: Passage, query: str) -> float:
        """Best share of the query's (idf-weighted) terms found in one unit of the passage (+ its heading)."""
        core = set(qtokens(query))
        if not core:
            return 0.0
        total = sum(self.idf_of(t) for t in core) or 1.0
        head = set(tokens(passage.heading)) if passage.heading not in (passage.page.title, passage.page.h1) else set()
        best = 0.0
        for u in self.units(passage.text):
            ut = set(tokens(u)) | head
            got = 0.0
            for t in core:
                if t in ut:
                    got += self.idf_of(t)
                elif any(sy in ut for sy in SYN.get(t, ())):
                    got += 0.6 * self.idf_of(t)
            best = max(best, got / total)
        return best

    def excerpt(self, passage: Passage, query: str, budget: int) -> str:
        """Excerpt of a passage: from the top when its heading already answers to the question, else query-focused."""
        text = passage.text.strip()
        if len(text) <= budget:
            return text
        if passage.heading not in (passage.page.title, passage.page.h1):
            head = set(tokens(passage.heading))
            core = set(qtokens(query))
            total = sum(self.idf_of(t) for t in core) or 1.0
            cov = sum(self.idf_of(t) for t in core if t in head or any(sy in head for sy in SYN.get(t, ()))) / total
            if cov >= 0.6:
                out, used = [], 0
                for u in self.units(text):
                    if out and used + len(u) + 1 > budget:
                        break
                    out.append(u)
                    used += len(u) + 1
                return "\n".join(out)
        return self.focus(text, query, budget)

    def focus(self, text: str, query: str, budget: int) -> str:
        """Keep the lines / sentences of `text` that bear on the query, in order, within `budget` chars."""
        text = text.strip()
        if len(text) <= budget:
            return text
        units = self.units(text)
        weights = expand(qtokens(query))
        scores = []
        for u in units:
            ut = set(tokens(u))
            scores.append(sum(w * self.idf_of(t) for t, w in weights.items() if t in ut))
        best = max(range(len(units)), key=lambda i: (scores[i], -i))
        keep = {best}
        used = len(units[best])
        # a list item needs its lead-in line ("In 2023 alone:")
        if units[best].startswith("- "):
            j = best - 1
            while j >= 0 and units[j].startswith("- "):
                j -= 1
            if j >= 0 and len(units[j]) < 160 and used + len(units[j]) <= budget:
                keep.add(j)
                used += len(units[j])
        lo, hi = best, best
        while True:
            cands = []
            if lo - 1 >= 0 and (lo - 1) not in keep:
                cands.append(lo - 1)
            if hi + 1 < len(units) and (hi + 1) not in keep:
                cands.append(hi + 1)
            cands = [c for c in cands if used + len(units[c]) + 1 <= budget]
            if not cands:
                break
            c = max(cands, key=lambda i: (scores[i], -abs(i - best), -i))
            keep.add(c)
            used += len(units[c]) + 1
            lo, hi = min(lo, c), max(hi, c)
        return "\n".join(units[i] for i in sorted(keep))


def _sentences(text: str) -> list[str]:
    from .textutil import split_sentences
    return split_sentences(text) or [text]
