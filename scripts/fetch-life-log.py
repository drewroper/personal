#!/usr/bin/env python3
"""
Fetch life-log entries for drewroper.com — Letterboxd diary + Discogs
collection. Run by the .github/workflows/life-log.yml cron.

Merges into data/life-log.json, de-duped by source-specific id, sorted
newest-first. Letterboxd RSS is a rolling window (last ~50), so its
entries are merged into history. Discogs returns the full collection
paginated, so it gets a full refresh whenever its fetch succeeds.

Stdlib only — no pip install at runtime.
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from html import unescape
from html.parser import HTMLParser
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
OUT  = ROOT / "data" / "life-log.json"
SK_DIR = ROOT / "data" / "raw-songkick"

LB_USER = "drewroper"
DC_USER = "drewroper"
STRAVA_TOKEN_URL = "https://www.strava.com/api/v3/oauth/token"
STRAVA_ACTIVITIES_URL = "https://www.strava.com/api/v3/athlete/activities"

UA = "drewroper-life-log/1.0 (+https://drewroper.com)"

# Entries pulled in by a source's full-refresh that Drew has flagged
# as "not actually me" (e.g. Songkick auto-attended a show he wasn't
# at). Re-add their ids here so they stay filtered every refresh.
SKIP_IDS = {
    "songkick-42573853",  # Hotline TNT, 2025-09-24 — not attended
}

# Records that sat a while before they went into Discogs. The log shows
# the day each one arrived instead of the day it was added. Keyed by
# (artist, title); case, spaces and punctuation are ignored.
VINYL_DATES = {
    ("DIIV", "ZIRP!"):                          "2026-10-31",
    ("Finch", "Say Hello To Sunshine"):         "2026-11-01",
    ("Westside Cowboy", "It Goes On"):          "2026-12-15",
    ("Wild Pink", "Still Coming Down"):         "2026-12-17",
    ("Denzel Curry", "Strictly 4 The Scythe"):  "2026-12-29",
}


def fetch_bytes(url: str, headers=None) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


# ----- Letterboxd ---------------------------------------------------

LB_NS = "{https://letterboxd.com}"


def rating_stars(value):
    """0.5–5.0 numeric → ★ glyph string, or None."""
    if value is None:
        return None
    full = int(value)
    half = (value - full) >= 0.5
    return "★" * full + ("½" if half else "") or None


def fetch_letterboxd():
    raw = fetch_bytes(f"https://letterboxd.com/{LB_USER}/rss/")
    root = ET.fromstring(raw)
    out = []
    for item in root.iter("item"):
        guid  = (item.findtext("guid")          or "").strip()
        date  = (item.findtext(LB_NS + "watchedDate") or "").strip()
        title = (item.findtext(LB_NS + "filmTitle")   or "").strip()
        year  = (item.findtext(LB_NS + "filmYear")    or "").strip()
        rewatch = (item.findtext(LB_NS + "rewatch") or "").strip() == "Yes"
        url   = (item.findtext("link") or "").strip()
        try:
            rating = float(item.findtext(LB_NS + "memberRating") or "")
        except ValueError:
            rating = None
        if not (guid and title and date):
            continue
        out.append({
            "source":  "letterboxd",
            "id":      guid,
            "date":    date,                 # YYYY-MM-DD
            "title":   title,
            "year":    year,
            "rating":  rating_stars(rating),
            "rewatch": rewatch,
            "url":     url,
        })
    return out


# ----- Discogs ------------------------------------------------------

def _plain(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def vinyl_date(artist: str, title: str, date_added: str) -> str:
    """The day a record arrived, where VINYL_DATES has one for it and
    it is earlier than the day it was added; otherwise date_added."""
    for (a, t), day in VINYL_DATES.items():
        if _plain(t) == _plain(title) and _plain(a) in _plain(artist):
            return min(day, date_added)
    return date_added


def fetch_discogs():
    # Discogs turns away requests without a login (HTTP 401), so send
    # a personal access token from the DISCOGS_TOKEN secret.
    token = os.environ.get("DISCOGS_TOKEN", "").strip()
    auth  = {"Authorization": f"Discogs token={token}"} if token else None
    out = []
    url = (f"https://api.discogs.com/users/{DC_USER}/collection/folders/0/releases"
           f"?per_page=100&sort=added&sort_order=desc")
    while url:
        if not url.startswith("https://api.discogs.com/"):
            break   # never send the token anywhere else
        data = json.loads(fetch_bytes(url, auth))
        for rel in data.get("releases", []):
            bi      = rel.get("basic_information", {}) or {}
            artists = bi.get("artists") or []
            artist  = " & ".join(a.get("name", "") for a in artists) or "Various"
            # Strip Discogs' "(2)" disambiguation suffix.
            artist  = re.sub(r"\s*\(\d+\)\s*$", "", artist)
            iid = rel.get("instance_id") or rel.get("id")
            date_added = (rel.get("date_added") or "")[:10]
            if not (iid and bi.get("title") and date_added):
                continue
            out.append({
                "source":  "discogs",
                "id":      f"discogs-{iid}",
                "date":    vinyl_date(artist, bi.get("title", ""), date_added),
                "title":   bi.get("title", ""),
                "artist":  artist,
                "year":    str(bi.get("year") or ""),
                "url":     f"https://www.discogs.com/release/{rel.get('id', '')}",
            })
        url = (data.get("pagination", {}).get("urls", {}) or {}).get("next")
        time.sleep(1)   # stay well under Discogs' per-minute cap
    return out


# ----- Strava -------------------------------------------------------
#
# OAuth refresh-token flow: the workflow holds STRAVA_CLIENT_ID,
# STRAVA_CLIENT_SECRET, STRAVA_REFRESH_TOKEN as repo secrets. Each
# run, we trade the refresh token for a fresh access token (Strava
# rotates the refresh token too, so the new one would need to be
# written back — for now we accept that the workflow may need a
# manual refresh-token rotation if Strava ever invalidates it).
# Gracefully no-ops if any secret is missing, so the workflow won't
# break before the secrets are wired.

def _meters_to_miles(m):
    return (m or 0) * 0.000621371


def _fmt_duration(seconds):
    seconds = int(seconds or 0)
    h, rem = divmod(seconds, 3600)
    m, _ = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}m"
    return f"{m} min"


def _strava_verb(activity_type):
    # Strava `type` values: Run, Ride, Walk, Hike, Swim, VirtualRide,
    # WeightTraining, Yoga, etc. Map to friendly verbs; unknown types
    # fall through as the original lowercased word.
    verbs = {
        "Run": "run", "TrailRun": "trail run", "VirtualRun": "virtual run",
        "Ride": "ride", "MountainBikeRide": "MTB", "VirtualRide": "virtual ride",
        "GravelRide": "gravel ride", "EBikeRide": "e-bike ride",
        "Walk": "walk", "Hike": "hike", "Swim": "swim",
        "WeightTraining": "lift", "Workout": "workout",
        "Yoga": "yoga",  "Crossfit": "crossfit", "Rowing": "row",
        "AlpineSki": "ski", "BackcountrySki": "ski tour", "NordicSki": "nordic ski",
        "Snowboard": "snowboard",
    }
    return verbs.get(activity_type, (activity_type or "activity").lower())


def _strava_access_token():
    cid = os.environ.get("STRAVA_CLIENT_ID")
    sec = os.environ.get("STRAVA_CLIENT_SECRET")
    rt  = os.environ.get("STRAVA_REFRESH_TOKEN")
    if not (cid and sec and rt):
        return None
    body = urllib.parse.urlencode({
        "client_id": cid,
        "client_secret": sec,
        "grant_type": "refresh_token",
        "refresh_token": rt,
    }).encode()
    req = urllib.request.Request(STRAVA_TOKEN_URL, data=body, method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        tok = json.loads(r.read())
    return tok.get("access_token")


def fetch_strava():
    access = _strava_access_token()
    if not access:
        return []
    out = []
    page = 1
    while True:
        url = f"{STRAVA_ACTIVITIES_URL}?per_page=100&page={page}"
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {access}",
            "User-Agent": UA,
        })
        with urllib.request.urlopen(req, timeout=30) as r:
            batch = json.loads(r.read())
        if not batch:
            break
        for a in batch:
            aid   = a.get("id")
            date  = (a.get("start_date_local") or a.get("start_date") or "")[:10]
            name  = (a.get("name") or "").strip()
            atype = a.get("type") or a.get("sport_type") or ""
            dist  = _meters_to_miles(a.get("distance"))
            secs  = a.get("moving_time") or 0
            if not (aid and date):
                continue
            bits = []
            if dist >= 0.1:
                bits.append(f"{dist:.1f} mi")
            if secs:
                bits.append(_fmt_duration(secs))
            verb = _strava_verb(atype)
            desc = (", ".join(bits) + f" {verb}").strip() if bits else verb
            out.append({
                "source": "strava",
                "id":     f"strava-{aid}",
                "date":   date,
                "title":  name or verb,
                "description": desc,
                "url":    f"https://www.strava.com/activities/{aid}",
            })
        if len(batch) < 100:
            break
        page += 1
        time.sleep(1)
    return out


# ----- Songkick (parsed from locally-saved HTML) --------------------
#
# Songkick blocks data-center IPs (every GitHub runner) so we can't
# scrape from the Action. Workflow: Drew saves gigography pages into
# data/raw-songkick/*.html and commits them; this parser walks the
# directory and pulls events out.

MONTHS_FULL = {
    'january': 1, 'february': 2, 'march': 3, 'april': 4, 'may': 5, 'june': 6,
    'july': 7, 'august': 8, 'september': 9, 'october': 10, 'november': 11, 'december': 12,
}


def _strip_tags(s):
    # Tags → space (so adjacent words don't fuse), collapse whitespace,
    # then close up the " ," / " ." artifacts produced when a tag sat
    # right before punctuation in the source HTML, and decode entities
    # like &#39; → '.
    s = re.sub(r'<[^>]+>', ' ', s or '')
    s = unescape(s)
    s = re.sub(r'\s+', ' ', s).strip()
    s = re.sub(r'\s+([,.;:])', r'\1', s)
    return s


# Trailing-parenthetical disambiguators on artist names that Songkick
# inherits from MusicBrainz (e.g. "Automatic (band)", "Speed (AUS)",
# "The Smile (UK)"). Stripped entirely — they're never part of the
# brand a real fan would recognise.
DISAMBIG_RE = re.compile(
    r'\s*\(('
    r'band|group|the band|duo|trio|quartet|quintet|sextet|septet|'
    r'rapper|singer|producer|DJ|musician|artist|composer|orchestra|'
    r'[A-Z]{2,4}|'   # country codes — UK, US, USA, AUS, NZ, …
    r'\d+'           # numeric disambiguators — (2), (3), …
    r')\)\s*$',
    re.I,
)

def _strip_disambig(name):
    prev = None
    while name != prev:
        prev = name
        name = DISAMBIG_RE.sub('', name).strip()
    return name


# Anything matching this in the headliner string is treated as a
# festival — we surface only the festival name and skip listing every
# band on the bill. Drew's examples: Revolution Oktoberfest 2017,
# 312 Block Party 2017, Riot Fest Chicago 2016, Telluride Bluegrass
# Festival 2016.
FESTIVAL_RE = re.compile(
    r'\b('
    # Generic words found in festival names.
    r'festival|fest|oktoberfest|block\s*party|bluegrass|jamboree|carnival|rendezvous|'
    # Big-name festivals that don't carry "festival" in the brand.
    r'lollapalooza|coachella|bonnaroo|sxsw|south\s+by\s+southwest|'
    r'austin\s+city\s+limits|outside\s+lands|stagecoach|firefly|glastonbury|hangout|'
    r'governors\s+ball|warped\s+tour|wakarusa|electric\s+forest'
    r')\b',
    re.I,
)

def _looks_like_festival(s):
    """True if the headliner string reads like a festival name. We
    require an actual festival keyword — a trailing 4-digit year alone
    isn't enough (it false-positives on band names like Death from
    Above 1979)."""
    return bool(s and FESTIVAL_RE.search(s))


def _join_acts_oxford(parts):
    """Render a list of bands with proper Oxford-comma punctuation.
    De-duplicates (case-insensitive) while preserving first-seen order
    — Songkick sometimes lists the same support twice."""
    parts = [p for p in (p.strip() for p in parts) if p]
    seen, deduped = set(), []
    for p in parts:
        k = p.lower()
        if k not in seen:
            seen.add(k)
            deduped.append(p)
    parts = deduped
    if not parts: return ''
    if len(parts) == 1: return parts[0]
    if len(parts) == 2: return f"{parts[0]} and {parts[1]}"
    return ", ".join(parts[:-1]) + f", and {parts[-1]}"


def _normalize_lineup(artists_text):
    """Take a flat string of acts (potentially mixing commas and 'and')
    and re-emit it with disambiguators stripped + Oxford commas.

    Splits on the longest separator first ("X, and Y" is ONE split
    point, not two) to avoid the empty-band-named-"and" trap. """
    parts = re.split(r'\s*,\s*and\s+|\s*,\s*|\s+and\s+', artists_text)
    parts = [_strip_disambig(p) for p in parts if p and p.strip()]
    return _join_acts_oxford(parts)


def parse_songkick_event(chunk):
    """Extract one Songkick event from a <li title="..."> block.

    Real-world structure (from drewroper's gigography pages, June 2026):

        <li title="Thursday 11 June 2026">
          <time datetime="2026-06-11T17:30:00-0600"></time>
          <a href="/concerts/43023656-metric-at-fillmore-auditorium" class="thumb">…</a>
          <p class="artists summary">
            <a href="/concerts/…"><span><strong>Metric, Broken Social Scene, and Stars</strong></span></a>
          </p>
          <p class="location">
            <span class="venue-name"><a>Fillmore Auditorium</a></span>,
            <span>
              <span>Denver, CO, US </span>
              <span class="street-address">…</span>
            </span>
          </p>
          …
        </li>
    """
    # ISO date — first <time datetime="…"> attribute in the chunk.
    m = re.search(r'<time[^>]*datetime="(\d{4}-\d{2}-\d{2})', chunk)
    date = m.group(1) if m else None

    # Event URL + numeric id (the first /concerts/<id>-slug link).
    m = re.search(r'href="(/concerts/(\d+)-[^"]+)"', chunk)
    href, event_id = (m.group(1), m.group(2)) if m else ('', '')
    url = f"https://www.songkick.com{href}" if href else ''

    # Artists: contents of <p class="artists summary">.
    # Songkick wraps the HEADLINER in <strong> and dumps supporting acts
    # as plain trailing text. We branch:
    #   - If the headliner looks festival-y, surface ONLY the festival
    #     name (skip listing every band on the bill).
    #   - Otherwise merge headliner + supports, strip disambiguators,
    #     and rejoin with Oxford-comma punctuation.
    m = re.search(r'<p[^>]*class="artists\s+summary"[^>]*>(.*?)</p>', chunk, re.S)
    artists_html = m.group(1) if m else ''
    m_strong = re.search(r'<strong[^>]*>(.*?)</strong>', artists_html, re.S)
    headliner = _strip_tags(m_strong.group(1)) if m_strong else ''

    if _looks_like_festival(headliner):
        artist = _strip_disambig(headliner)
    else:
        # Insert ", " at the </strong> boundary so headliner + supports
        # become one comma-separated list, then normalise to Oxford.
        merged_html = re.sub(r'</strong>(\s*)(?=\S)', r'</strong>, ', artists_html)
        merged = _strip_tags(merged_html)
        merged = re.sub(r'\s*,\s*$', '', merged)
        artist = _normalize_lineup(merged)

    # Venue.
    m = re.search(r'<span[^>]*class="venue-name"[^>]*>(.*?)</span>', chunk, re.S)
    venue = _strip_tags(m.group(1) if m else '')

    # City — the bare <span>City, ST, CC </span> inside .location,
    # explicitly NOT the street-address span. The .location block
    # contains: venue-name span, comma text, outer <span> wrapping a
    # city <span> followed by a street-address <span>. We grab the
    # first <span> child of that outer wrapper that doesn't carry
    # class="street-address".
    city = ''
    loc = re.search(r'<p[^>]*class="location"[^>]*>(.*?)</p>', chunk, re.S)
    if loc:
        # find spans without a class attribute (or with no street-address class)
        for m2 in re.finditer(r'<span(\s+[^>]*)?>(.*?)</span>', loc.group(1), re.S):
            attrs = m2.group(1) or ''
            if 'street-address' in attrs or 'venue-name' in attrs:
                continue
            text = _strip_tags(m2.group(2))
            # Heuristic: a city line looks like "City, ST, CC".
            if ',' in text and len(text) < 80 and 'venue' not in text.lower():
                city = text
                break

    if not (artist and date):
        return None

    return {
        "source": "songkick",
        "id":     f"songkick-{event_id or href or artist + date}",
        "date":   date,
        "title":  artist,
        "venue":  venue,
        "city":   city,
        "url":    url,
    }


def parse_songkick_local():
    """Walk data/raw-songkick/*.html and return every parsed event."""
    out = []
    if not SK_DIR.is_dir():
        return out
    # Each event is a <li title="…">…</li> inside <ul class="event-listings">.
    # The date headings inside the same <ul> use <li class="with-date">,
    # which we skip because they don't carry a title attribute.
    listing_block_re = re.compile(r'<ul\s+class="event-listings\s*">(.*?)</ul>', re.S)
    event_li_re      = re.compile(r'<li\s+title="[^"]+">.*?</li>\s*(?=<li|</ul)', re.S)

    for path in sorted(SK_DIR.glob('*.html')):
        try:
            html = path.read_text(encoding='utf-8', errors='replace')
        except OSError:
            continue
        n_block = n_event = 0
        for block in listing_block_re.findall(html):
            n_block += 1
            for chunk in event_li_re.findall(block):
                ev = parse_songkick_event(chunk)
                if ev:
                    out.append(ev)
                    n_event += 1
        print(f"  songkick: {path.name} → {n_event} events from {n_block} list block(s)", file=sys.stderr)
    return out


# ----- main ---------------------------------------------------------

def main():
    OUT.parent.mkdir(parents=True, exist_ok=True)
    try:
        existing = json.loads(OUT.read_text())
        if not isinstance(existing, list):
            existing = []
    except (FileNotFoundError, json.JSONDecodeError):
        existing = []

    by_id = {e.get("id"): e for e in existing if e.get("id")}

    # Letterboxd — merge into history (RSS is a rolling window).
    try:
        for e in fetch_letterboxd():
            by_id[e["id"]] = e
    except Exception as ex:
        print(f"WARN: Letterboxd fetch failed: {ex}", file=sys.stderr)

    # Discogs — full refresh (collection is paginated + complete).
    try:
        fresh = fetch_discogs()
        by_id = {k: v for k, v in by_id.items() if not k.startswith("discogs-")}
        for e in fresh:
            by_id[e["id"]] = e
    except Exception as ex:
        print(f"WARN: Discogs fetch failed: {ex}", file=sys.stderr)

    # Songkick — full refresh from locally-committed HTML pages. If
    # no pages are present, leaves any existing Songkick entries
    # alone (so a missing data/raw-songkick/ never wipes history).
    # Only wipes ids that look like the parser's numeric ones
    # ("songkick-43023656") so manual additions (e.g.
    # "songkick-manual-…") survive every refresh.
    try:
        fresh = parse_songkick_local()
        if fresh:
            by_id = {k: v for k, v in by_id.items()
                     if not (k.startswith("songkick-") and k[len("songkick-"):].isdigit())}
            for e in fresh:
                by_id[e["id"]] = e
    except Exception as ex:
        print(f"WARN: Songkick parse failed: {ex}", file=sys.stderr)

    # GitHub entries are hand-kept milestones (launches, not daily
    # commit counts), so nothing here touches "github-" ids.

    # Strava — full refresh via OAuth refresh token. No-ops if the
    # secrets aren't set, so the workflow stays green pre-wire-up.
    try:
        fresh = fetch_strava()
        if fresh:
            by_id = {k: v for k, v in by_id.items() if not k.startswith("strava-")}
            for e in fresh:
                by_id[e["id"]] = e
    except Exception as ex:
        print(f"WARN: Strava fetch failed: {ex}", file=sys.stderr)

    entries = [e for e in by_id.values() if e.get("id") not in SKIP_IDS]
    entries.sort(key=lambda e: (e.get("date") or "", e.get("id") or ""), reverse=True)

    OUT.write_text(json.dumps(entries, separators=(",", ":")) + "\n")
    print(f"wrote {OUT.relative_to(ROOT)} ({len(entries)} entries)")


if __name__ == "__main__":
    main()
