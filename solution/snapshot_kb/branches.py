"""Branch facts (addresses, phone numbers, lobby / drive-up hours) pulled out of the pages that state them."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from .pages import PageDoc
from .textutil import fix_unicode

_DATELINE = re.compile(r"(?:^|\n)\s*([A-Z][A-Z .]{2,30}), (Iowa|Wis\.|Ill\.|Wisconsin|Illinois|Minn\.)\s*[-–—]")
_LOCATED = re.compile(r"\blocated at (\d[\w .'#-]*?(?:St|Rd|Road|Ave|Avenue|Blvd|Dr|Drive|Ln|Lane|Way|Street|Highway \d+|Hwy\.? \d+|Ct|Court|Pkwy)\b\.?)")
_PHONE = re.compile(r"phone number(?: for the ([\w .'-]+?))? is \(?(\d{3})\)?[ -.](\d{3})[ -.](\d{4})")
_BRANCH_IN = re.compile(r"\b(?:new|newest|expanded|renovated) (?:branch|learning lab)(?:,[^,]*,)? in ([A-Z][a-z]+(?: [A-Z][a-z]+)?)")
_DAY = r"(?:Mon|Tues?|Wed(?:nes)?|Thu(?:rs)?|Fri|Sat(?:ur)?|Sun)(?:day)?s?"
_HOURS_LINE = re.compile(rf"^({_DAY}(?:\s*[-–—&]\s*{_DAY})?)\s*:\s*(.+)$", re.I)
_ADDR_LINE = re.compile(r"^(\d[\w .'#-]+?),\s*([A-Za-z .]+),\s*([A-Z]{2}),?\s*(\d{5})$")

_STATE = {"Iowa": "IA", "Wis.": "WI", "Wisconsin": "WI", "Ill.": "IL", "Illinois": "IL", "Minn.": "MN"}
_STREET_STOP = {"st", "rd", "road", "ave", "avenue", "blvd", "dr", "drive", "ln", "lane", "way", "street", "e", "w",
                "n", "s", "highway", "hwy", "business", "ct", "court", "the", "first", "main"}


@dataclass
class Branch:
    city: str = ""
    state: str = ""
    street: str = ""
    zip: str = ""
    phone: str = ""
    label: str = ""                      # e.g. "East Washington" / "Learning Lab"
    lobby: list = field(default_factory=list)
    drive: list = field(default_factory=list)
    features: str = ""
    page: Optional[PageDoc] = None

    @property
    def name(self) -> str:
        base = self.city or self.label or "Dupaco"
        if self.street:
            st = re.sub(r"^\d+\s+", "", self.street).rstrip(".")
            return f"{base} ({st})"
        return base

    @property
    def address(self) -> str:
        if not self.street:
            return ""
        tail = ", ".join(x for x in (self.city, (self.state + (" " + self.zip if self.zip else "")).strip()) if x)
        return f"{self.street}, {tail}" if tail else self.street

    def name_tokens(self) -> set:
        toks = set()
        for src in (self.city, self.label, re.sub(r"^\d+\s+", "", self.street)):
            for w in re.findall(r"[a-z]+", src.lower()):
                if w not in _STREET_STOP and len(w) > 2:
                    toks.add(w)
        return toks

    def lobby_text(self) -> str:
        return "; ".join(self.lobby)

    def drive_text(self) -> str:
        return "; ".join(self.drive)


def _norm_hours(s: str) -> str:
    s = fix_unicode(s).replace("–", "-").replace("—", "-")
    s = re.sub(r"\s*-\s*", "-", s)
    return re.sub(r"\s+", " ", s).strip()


def _parse_hours_block(text: str) -> tuple[list, list]:
    lobby, drive, mode = [], [], None
    for raw in text.split("\n"):
        ln = raw.strip()
        if not ln:
            continue
        low = ln.lower()
        if low.startswith("about dupaco") or len(ln) > 120:
            break
        if low.startswith("lobby"):
            mode, ln = lobby, ln[5:].strip(" :")
        elif re.match(r"drive[- ]?(up|thru|through)", low):
            mode = drive
            ln = re.sub(r"^drive[- ]?(up|thru|through)", "", ln, flags=re.I).strip(" :")
        if not ln or mode is None:
            continue
        m = _HOURS_LINE.match(ln)
        if m:
            mode.append(f"{_norm_hours(m.group(1))}: {_norm_hours(m.group(2))}")
        elif mode and not re.search(r"\d|closed|atm", low):
            break
    return lobby, drive


def extract_branches(pages: list[PageDoc]) -> list[Branch]:
    out: list[Branch] = []
    for pg in pages:
        txt = pg.text
        # --- press releases with a "Branch hours are:" block
        i = txt.find("ranch hours are")
        if i >= 0:
            lobby, drive = _parse_hours_block(txt[i + len("ranch hours are"):][:700].lstrip(": \n"))
            if lobby or drive:
                b = Branch(page=pg, lobby=lobby, drive=drive)
                m = _DATELINE.search("\n" + txt)
                if m:
                    b.city = m.group(1).strip().title()
                    b.state = _STATE.get(m.group(2), "")
                else:
                    m = _BRANCH_IN.search(txt)
                    if m:
                        b.city = m.group(1)
                m = _LOCATED.search(txt)
                if m:
                    b.street = m.group(1).strip()
                m = _PHONE.search(txt)
                if m:
                    b.phone = f"({m.group(2)}) {m.group(3)}-{m.group(4)}"
                    if m.group(1) and not re.search(r"learning lab", m.group(1), re.I):
                        b.label = re.sub(r"\s*(branch|office)$", "", m.group(1).strip(), flags=re.I)
                if not b.city:
                    m = re.search(r"\bbranch in ([A-Z][a-z]+)", txt)
                    if m:
                        b.city = m.group(1)
                out.append(b)
        # --- the locator list on the contact page
        if pg.path == "/contact":
            lines = [l.strip() for l in txt.split("\n")]
            for j, ln in enumerate(lines):
                if ln != "Dupaco Branch":
                    continue
                for k in range(j + 1, min(j + 4, len(lines))):
                    m = _ADDR_LINE.match(lines[k])
                    if m:
                        feats = ""
                        for kk in range(k + 1, min(k + 4, len(lines))):
                            if "·" in lines[kk] or "ATM" in lines[kk]:
                                feats = lines[kk]
                                break
                        out.append(Branch(page=pg, street=m.group(1).strip(), city=m.group(2).strip(),
                                          state=m.group(3), zip=m.group(4), features=feats))
                        break
    return out
