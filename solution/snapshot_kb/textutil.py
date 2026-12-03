"""Text helpers: markdown cleaning, tokenising, dates, numbers. Standard library only."""
from __future__ import annotations

import re
from functools import lru_cache
from typing import Iterable, Optional

# --------------------------------------------------------------------------- unicode / markdown

_TRANS = {
    "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
    "\xa0": " ", "\u200b": "", "\u2011": "-", "\ufeff": "",
}
_TRANS_RE = re.compile("|".join(map(re.escape, _TRANS)))

IMG_RE = re.compile(r"!\[[^\]]*\]\((?:[^()]|\([^()]*\))*\)")
LINK_RE = re.compile(r"\[((?:[^\[\]]|\[[^\[\]]*\])*)\]\(\s*(<[^>]*>|(?:[^()\s]|\([^()]*\))*)(?:\s+\"[^\"]*\")?\s*\)")
BARE_URL_RE = re.compile(r"https?://[^\s)>\]]+")


def fix_unicode(s: str) -> str:
    return _TRANS_RE.sub(lambda m: _TRANS[m.group(0)], s)


def strip_images(md: str) -> str:
    return IMG_RE.sub(" ", md)


def extract_links(md: str) -> list[tuple[str, str, int]]:
    """(anchor text, href, position) for every markdown link (images removed first)."""
    out = []
    for m in LINK_RE.finditer(md):
        text = clean_inline(m.group(1))
        href = m.group(2).strip("<>").strip()
        if href:
            out.append((text, href, m.start()))
    return out


def clean_inline(s: str) -> str:
    """Remove inline markdown decoration from a line, keeping the visible words."""
    s = IMG_RE.sub(" ", s)
    s = LINK_RE.sub(lambda m: m.group(1), s)
    s = s.replace("<br>", " ").replace("<br/>", " ").replace("&amp;", "&").replace("&nbsp;", " ")
    s = s.replace("&#45;", "-").replace("&#39;", "'").replace("&quot;", '"')
    s = s.replace("\\r\\n", " ").replace("\\n", " ").replace("\\r", " ")
    s = re.sub(r"\\([*_#\[\]()|>~`$.!+\-])", r"\1", s)
    s = s.replace("\\\\", " ").replace("\\", " ")
    s = re.sub(r"\*\*|__|(?<!\w)_(?=\S)|(?<=\S)_(?!\w)", "", s)
    s = re.sub(r"(?<!\w)\*(?=\S)|(?<=\S)\*(?!\w)", "", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def clean_block(s: str) -> str:
    s = re.sub(r"^\s{0,3}#{1,6}\s*", "", s)           # heading marks
    s = re.sub(r"^\s{0,3}>\s?", "", s)                 # block quotes
    s = re.sub(r"^\s*[-*+]\s+", "- ", s)               # bullets
    return clean_inline(s)


# --------------------------------------------------------------------------- tokens

STOP = set("""a an and are as at be been but by can could did do does for from had has have how i if in into is it its
me my of on or our shall should so than that the their them then there these they this to us was we were what when
where which who whom why will with would you your yours about any tell give get got need want please know let
dupaco dupaco's credit union cu am im i'm hi hello thanks thank just also some more most much many very s t re ll d
does't isn't there's whats what's current currently now today right like looking look
last year years recent recently latest ago ever still yet really actually kind kinds type types thing things up down
available offer offers offered provide provides something anything say says said mean means""".split())

_WORD_RE = re.compile(r"[a-z0-9]+(?:[$'][a-z0-9]+)*|\$?\d[\d,]*(?:\.\d+)?%?")

_IRREG = {
    "branches": "branch", "fees": "fee", "rates": "rate", "hours": "hour", "loans": "loan", "cards": "card",
    "certificates": "certificate", "cds": "cd", "children": "child", "people": "person", "members": "member",
    "addresses": "address", "businesses": "business", "accounts": "account", "savings": "saving", "taxes": "tax",
    "employees": "employee", "atms": "atm", "iras": "ira", "locations": "location", "mortgages": "mortgage",
    "wallets": "wallet", "eligibility": "eligible", "membership": "member", "closing": "close", "closed": "close",
    "closes": "close", "closure": "close", "joining": "join", "joined": "join", "opened": "open", "opening": "open",
    "opens": "open", "paid": "pay", "paying": "pay", "pays": "pay", "payments": "payment", "earned": "earn",
    "earning": "earn", "earns": "earn", "earnings": "earn", "recognized": "recognize", "recognition": "recognize",
    "recognizes": "recognize", "awards": "award", "awarded": "award", "volunteered": "volunteer",
    "volunteering": "volunteer", "volunteers": "volunteer", "students": "student", "refinancing": "refinance",
    "refinanced": "refinance", "refi": "refinance", "lending": "loan", "lender": "loan", "borrowing": "borrow",
    "deposits": "deposit", "transfers": "transfer", "wires": "wire", "offered": "offer", "offers": "offer",
    "offering": "offer", "used": "use", "using": "use", "uses": "use", "dividends": "dividend",
    "flexibility": "flexible", "going": "go", "goes": "go", "received": "receive", "receiving": "receive",
    "receives": "receive", "eligibility": "eligible", "located": "locate", "location": "location",
    "universities": "university", "colleges": "college", "scholarships": "scholarship", "grants": "grant",
    "donations": "donation", "applying": "apply", "applied": "apply", "applies": "apply",
    "applications": "application", "qualifies": "qualify", "qualified": "qualify", "qualifying": "qualify",
    "requirements": "requirement", "required": "require", "requires": "require", "phones": "phone",
    "numbers": "number", "insured": "insure", "insurance": "insurance", "investments": "investment",
    "investing": "invest", "retirement": "retirement", "retiring": "retire", "retired": "retire",
    "transferring": "transfer", "transferred": "transfer", "ordering": "order", "ordered": "order",
    "replacing": "replace", "replaced": "replace", "replacement": "replace", "stolen": "stolen",
    "reporting": "report", "reported": "report", "named": "name", "names": "name", "ranked": "rank",
    "ranks": "rank", "ranking": "rank", "rankings": "rank", "honored": "honor", "honors": "honor",
    "founded": "found", "founding": "found", "merged": "merge", "merger": "merge", "acquired": "acquire",
    "acquisition": "acquire", "acquires": "acquire", "donated": "donate", "gave": "give", "given": "give",
    "saved": "save", "saves": "save", "saving": "saving", "bought": "buy", "buying": "buy", "buys": "buy",
    "sold": "sell", "selling": "sell", "calling": "call", "called": "call", "calls": "call",
    "info": "information", "infos": "information", "details": "detail", "shuts": "shut", "shutting": "shut",
    "ends": "end", "ended": "end", "ending": "end", "expires": "expire", "expired": "expire", "expiring": "expire",
    "locations": "location", "took": "take", "taken": "take", "takes": "take", "taking": "take",
}


@lru_cache(maxsize=262144)
def stem(w: str) -> str:
    if w in _IRREG:
        return _IRREG[w]
    if len(w) > 4 and w.endswith("'s"):
        w = w[:-2]
    if len(w) > 5 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 5 and w.endswith("ing") and not w.endswith("thing"):
        return w[:-3]
    if len(w) > 4 and w.endswith("ed") and not w.endswith("eed"):
        return w[:-2] if not w.endswith("ied") else w[:-3] + "y"
    if len(w) > 4 and w.endswith("es") and w[-3] in "sxz":
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss") and not w.endswith("us") and not w.endswith("is"):
        return w[:-1]
    return w


def words(text: str) -> list[str]:
    """Lower-cased raw word tokens ("home$tart" -> "homestart", "1st" kept)."""
    out = []
    for m in _WORD_RE.finditer(fix_unicode(text).lower()):
        w = m.group(0)
        if "$" in w and not w.startswith("$"):
            w = w.replace("$", "s")
        w = w.replace("'", "") if not w.endswith("'s") else w[:-2]
        if w:
            out.append(w)
    return out


@lru_cache(maxsize=131072)
def _tokens(text: str, keep_stop: bool) -> tuple:
    out = []
    for w in words(text):
        if not keep_stop and w in STOP:
            continue
        out.append(stem(w))
    return tuple(out)


def tokens(text: str, keep_stop: bool = False) -> list[str]:
    # memoised: most pages are identical across snapshots, so the same passages are tokenised again and again
    return list(_tokens(text, keep_stop))


# --------------------------------------------------------------------------- dates

MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6, "july": 7, "august": 8,
    "september": 9, "october": 10, "november": 11, "december": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "sept": 9, "oct": 10,
    "nov": 11, "dec": 12,
}
MONTH_NAMES = ["", "January", "February", "March", "April", "May", "June", "July", "August", "September",
               "October", "November", "December"]
_MONTH_ALT = "|".join(sorted(MONTHS, key=len, reverse=True))
LONG_DATE_RE = re.compile(rf"\b({_MONTH_ALT})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})\b", re.I)
MONTH_YEAR_RE = re.compile(rf"\b({_MONTH_ALT})\.?,?\s+(?:of\s+)?(\d{{4}})\b", re.I)
NUM_DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{2,4})\b")
ISO_DATE_RE = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")


def iso(y: int, m: int, d: int) -> str:
    return f"{y:04d}-{m:02d}-{d:02d}"


def parse_long_date(text: str) -> Optional[str]:
    m = LONG_DATE_RE.search(text)
    if not m:
        return None
    return iso(int(m.group(3)), MONTHS[m.group(1).lower()], int(m.group(2)))


def parse_num_date(text: str) -> Optional[str]:
    m = NUM_DATE_RE.search(text)
    if not m:
        return None
    mo, d, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if y < 100:
        y += 2000
    if not (1 <= mo <= 12 and 1 <= d <= 31):
        return None
    return iso(y, mo, d)


def pretty_date(iso_date: str) -> str:
    try:
        y, m, d = (int(x) for x in iso_date[:10].split("-"))
        return f"{MONTH_NAMES[m]} {d}, {y}"
    except Exception:
        return iso_date


def month_end(y: int, m: int) -> str:
    days = [31, 29 if (y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    return iso(y, m, days[m - 1])


# --------------------------------------------------------------------------- numbers

PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")
MONEY_RE = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?\s*(k|thousand|million|m\b)?", re.I)


def pct_values(text: str) -> list[float]:
    return [float(m.group(1)) for m in PCT_RE.finditer(text)]


def fmt_pct(v: float) -> str:
    return f"{v:.2f}%" if abs(v * 100 - round(v * 100)) < 1e-6 else f"{v:g}%"


def money_values(text: str) -> list[float]:
    out = []
    for m in MONEY_RE.finditer(text):
        v = float(m.group(1).replace(",", "") + ("." + m.group(2) if m.group(2) else ""))
        suf = (m.group(3) or "").lower()
        if suf in ("k", "thousand"):
            v *= 1_000
        elif suf in ("m", "million"):
            v *= 1_000_000
        out.append(v)
    return out


def first_sentences(text: str, max_chars: int) -> str:
    """Trim to whole sentences within max_chars."""
    text = text.strip()
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    ends = [m.end() for m in re.finditer(r"[.!?](?:[\"')\]]+)?(?=\s|$)", cut)]
    ends = [e for e in ends if not re.search(r"\b(?:a|p)\.m\.$|\b(?:St|Rd|Ave|Dr|Ln|Blvd|Inc|No|vs|Mr|Mrs|Ms|Dr|ext|Wis|Ill)\.$", cut[:e])]
    if ends and ends[-1] > max_chars * 0.4:
        return cut[: ends[-1]].strip()
    sp = cut.rfind(" ")
    return (cut[:sp] if sp > 0 else cut).rstrip(",;:- ") + "..."


def split_sentences(text: str) -> list[str]:
    parts, start = [], 0
    for m in re.finditer(r"[.!?](?:[\"')\]]+)?\s+(?=[A-Z0-9\"'(\[$])", text):
        seg = text[start:m.end()].strip()
        if re.search(r"\b(?:a|p)\.m\.$|\b(?:St|Rd|Ave|Dr|Ln|Blvd|Inc|No|vs|Mr|Mrs|Ms|ext|Wis|Ill|U\.S)\.$", seg):
            continue
        if seg:
            parts.append(seg)
        start = m.end()
    tail = text[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def uniq(seq: Iterable) -> list:
    seen, out = set(), []
    for x in seq:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out
