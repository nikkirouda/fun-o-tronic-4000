"""Standing weekly nights (standing.json): trivia, open mics and the like at places with no readable calendar.

The list is kept by hand from each venue's own page. This module reads no website; it only turns each entry
into dated events for the next eight weeks, and never past 90 days after the entry was last checked.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path

from .common import TZ, log, make_event

SOURCE = {"name": "Standing weekly nights (kept by hand)", "url": ""}
ROOT = Path(__file__).resolve().parent.parent
WEEKS_AHEAD = 8
STALE_DAYS = 90
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _at(d: date, hhmm: str) -> datetime:
    h, m = (int(x) for x in hhmm.split(":"))
    return datetime(d.year, d.month, d.day, h, m, tzinfo=TZ)


def occurrences(it: dict, today: date) -> list[date]:
    """Dates this entry falls on, from today (or `from`) through the nearer of eight weeks out, `until`, and checked + 90 days."""
    last = min(today + timedelta(weeks=WEEKS_AHEAD), date.fromisoformat(it["checked"]) + timedelta(days=STALE_DAYS))
    if it.get("until"):
        last = min(last, date.fromisoformat(it["until"]))
    if it.get("from"):
        today = max(today, date.fromisoformat(it["from"]))
    d = today + timedelta(days=(DAYS.index(it["weekday"].lower()[:3]) - today.weekday()) % 7)
    skip = set(it.get("skip", []))
    out = []
    while d <= last:
        if d.isoformat() not in skip:
            out.append(d)
        d += timedelta(days=7)
    return out


def fetch(today: date | None = None) -> list[dict]:
    today = today or datetime.now(TZ).date()
    out: list[dict] = []
    for it in json.loads((ROOT / "standing.json").read_text())["items"]:
        try:
            days = occurrences(it, today)
            checked = date.fromisoformat(it["checked"])
            for d in days:
                ev = make_event(
                    source=f"standing:{it['key']}", title=it["title"], start=_at(d, it["start"]),
                    end=_at(d, it["end"]) if it.get("end") else None, url=it["url"], venue=it["venue"],
                    address=it.get("address", ""), city=it.get("city", ""), lat=it.get("lat"), lon=it.get("lon"),
                    category=it.get("category"), tags=it.get("tags", []), price_text=it.get("price_text", ""),
                    is_free=it.get("is_free"), kids=False,
                    summary=f"Every {d.strftime('%A')}. A standing night, listed by hand from the venue's page and last "
                            f"checked {checked.strftime('%b')} {checked.day}, {checked.year}. Check with the venue before you go.",
                    description=it.get("note", ""), extra={"standing": True, "added": it["added"], "checked": it["checked"]})
                if ev:
                    ev["source_name"] = it["venue"]
                    ev["source_url"] = it["url"]
                    out.append(ev)
            log.info("standing %s: %d", it["key"], len(days))
        except Exception as e:  # noqa: BLE001  one bad entry must not drop the others
            log.info("standing %s: skipped (%s)", it.get("key"), str(e)[:100])
    return out
