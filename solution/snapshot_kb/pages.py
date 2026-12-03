"""Turn a crawled markdown page into structured pieces: tables, passages, links, metadata."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlparse

from .textutil import (LINK_RE, clean_block, clean_inline, extract_links, fix_unicode, parse_long_date,
                       parse_num_date, split_sentences, strip_images)

# --------------------------------------------------------------------------- page kinds

# How much we trust a page type as a source of *current* facts (used as a retrieval prior).
AUTHORITY = {
    "rates": 1.0, "product": 1.0, "promo": 0.8, "news": 0.85, "blog": 0.8, "resource": 0.7,
    "file": 0.75, "calculator": 0.55, "legal": 0.75, "listing": 0.15,
}
# Trust order for published rate tables (lower = more authoritative).
RATE_RANK = {"rates": 0, "product": 1, "file": 2, "promo": 3, "calculator": 4, "legal": 4,
             "news": 5, "blog": 5, "resource": 5, "listing": 6}

_LISTING_PATHS = {
    "/newsroom", "/learn/blog", "/resources", "/resources/dupaco-news", "/resources/personal-resources",
    "/resources/business-resources", "/business/resources", "/calculators", "/business-calculators",
}
_PROMO_PATHS = {"/switch-and-earn", "/earn-more", "/offer-expired", "/checking", "/loans", "/membership",
                "/mortgage-refi", "/homebuying-guidance", "/personal-loans", "/thankuse"}


def page_path(url: str) -> str:
    p = urlparse(url if "//" in url else "https://" + url)
    return (p.path or "/").rstrip("/").lower() or "/"


def url_key(url: str) -> str:
    p = urlparse(url if "//" in url else "https://" + url)
    host = p.netloc.lower()
    host = host[4:] if host.startswith("www.") else host
    return host + p.path.rstrip("/").lower()


def classify(url: str) -> str:
    path = page_path(url)
    if urlparse(url if "//" in url else "https://" + url).query:
        return "listing"          # ?campaignId= / ?category= / ?scrollTo= variants of a page crawled elsewhere
    if path in ("/rates", "/business-rates"):
        return "rates"
    if path.startswith("/hubfs/") or re.search(r"\.(pdf|xlsx?|csv|docx?)$", path):
        return "file"
    if "/author/" in path or "/tag/" in path or path in _LISTING_PATHS:
        return "listing"
    if path.startswith("/calculators/") or path.endswith("-calculator"):
        return "calculator"
    if path.startswith("/newsroom/"):
        return "news"
    if path.startswith("/learn/blog/") or re.match(r"^/\d{4}/\d{2}/", path) or path.startswith("/dupacodaily"):
        return "blog"
    if path.startswith("/business/resources/"):
        return "resource"
    if "privacy" in path or "disclosure" in path or path.startswith("/subscription"):
        return "legal"
    if path.endswith("-lp") or path in _PROMO_PATHS:
        return "promo"
    if re.search(r"(?:^|[/-])(?:promos?|promotions?|specials?|special-offers?|offers?)(?:[/-]|$)", path):
        return "promo"
    return "product"


# --------------------------------------------------------------------------- data classes

@dataclass
class Table:
    page: "PageDoc"
    title: str               # short line directly above the table ("Share Savings")
    group: str               # the line above that ("Savings Accounts")
    heading: str             # nearest markdown heading above
    headers: list[str]
    rows: list[list[str]]
    eff_date: Optional[str]  # ISO date parsed from "Rates are effective as of ..."
    notes: str               # footnote text that follows the table
    order: int = 0

    @property
    def url(self) -> str:
        return self.page.url


@dataclass
class Passage:
    page: "PageDoc"
    heading: str
    text: str
    order: int
    boiler: bool = False     # "About Dupaco ..." press-release boilerplate


@dataclass
class PageDoc:
    url: str
    title: str
    kind: str
    fetched_at: str
    snapshot_id: str
    snapshot_date: str
    article_date: Optional[str] = None
    tables: list[Table] = field(default_factory=list)
    passages: list[Passage] = field(default_factory=list)
    links: list[tuple[str, str, str]] = field(default_factory=list)   # (anchor, href, context)
    text: str = ""
    h1: str = ""
    raw: str = ""            # original line structure, kept for documents (PDF / spreadsheet conversions) only
    form_lines: int = 0      # how many web-form widget lines were stripped (a page that is mostly a form)

    @property
    def path(self) -> str:
        return page_path(self.url)

    @property
    def content_date(self) -> str:
        return self.article_date or self.fetched_at[:10]

    @property
    def stale_days(self) -> int:
        """Days between this page's last fetch and the snapshot date (0 = refreshed in this crawl)."""
        try:
            from datetime import date
            a = date.fromisoformat(self.fetched_at[:10])
            b = date.fromisoformat(self.snapshot_date[:10])
            return max(0, (b - a).days)
        except Exception:
            return 0


# --------------------------------------------------------------------------- table parsing

_SEP_RE = re.compile(r"^\|?\s*:?-{3,}")
_FOOT_AFTER_PCT = re.compile(r"(%(?:\s*(?:APR|APY))?)\s*\d\b(?!\.)")
_FOOT_AFTER_PAREN = re.compile(r"\)\s*\d$")
_EFF_RE = re.compile(r"(?:rates?(?: and [a-z ]+)? (?:are )?(?:effective|accurate)(?: as of)?|effective(?: as of)?)\s*:?\s*"
                     r"(\d{1,2}/\d{1,2}/\d{2,4})", re.I)


def _split_row(line: str) -> list[str]:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|") and not line.endswith("\\|"):
        line = line[:-1]
    cells = re.split(r"(?<!\\)\|", line)
    return [c.strip() for c in cells]


def clean_cell(c: str) -> str:
    c = clean_inline(c.replace("\\|", "|"))
    c = _FOOT_AFTER_PCT.sub(r"\1", c)
    c = _FOOT_AFTER_PAREN.sub(")", c)
    c = re.sub(r"\s*\*{1,3}$", "", c)
    c = re.sub(r"(?<=[.!])\s+\d$", "", c)          # footnote marker after a sentence: "... will apply. 4"
    return c.strip()


def clean_header(c: str) -> str:
    c = clean_inline(c.replace("\\|", "|"))
    c = re.sub(r"(?<=[A-Za-z)])\s*\d$", "", c)      # footnote marker
    c = re.sub(r"^\*+|\*+$", "", c)
    return c.strip()


def _is_titleish(line: str) -> bool:
    s = line.strip()
    if not s or s.startswith("|") or len(s) > 90:
        return False
    if re.match(r"^\d?\s?[A-Z][^.]{0,60}:\s", s) and len(s) > 60:   # footnote sentence
        return False
    return not re.search(r"[.!?]$", s) or len(s) < 40


# --------------------------------------------------------------------------- page parsing

_CUT_MARKERS = re.compile(r"^\s{0,3}#{0,6}\s*\**(Handpicked [Ff]or You|Related (?:posts|articles)|You may also like)\**\s*$")
_JUNK_LINE = re.compile(r"^\s*(✕|\[Continue\]\([^)]*\)\s*Cancel|Previous|Next|Loading locations\.\.\.|Go|"
                        r"\d+ min read|View full post|Keep reading|\* \* \*|- \d+)\s*$", re.I)
# web-form widgets, captchas and country pickers that the crawler captured as text
_FORM_JUNK = re.compile(r"\(Required\)|^\s*(?:First Name|Last Name|Email|Phone number|Yes, I am|No, not yet|PreviousNext|"
                        r"PreviousSubmit|Submit|\d{1,3}%|My username|My password|Recover username|Reset password|Log in|"
                        r"Sign up|Not a Shine user yet\?|Morning|Afternoon|Evening|Next|Something else)(?:\\?\*)?\s*$|"
                        r"[\U0001F1E6-\U0001F1FF]{2}|^\s*Please Select|Heads up! This link leads to a different website|"
                        r"Select all images with|^\s*I have a general question about|Something went wrong\. Please try again|"
                        r"isn't responsible for the site's content|^\s*Hint: This form uses|^\s*You're (?:now )?leaving", re.I)
_BOILER_RE = re.compile(r"(ABOUT DUPACO|Dupaco Community Credit Union is a not-for-profit, member-owned financial "
                        r"cooperative|membership has grown to (?:more than|nearly|over))", re.I)
_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.*)$")
_DATE_ONLY = re.compile(r"^(?:January|February|March|April|May|June|July|August|September|October|November|December|"
                        r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.? \d{1,2}, \d{4}$")
_ONLY_LINKS = re.compile(r"^(?:\s*\[(?:[^\[\]]|\[[^\[\]]*\])*\]\((?:[^()\s]|\([^()]*\))*\)\s*)+$")


def parse_page(url: str, title: str, markdown: str, fetched_at: str, snapshot_id: str, snapshot_date: str) -> PageDoc:
    kind = classify(url)
    page = PageDoc(url=url, title=clean_inline(fix_unicode(title or "")).replace(" | Dupaco", "").strip(),
                   kind=kind, fetched_at=fetched_at or snapshot_date, snapshot_id=snapshot_id,
                   snapshot_date=snapshot_date)
    raw = fix_unicode(markdown or "")
    raw = strip_images(raw)
    lines = raw.split("\n")
    if kind == "file":
        page.raw = raw

    if kind in ("news", "blog", "resource"):
        head = "\n".join(lines[:14])
        page.article_date = parse_long_date(head)
        if not page.article_date:
            m = re.match(r"^/(\d{4})/(\d{2})/(\d{2})/", page.path)
            if m:
                page.article_date = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
            else:
                m = re.match(r"^/dupacodaily/(\d{4})/(\d{2})/", page.path)
                if m:
                    page.article_date = f"{m.group(1)}-{m.group(2)}-01"

    # cut the "related posts" tail
    for i, ln in enumerate(lines):
        if _CUT_MARKERS.match(ln) and i > 5:
            lines = lines[:i]
            break

    # ---- links (anchor, href, surrounding line)
    for ln in lines:
        if "](" not in ln:
            continue
        ctx = clean_block(ln)
        for anchor, href, _ in extract_links(ln):
            if href.startswith(("tel:", "mailto:", "javascript:", "#")) or len(href) > 300:
                continue
            page.links.append((anchor, href, ctx[:300]))

    # ---- blocks
    heading = page.title
    blocks: list[tuple[str, str, str]] = []      # (type, heading, text)
    i, n = 0, len(lines)
    para: list[str] = []
    order = 0

    def flush_para():
        nonlocal para
        if para:
            txt = clean_inline(" ".join(para))
            if txt:
                blocks.append(("p", heading, txt))
            para = []

    while i < n:
        ln = lines[i]
        s = ln.strip()
        if not s or _JUNK_LINE.match(s) or _FORM_JUNK.search(s):
            if s and _FORM_JUNK.search(s):
                page.form_lines += 1
            flush_para()
            i += 1
            continue
        if s.startswith("|") and i + 1 < n and _SEP_RE.match(lines[i + 1].strip()):
            flush_para()
            j = i + 2
            while j < n and lines[j].strip().startswith("|"):
                j += 1
            headers = [clean_header(c) for c in _split_row(lines[i])]
            rows = []
            for r in lines[i + 2:j]:
                cells = [clean_cell(c) for c in _split_row(r)]
                if any(cells):
                    rows.append(cells)
            # title / group = the nearest short lines above the table
            above = []
            k = i - 1
            while k >= 0 and len(above) < 2:
                t = lines[k].strip()
                if t and not _JUNK_LINE.match(t):
                    if t.startswith("|"):
                        break
                    above.append(t)
                k -= 1
            t_title = clean_block(above[0]) if above and _is_titleish(above[0]) else ""
            t_title = re.sub(r"^- ", "", t_title)
            t_group = clean_block(above[1]) if len(above) > 1 and _is_titleish(above[1]) else ""
            t_group = re.sub(r"^- ", "", t_group)
            # effective date + notes = lines after the table until the next table / title
            eff, notes, k, seen = None, [], j, 0
            while k < n and seen < 12:
                t = lines[k].strip()
                k += 1
                if not t:
                    continue
                if t.startswith("|"):
                    break
                seen += 1
                ct = clean_block(t)
                if eff is None:
                    m = _EFF_RE.search(ct)
                    if m:
                        eff = parse_num_date(m.group(1))
                if len(ct) < 60 and not re.search(r"[.:]$", ct) and seen > 1 and not ct.startswith(("-", "1", "2", "3", "*")):
                    break     # next section title
                notes.append(ct)
            if rows and headers:
                tb = Table(page=page, title=t_title, group=t_group, heading=heading, headers=headers, rows=rows,
                           eff_date=eff, notes=" ".join(notes)[:3000], order=order)
                page.tables.append(tb)
                blocks.append(("table", heading, _table_text(tb)))
            order += 1
            i = j
            continue
        hm = _HEADING_RE.match(ln)
        if hm:
            flush_para()
            h = clean_block(hm.group(2))
            if h:
                heading = h
                blocks.append(("h", heading, h))
            i += 1
            continue
        if re.match(r"^\s*([-*+]|\d+[.)])\s+", ln):
            flush_para()
            item = clean_block(ln)
            # absorb continuation lines of the same list item
            j = i + 1
            while j < n and lines[j].strip() and not re.match(r"^\s*([-*+]|\d+[.)])\s+", lines[j]) \
                    and not lines[j].strip().startswith(("|", "#")) and lines[j].startswith(("  ", "\t")):
                item += " " + clean_inline(lines[j])
                j += 1
            if item.strip("- "):
                blocks.append(("li", heading, item))
            i = j
            continue
        if _ONLY_LINKS.match(s):
            # call-to-action line made only of links: keep the URL visible ("Become a member: https://...")
            flush_para()
            parts = []
            for anchor, href, _ in extract_links(s):
                if not anchor or not href.startswith("http") or re.search(r"\.(svg|png|jpe?g|webp|gif)(\?|$)", href):
                    continue
                if re.search(r"/(author|tag)/|[?&]category=", href) or len(href) > 160:
                    continue                     # by-lines, tag chips, tracking links
                parts.append(f"{anchor}: {href}")
            if parts:
                blocks.append(("cta", heading, "; ".join(parts)))
            i += 1
            continue
        if _DATE_ONLY.match(s):          # article by-line date
            flush_para()
            i += 1
            continue
        para.append(s)
        i += 1
    flush_para()

    # ---- passages
    # 1) sections = heading + the blocks under it
    sections: list[list] = []
    cur_sec: list = [page.title, []]
    first_h = True
    for btype, bhead, btext in blocks:
        if btype == "table":
            continue                       # tables are answered from structure, not as prose
        if btype == "h":
            if first_h:
                page.h1 = btext
                first_h = False
            sections.append(cur_sec)
            cur_sec = [btext, []]
        else:
            cur_sec[1].append((btype, btext))
    sections.append(cur_sec)

    # 2) an "eyebrow" heading with no body of its own is glued onto the heading that follows it
    merged: list[tuple[str, list]] = []
    carry: Optional[str] = None
    for head, body in sections:
        if not body:
            carry = head if len(head) < 60 else None
            continue
        if carry and head != page.title and carry.lower() not in head.lower():
            head = f"{carry}: {head}"
        carry = None
        merged.append((head, body))

    p_order = 0

    def emit(head: str, txt: str, boiler: bool = False) -> None:
        nonlocal p_order
        txt = txt.strip()
        if len(txt) >= 25 or re.search(r"\d", txt):
            page.passages.append(Passage(page=page, heading=head, text=txt, order=p_order,
                                         boiler=boiler or bool(_BOILER_RE.search(txt))))
            p_order += 1

    group: list[tuple[str, str]] = []       # consecutive tiny sections ("tiles") are kept together
    group_len = 0

    def flush_group() -> None:
        nonlocal group, group_len
        if group:
            head0, body0 = group[0]
            parts = [body0] + [f"{h}: {t}" for h, t in group[1:]]
            emit(head0, "\n".join(parts))
        group, group_len = [], 0

    for head, body in merged:
        sec_text = "\n".join(t for _, t in body)
        if len(sec_text) < 230 and not _BOILER_RE.search(sec_text) and head != page.title:
            if group and group_len + len(sec_text) > 560:
                flush_group()
            group.append((head, sec_text))
            group_len += len(sec_text) + len(head)
            continue
        flush_group()
        cur: list[str] = []
        cur_len = 0
        for btype, btext in body:
            if _BOILER_RE.search(btext) and len(btext) > 150:
                if cur:
                    emit(head, "\n".join(cur))
                    cur, cur_len = [], 0
                emit(head, btext, boiler=True)
                continue
            pieces = [btext]
            if len(btext) > 700:
                pieces, buf = [], ""
                for sent in split_sentences(btext):
                    if buf and len(buf) + len(sent) > 520:
                        pieces.append(buf)
                        buf = sent
                    else:
                        buf = (buf + " " + sent).strip()
                if buf:
                    pieces.append(buf)
            for pc in pieces:
                if cur_len and cur_len + len(pc) > 620:
                    emit(head, "\n".join(cur))
                    cur, cur_len = [], 0
                cur.append(pc)
                cur_len += len(pc)
                if cur_len >= 420 and btype != "li" and not pc.rstrip().endswith(":"):
                    emit(head, "\n".join(cur))
                    cur, cur_len = [], 0
        if cur:
            emit(head, "\n".join(cur))
    flush_group()
    page.text ="\n".join(b[2] for b in blocks if b[0] != "table")
    return page


def _table_text(tb: Table) -> str:
    out = [tb.title or tb.heading, " | ".join(tb.headers)]
    out += [" | ".join(r) for r in tb.rows[:40]]
    return "\n".join(out)
