"""The Parlour (1119 North Main St): the home page lists dated shows and its standing weekly nights
("Every TUE 7 PM"). Dated shows take their time from the show's own page; weekly nights are laid out
for the next eight weeks, as the venue's page says they happen every week."""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from .common import TZ, clean, get_soup, log, make_event, to_dt

SOURCE = {"name": "The Parlour", "url": "https://theparlourri.com", "venue": "The Parlour", "city": "Providence",
          "address": "1119 North Main St"}
BASE = "https://theparlourri.com/"
WEEKS_AHEAD = 8
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
EVERY_RX = re.compile(r"every\b.*?\b(mon|tue|wed|thu|fri|sat|sun)[a-z]*\s+(\d{1,2}(?::\d{2})?\s*[ap]m)", re.I)
WHEN_RX = re.compile(r"day\s+([A-Z][a-z]{2})[a-z]*\.?\s+(\d{1,2}),\s+(20\d{2})\s*@\s*(\d{1,2}(?::\d{2})?\s*[ap]m)", re.I)


def _price(btn: str) -> dict:
    if re.search(r"no cover|free", btn, re.I):
        return {"is_free": True, "price_text": "No cover"}
    if re.fullmatch(r"\d+(\.\d{2})?", btn):
        return {"price_text": f"${btn}"}
    return {}


def _titled(t: str) -> str:
    """The page shouts its titles; set them in ordinary capitals."""
    if not t.isupper():
        return t
    keep = {"NYE", "DJ", "RI", "PVD"}
    def word(w: str) -> str:
        return w if w in keep else w.lower() if any(c.isdigit() for c in w) else w.capitalize()
    return re.sub(r"[^\s/]+", lambda m: word(m.group(0)), t)


def fetch(now: datetime | None = None) -> list[dict]:
    now = now or datetime.now(TZ)
    out: list[dict] = []
    for li in get_soup(BASE, timeout=40).select("li.group"):
        when, head = li.select_one(".tour-date"), li.select_one(".main-head a")
        if not when or not head:
            continue
        title, url = _titled(clean(head.get_text(" "))), head.get("href") or BASE
        btn = li.select_one(".action-btn")
        price = _price(clean(btn.get_text()) if btn else "")
        img = li.select_one(".tour-thumb a")
        common = dict(source="parlour", title=title, url=url, category="music", image=img.get("href", "") if img else "", **price)
        text = clean(when.get_text(" "))
        m = EVERY_RX.search(text)
        if m:  # a standing weekly night
            t = to_dt(f"{now:%Y-%m-%d} {m.group(2)}")
            d = now.date() + timedelta(days=(DAYS.index(m.group(1).lower()) - now.weekday()) % 7)
            for _ in range(WEEKS_AHEAD):
                ev = make_event(start=datetime(d.year, d.month, d.day, t.hour, t.minute, tzinfo=TZ), tags=["weekly"],
                                summary=f"Every {d:%A} at The Parlour.", **common)
                if ev:
                    out.append(ev)
                d += timedelta(days=7)
            continue
        try:  # a dated show: the list has no year or hour, the show's page has both
            page = clean(get_soup(url, timeout=40).select_one("article").get_text(" "))
            w = WHEN_RX.search(page)
            start = to_dt(f"{w.group(1)} {w.group(2)} {w.group(3)} {w.group(4)}") if w else None
        except Exception as e:  # noqa: BLE001
            log.info("parlour %s: %s", url, str(e)[:80])
            start, page = None, ""
        if not start:
            continue
        ev = make_event(start=start, description=page[:1500], **common)
        if ev:
            out.append(ev)
    log.info("parlour: %d", len(out))
    return out
