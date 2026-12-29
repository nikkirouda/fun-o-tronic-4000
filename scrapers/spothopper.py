"""Bars whose sites run on SpotHopper: the events page carries each event's start and end in add-to-calendar tags."""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from .common import TZ, clean, get_soup, log, make_event, to_dt

SOURCE = {"name": "Bar event pages (SpotHopper)", "url": ""}

SITES = [
    {"key": "reddoor", "url": "https://reddoorpvd.com/providence-the-red-door-events", "venue": "The Red Door",
     "city": "Providence", "address": "49 Peck St", "category": None},
    {"key": "royalbobcat", "url": "https://theroyalbobcat.com/providence-west-end-the-royal-bobcat-events",
     "venue": "The Royal Bobcat", "city": "Providence", "address": "422 Atwells Ave", "category": None},
]


def _from_headings(sec, now: datetime | None = None):
    """The page gives a day without a year; take the next time that date comes round."""
    now = now or datetime.now(TZ)
    el = sec.select_one(".event-day") or next((h for h in sec.find_all("h3") if "event-time" not in (h.get("class") or [])), None)
    day = clean(el.get_text()) if el else ""
    hours = sec.select_one(".event-time")
    m = re.search(r"([A-Z][a-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?", day.split(" ", 1)[-1] if day else "")
    t = re.findall(r"\d{1,2}:\d{2}\s*[AP]M", clean(hours.get_text()) if hours else "", re.I)
    if not m or not t:
        return "", ""
    start = None
    for year in (now.year, now.year + 1):
        start = to_dt(f"{m.group(1)} {m.group(2)} {year} {t[0]}")
        if start and start >= now - timedelta(days=1):
            break
    if not start:
        return "", ""
    end = to_dt(f"{start:%Y-%m-%d} {t[1]}") if len(t) > 1 else None
    if end and end <= start:  # "04:00 PM - 02:00 AM" runs past midnight
        end += timedelta(days=1)
    return start, end


def parse(soup, s: dict) -> list[dict]:
    out = []
    for sec in soup.select(".events-holder section"):
        def var(name):
            el = sec.select_one(f"var.{name}")
            return clean(el.get_text()) if el else ""
        title = var("atc_title") or (clean(sec.h2.get_text()) if sec.h2 else "")
        start, end = var("atc_date_start"), var("atc_date_end")
        if title and not start:  # no calendar tags: read "Wednesday December 30th" and "08:00 PM - 10:00 PM"
            start, end = _from_headings(sec)
        if not title or not start:
            continue
        info = sec.select_one(".event-info-text")
        img = sec.select_one("img.event-image")
        ev = make_event(source=f"spot:{s['key']}", title=title, start=start, end=end or None, url=s["url"],
                        image=("https:" + img["src"]) if img and img.get("src", "").startswith("//") else "",
                        venue=s["venue"], address=s["address"], city=s["city"], category=s["category"],
                        description=clean(info.get_text(" ")) if info else var("atc_description"))
        if ev:
            ev["source_name"] = s["venue"]
            ev["source_url"] = s["url"]
            out.append(ev)
    return out


def fetch() -> list[dict]:
    out: list[dict] = []
    for s in SITES:
        try:
            evs = parse(get_soup(s["url"], timeout=40), s)
        except Exception as e:  # noqa: BLE001
            log.info("spot %s: %s", s["key"], str(e)[:100])
            continue
        log.info("spot %s: %d", s["key"], len(evs))
        out.extend(evs)
    return out
