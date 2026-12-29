#!/usr/bin/env python3
"""Run every scraper, merge, dedupe, diff against the last build, write the site data.

    python build.py            # all sources
    python build.py avon ppac  # just these modules (name = scrapers/<name>.py)
    python build.py --list

Outputs (all under site/data/ unless noted):
    events.json   the full upcoming list the app reads
    venues.json   one row per venue with coords and event counts
    changes.json  what's new / newly on sale since the previous build (rolling 21 days)
    meta.json     build time, per-source health
    ../feed.ics   subscribe-able calendar of everything (site/feed.ics)
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import importlib
import json
import logging
import pkgutil
import re
import sys
import traceback
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import scrapers
from scrapers.common import TZ, clean, slugify

ROOT = Path(__file__).parent
SITE = ROOT / "site"
DATA = SITE / "data"
STATE = ROOT / "state"
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger("build")

HORIZON_DAYS = 400
KEEP_PAST_HOURS = 6  # keep tonight's show listed until it is well over


def discover() -> dict[str, object]:
    mods = {}
    for m in pkgutil.iter_modules(scrapers.__path__):
        if m.name.startswith("_") or m.name == "common":
            continue
        mods[m.name] = m.name
    return mods


def run_one(name: str) -> tuple[str, list[dict], str | None]:
    try:
        mod = importlib.import_module(f"scrapers.{name}")
        evs = mod.fetch() or []
        meta = getattr(mod, "SOURCE", {})
        for e in evs:
            e["module"] = name
            e.setdefault("source_name", meta.get("name", name))
            e.setdefault("source_url", meta.get("url", ""))
            if not e.get("venue") and meta.get("venue"):
                e["venue"] = meta["venue"]
            if not e.get("city") and meta.get("city"):
                e["city"] = meta["city"]
            if e.get("lat") is None and meta.get("lat") is not None:
                e["lat"], e["lon"] = meta["lat"], meta["lon"]
            if not e.get("address") and meta.get("address"):
                e["address"] = meta["address"]
        return name, evs, None
    except Exception:  # noqa: BLE001
        return name, [], traceback.format_exc(limit=3)


_norm_rx = re.compile(r"[^a-z0-9]+")


def norm_title(t: str) -> str:
    t = clean(t).lower()
    t = re.sub(r"\b(the|a|an|live|in concert|presents?|tickets?|w/|with|feat\.?|featuring|university|college|men s|women s)\b", " ", t)
    return _norm_rx.sub(" ", t).strip()


RELIGIOUS_RX = re.compile(
    r"\b(mass\b|worship|prayer|praying|sermon|liturgy|liturgical|vespers|evensong|compline|rosary|adoration|"
    r"bible|scripture|gospel study|torah|talmud|shabbat|shabbos|minyan|havdalah|jumu'?ah|iqra|quran|qur'an|"
    r"eucharist|communion service|baptism|confirmation class|catechism|devotional|devotions|fellowship group|"
    r"chaplain|chaplaincy|religious life|interfaith service|church service|sunday service|sabbath|"
    r"meditation and prayer|dharma talk|satsang|puja|kirtan|advent service|lessons and carols|christmas eve service|"
    r"midnight mass|easter service|good friday|holy week|lenten|ash wednesday|yom kippur service|high holidays)\b", re.I)
RELIGIOUS_GROUPS = re.compile(r"chaplain|religious life|campus ministry|hillel services|catholic center|newman", re.I)
CONCERT_RX = re.compile(r"\b(concert|recital|orchestra|choir performs|chorus|symphony|quartet|organ recital|jazz|handel|bach|"
                        r"messiah|nutcracker|tree lighting|carol sing|caroling|holiday market|christmas market|"
                        r"santa|elf|grinch|holiday lights|illuminated|parade|festival|tour|exhibit)\b", re.I)


CANCELED_RX = re.compile(r"^\W*cancell?ed\b|[(\[]\s*cancell?ed\s*[)\]]|[-–—:|]\s*cancell?ed\W*$", re.I)


def is_canceled(e: dict) -> bool:
    """Venues mark a called-off event in its title ("CANCELED: Book Talk…", "CANCELLED – Storytime",
    "Concert (Cancelled)"); those never reach the app or the digest (Captain's word 2026-11-18)."""
    return bool(CANCELED_RX.search(e.get("title", "")))


def is_religious(e: dict) -> bool:
    title = e.get("title", "")
    blob = f"{title} {' '.join(e.get('tags', []))} {(e.get('extra') or {}).get('group', '')} {(e.get('extra') or {}).get('sponsor', '')}"
    if RELIGIOUS_GROUPS.search(f"{(e.get('extra') or {}).get('group', '')} {(e.get('extra') or {}).get('sponsor', '')}"):
        return True
    if RELIGIOUS_RX.search(blob):
        return not CONCERT_RX.search(title)  # "Messiah" / "Lessons and Carols concert" stay; services go
    return False


# Things the Captain will never want (his word 2026-12-29): knitting and its cousins, children's after-school
# and reading programs, and A Christmas Carol. Titles only, so a mention in a blurb drops nothing.
# Grown-up book clubs, films and bands with "kid" in the name stay.
NEVER_RX = re.compile(
    r"\b(knit(?:s|ters?|ting)?|crochet(?:ing|ers?)?|needlework|yarn(?:s|ia)?|fib(?:er|re) ?crafts?|"
    r"(?:a )?christmas carol\b(?! sing)|"
    r"after[- ]?school|story ?(?:time|hour)s?|homework (?:help|club)|(?:summer|kids'?|children['\u2019]?s) reading|"
    r"read(?:ing)? to (?:a |the )?(?:dogs?|cats?)|reading (?:buddies|program)|read more, learn more|wee-one)\b", re.I)
KIDS_PROGRAM_RX = re.compile(r"\b(kids?|children(?:['\u2019]?s)?|toddlers?|teens?|tweens?|youth|baby|babies|playgroup|playtime)\b", re.I)
# The library tags each programme with its audience; anything tagged for the young and not also for adults goes.
YOUNG_TAGS = {"kids", "school age", "teens", "toddlers", "pre-school", "babies/infants"}
ADULT_TAGS = {"adult", "adults"}


def is_unwanted(e: dict) -> bool:
    title, tags = e.get("title", ""), set(e.get("tags", []))
    if NEVER_RX.search(title):
        return True
    if e.get("source") == "tribe:clpvd":
        if tags & ADULT_TAGS:
            return False
        return bool(tags & YOUNG_TAGS or e.get("kids") or KIDS_PROGRAM_RX.search(title)
                    or re.search(r"\bafter[- ]?school\b", e.get("description", ""), re.I))
    return e.get("source") == "ics:riffraff" and bool(re.search(r"\bkids?\b|\bstory ?time\b", title, re.I))


def dedupe(events: list[dict]) -> list[dict]:
    """Same show, same start (±90 min), same venue (or same normalized title) → keep the richest."""
    by_key: dict[tuple, dict] = {}
    for e in events:
        try:
            st = datetime.fromisoformat(e["start"])
        except Exception:  # noqa: BLE001
            continue
        bucket = int(st.timestamp() // (90 * 60))
        tkey = norm_title(e["title"])[:40]
        key = (tkey, bucket)
        prev = by_key.get(key)
        if prev is None:
            by_key[key] = e
            continue
        by_key[key] = merge_pair(prev, e)
    return dedupe_same_room(list(by_key.values()))


def merge_pair(a: dict, b: dict) -> dict:
    """Keep the richer listing (ticket/price info first) and fill its gaps from the other."""
    rich = b if score(b) > score(a) else a
    other = a if rich is b else b
    for k, v in other.items():
        if rich.get(k) in (None, "", [], {}, False) and v not in (None, "", [], {}):
            rich[k] = v
    sources = set(rich.get("also_from") or []) | set(other.get("also_from") or []) | {other["source"]}
    sources.discard(rich["source"])
    rich["also_from"] = sorted(sources)
    return rich


_WORD_STOP = {"vs", "v", "at", "and", "of", "for", "night", "game", "basketball", "hockey", "football", "soccer",
              "lacrosse", "volleyball", "mens", "womens", "men", "women", "s"}


_WORD_ALIAS = {"uconn": "connecticut"}
_WOMEN_RX = re.compile(r"\bwomen", re.I)
_MEN_RX = re.compile(r"\bmen\b|\bmen[’']s\b|\bmens\b", re.I)


def title_words(t: str) -> set[str]:
    words = norm_title(t).replace("women s", " ").replace("men s", " ").split()
    return {_WORD_ALIAS.get(w, w) for w in words if w not in _WORD_STOP and len(w) > 1}


def gender(t: str) -> str:
    return "w" if _WOMEN_RX.search(t) else "m" if _MEN_RX.search(t) else ""


def same_event(a: dict, b: dict, gap_s: float) -> bool:
    """Two listings from different sources of one game or show (see dedupe_same_room)."""
    if b["source"] in {a["source"], *(a.get("also_from") or [])}:
        return False  # a venue never lists the same show twice on purpose: Gamm Studio / Studio Jr, men's / women's squash
    ga, gb = gender(a["title"]), gender(b["title"])
    if ga and gb and ga != gb:
        return False
    game = " vs" in a["title"].lower() and " vs" in b["title"].lower()
    if gap_s > 30 * 60 and not (game and a["start"][:10] == b["start"][:10]):
        return False  # two sources sometimes disagree on a tip-off time; a home game is one a day
    wa, wb = title_words(a["title"]), title_words(b["title"])
    small = min(wa, wb, key=len)
    shared = len(wa & wb)
    return bool(small) and shared >= 2 and shared / len(small) >= 0.6


def dedupe_same_room(events: list[dict]) -> list[dict]:
    """Second pass: the same game or show listed by two sources under different titles
    ("Providence College vs Colorado" / "Providence College Men's Basketball vs Colorado - Federal Hill
    in Friartown"). Same venue, different sources, starts within 30 minutes (a "vs" game: same day), and
    most of the shorter title's words appear in the longer one → one listing."""
    groups: dict[str, list[tuple[datetime, dict]]] = {}
    out: list[dict] = []
    for e in events:
        v = _norm_rx.sub(" ", (e.get("venue") or "").lower()).strip()
        try:
            st = datetime.fromisoformat(e["start"])
        except Exception:  # noqa: BLE001
            out.append(e)
            continue
        if not v or e.get("all_day"):
            out.append(e)
            continue
        groups.setdefault(v, []).append((st, e))
    for items in groups.values():
        items.sort(key=lambda x: x[0])
        kept: list[tuple[datetime, dict]] = []
        for st, e in items:
            merged = False
            for i in range(len(kept) - 1, -1, -1):
                kst, k = kept[i]
                gap = (st - kst).total_seconds()
                if gap > 18 * 3600:
                    break
                if same_event(k, e, gap):
                    kept[i] = (kst, merge_pair(k, e))
                    merged = True
                    break
            if not merged:
                kept.append((st, e))
        out.extend(e for _, e in kept)
    return out


def score(e: dict) -> int:
    return sum([
        bool(e.get("ticket_url")) * 3, e.get("price_min") is not None, bool(e.get("image")),
        len(e.get("description", "")) > 80, bool(e.get("on_sale")), bool(e.get("lat")),
    ])


def load_json(p: Path, default):
    try:
        return json.loads(p.read_text())
    except Exception:  # noqa: BLE001
        return default


def write_ics(events: list[dict], path: Path) -> None:
    from icalendar import Calendar, Event as VEvent
    cal = Calendar()
    cal.add("prodid", "-//Fun-o-tronic 4000//EN")
    cal.add("version", "2.0")
    cal.add("x-wr-calname", "Fun-o-tronic 4000 — RI events")
    cal.add("x-wr-timezone", "America/New_York")
    for e in events:
        try:
            v = VEvent()
            v.add("uid", f"{e['id']}@funotronic")
            v.add("summary", e["title"])
            st = datetime.fromisoformat(e["start"])
            if e.get("all_day"):
                v.add("dtstart", st.date())
            else:
                v.add("dtstart", st)
                if e.get("end"):
                    v.add("dtend", datetime.fromisoformat(e["end"]))
            loc = ", ".join(x for x in (e.get("venue"), e.get("address") or e.get("city")) if x)
            if loc:
                v.add("location", loc)
            desc = e.get("summary", "")
            if e.get("price_text"):
                desc += f"\n{e['price_text']}"
            if e.get("ticket_url") or e.get("url"):
                desc += f"\n{e.get('ticket_url') or e.get('url')}"
            v.add("description", desc.strip())
            if e.get("url"):
                v.add("url", e["url"])
            cal.add_component(v)
        except Exception as ex:  # noqa: BLE001
            log.debug("ics skip %s: %s", e.get("id"), ex)
    path.write_bytes(cal.to_ical())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("only", nargs="*")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args()

    mods = discover()
    if args.list:
        print("\n".join(sorted(mods)))
        return 0
    names = args.only or sorted(mods)
    unknown = [n for n in names if n not in mods]
    if unknown:
        print("unknown scrapers:", unknown, file=sys.stderr)
        return 2

    DATA.mkdir(parents=True, exist_ok=True)
    STATE.mkdir(exist_ok=True)
    now = datetime.now(TZ)
    prev_events = {e["id"]: e for e in load_json(DATA / "events.json", {"events": []}).get("events", [])}
    prev_meta = load_json(DATA / "meta.json", {})
    prev_sources = prev_meta.get("sources", {})

    all_events: list[dict] = []
    health: dict[str, dict] = {}
    with cf.ThreadPoolExecutor(max_workers=args.workers) as pool:
        for name, evs, err in pool.map(run_one, names):
            if err:
                log.error("%s FAILED\n%s", name, err)
                # keep last good copy of this source so a blip doesn't blank it out
                carried = [e for e in prev_events.values() if e.get("module") == name]
                health[name] = {"ok": False, "count": len(carried), "error": err.strip().splitlines()[-1][:300],
                                "last_ok": prev_sources.get(name, {}).get("last_ok")}
                all_events.extend(carried)
            else:
                log.info("%s: %d events", name, len(evs))
                health[name] = {"ok": True, "count": len(evs), "last_ok": now.isoformat(timespec="minutes")}
                all_events.extend(evs)
    # sources not run this time keep their previous events
    if args.only:
        for e in prev_events.values():
            if e.get("module") not in names:
                all_events.append(e)
        for k, v in prev_sources.items():
            health.setdefault(k, v)

    # window
    lo = now - timedelta(hours=KEEP_PAST_HOURS)
    hi = now + timedelta(days=HORIZON_DAYS)
    kept = []
    for e in all_events:
        try:
            st = datetime.fromisoformat(e["start"])
            en = datetime.fromisoformat(e["end"]) if e.get("end") else None
        except Exception:  # noqa: BLE001
            continue
        if (en or st) >= lo and st <= hi:
            kept.append(e)
    # Captain's word 2026-11-08: nothing religious — services, worship, prayer, scripture study, chaplaincy —
    # ever. Concerts and secular holiday fun that merely happen in a church are not religious.
    before = len(kept)
    kept = [e for e in kept if not is_religious(e)]
    kept = [e for e in kept if not is_canceled(e)]
    log.info("dropped %d religious listings", before - len(kept))
    before = len(kept)
    unwanted_ids = {e["id"] for e in kept if is_unwanted(e)}
    kept = [e for e in kept if e["id"] not in unwanted_ids]
    log.info("dropped %d never-wanted listings", before - len(kept))
    events = dedupe(kept)
    import math
    def miles(lat, lon):
        p1, p2 = math.radians(41.8268), math.radians(lat)
        dp, dl = math.radians(lat - 41.8268), math.radians(lon + 71.4025)
        a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
        return 2 * 3958.8 * math.asin(math.sqrt(a))
    for e in events:  # drop coordinates outside southern New England (bad geocodes, swapped lat/lon); flag the far ones
        try:
            if e.get("lat") is not None and not (41.0 <= float(e["lat"]) <= 42.9 and -72.6 <= float(e["lon"]) <= -70.0):
                e["lat"] = e["lon"] = None
        except (TypeError, ValueError):
            e["lat"] = e["lon"] = None
        if e.get("lat") is not None:
            e["miles"] = round(miles(float(e["lat"]), float(e["lon"])), 1)
            e["far"] = e["miles"] > 35
        else:
            e.setdefault("far", bool(re.search(r"\b(Mass\.|Conn\.|, MA\b|, CT\b|Boston|Worcester|New Haven|Hartford|Mansfield|Uncasville|New Bedford|Fall River)", e.get("city", "") + " " + e.get("address", ""))))
    events.sort(key=lambda e: (e["start"], e["title"].lower()))

    # first-seen / on-sale tracking, persisted in state/
    seen = load_json(STATE / "seen.json", {})
    changes = load_json(DATA / "changes.json", {"items": []})
    new_items = []
    for e in events:
        rec = seen.get(e["id"])
        if rec is None:
            seen[e["id"]] = {"first_seen": now.isoformat(timespec="minutes"), "ticket": bool(e.get("ticket_url")),
                             "on_sale": e.get("on_sale")}
            if (e.get("extra") or {}).get("standing"):  # a weekly night is new once, the day it was added, not every week
                seen[e["id"]]["first_seen"] = f"{e['extra']['added']}T00:00-05:00"
            e["first_seen"] = seen[e["id"]]["first_seen"]
            if prev_events and (not (e.get("extra") or {}).get("standing") or e["first_seen"][:10] == now.date().isoformat()):  # don't flood on the very first build
                new_items.append({"kind": "new", "at": e["first_seen"], "id": e["id"], "title": e["title"],
                                  "start": e["start"], "venue": e.get("venue", ""), "category": e["category"]})
        else:
            e["first_seen"] = rec.get("first_seen")
            if e.get("ticket_url") and not rec.get("ticket"):
                rec["ticket"] = True
                new_items.append({"kind": "on_sale", "at": now.isoformat(timespec="minutes"), "id": e["id"],
                                  "title": e["title"], "start": e["start"], "venue": e.get("venue", ""),
                                  "category": e["category"]})
            if e.get("on_sale") and e.get("on_sale") != rec.get("on_sale"):
                rec["on_sale"] = e["on_sale"]
    # prune seen to ids still in window + 60 days grace
    cutoff = (now - timedelta(days=60)).isoformat()
    seen = {k: v for k, v in seen.items() if v.get("first_seen", "") >= cutoff or k in {e["id"] for e in events}}
    (STATE / "seen.json").write_text(json.dumps(seen, indent=0, sort_keys=True))
    keep_after = (now - timedelta(days=21)).isoformat(timespec="minutes")
    try:  # watch-list status changes (written by scrapers/onsale_watch.py)
        for w in load_json(DATA / "watch.json", {}).get("items", []):
            if w.get("changed") and w["changed"][:16] == now.isoformat(timespec="minutes")[:16]:
                new_items.append({"kind": "watch", "at": w["changed"], "id": f"watch:{w['key']}", "title": w["title"], "start": w.get("on_sale") or "",
                                  "venue": w.get("venue", ""), "category": w.get("category", "festival"), "status": w["status"], "prev": w.get("prev_status"),
                                  "evidence": w.get("evidence", ""), "url": w.get("url")})
    except Exception as ex:  # noqa: BLE001
        log.debug("watch changes: %s", ex)
    changes["items"] = [c for c in changes["items"] if c["at"] >= keep_after and c["id"] not in unwanted_ids and not NEVER_RX.search(c.get("title", ""))] + new_items
    changes["generated"] = now.isoformat(timespec="minutes")
    (DATA / "changes.json").write_text(json.dumps(changes, ensure_ascii=False))

    # venues
    venues: dict[str, dict] = {}
    for e in events:
        if not e.get("venue"):
            continue
        k = slugify(e["venue"])
        v = venues.setdefault(k, {"id": k, "name": e["venue"], "city": e.get("city", ""), "address": e.get("address", ""),
                                  "lat": e.get("lat"), "lon": e.get("lon"), "count": 0, "categories": Counter()})
        v["count"] += 1
        v["categories"][e["category"]] += 1
        if v["lat"] is None and e.get("lat") is not None:
            v["lat"], v["lon"] = e["lat"], e["lon"]
        if not v["city"] and e.get("city"):
            v["city"] = e["city"]
        e["venue_id"] = k
    for v in venues.values():
        v["categories"] = dict(v["categories"].most_common())
    (DATA / "venues.json").write_text(json.dumps(sorted(venues.values(), key=lambda v: -v["count"]), ensure_ascii=False))

    (DATA / "events.json").write_text(json.dumps({"generated": now.isoformat(timespec="minutes"),
                                                   "count": len(events), "events": events}, ensure_ascii=False))
    cats = Counter(e["category"] for e in events)
    meta = {"generated": now.isoformat(timespec="minutes"), "count": len(events), "sources": health,
            "categories": dict(cats.most_common()), "cities": dict(Counter(e.get("city", "") for e in events).most_common(30))}
    (DATA / "meta.json").write_text(json.dumps(meta, indent=1, ensure_ascii=False))
    write_ics(events, SITE / "feed.ics")

    bad = [k for k, v in health.items() if not v["ok"]]
    log.info("TOTAL %d events from %d sources (%d failed: %s)", len(events), len(health), len(bad), ", ".join(bad))
    return 0


if __name__ == "__main__":
    sys.exit(main())
