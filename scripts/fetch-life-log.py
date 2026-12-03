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
GH_USER = "drewroper"
STRAVA_TOKEN_URL = "https://www.strava.com/api/v3/oauth/token"
STRAVA_ACTIVITIES_URL = "https://www.strava.com/api/v3/athlete/activities"

UA = "drewroper-life-log/1.0 (+https://drewroper.com)"

# Entries pulled in by a source's full-refresh that Drew has flagged
# as "not actually me" (e.g. Songkick auto-attended a show he wasn't
# at). Re-add their ids here so they stay filtered every refresh.
SKIP_IDS = {
    "songkick-42573853",  # Hotline TNT, 2025-09-24 — not attended
}


def fetch_bytes(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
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

def fetch_discogs():
    out = []
    url = (f"https://api.discogs.com/users/{DC_USER}/collection/folders/0/releases"
           f"?per_page=100&sort=added&sort_order=desc")
    while url:
        data = json.loads(fetch_bytes(url))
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
                "date":    date_added,
                "title":   bi.get("title", ""),
                "artist":  artist,
                "year":    str(bi.get("year") or ""),
                "url":     f"https://www.discogs.com/release/{rel.get('id', '')}",
            })
        url = (data.get("pagination", {}).get("urls", {}) or {}).get("next")
        time.sleep(1)   # under 60 req/min unauthenticated cap
    return out


# ----- GitHub -------------------------------------------------------
#
# Three endpoints, all public REST:
#   1. /users/{user}/repos: every public, non-fork repo. Each one
#      contributes a "started <repo>" item to the day it was created.
#   2. /repos/{repo}/commits: the default branch's full history, so
#      commit counts go back to day one. (The events feed can't do
#      this: it only reaches ~90 days, and since late 2025 its
#      PushEvents no longer say how many commits a push carried.)
#   3. /users/{user}/events/public: last ~90 days, for PR opens/merges
#      and releases only.
#
# Everything is rolled up into ONE entry per Denver day, e.g.
#   "drewroper/personal · 12 commits (40, stories), merged PR #4 · 14 jun"
# or, on a multi-repo day, the title falls back to "@drewroper" and
# the description spans repos.
#
# Auth via GITHUB_TOKEN (workflow passes the runner's default) when
# present — bumps the unauth 60 req/hr quota to 5000.

GH_TZ = ZoneInfo("America/Denver")

# Commits that aren't Drew's work: the hourly life-log refresh, the
# nightly changelog, anything a [bot] authored. Merges are skipped too
# (their branch's commits are already in the history).
GH_SKIP_SUBJECT = re.compile(r"^(life-log: refresh|changelog: entries through)", re.I)

# Commit-subject prefix -> the part of the site it touched, for the
# "(/40, stories)" tail. None = housekeeping, not worth naming. Any
# other prefix, or none, counts as the homepage (the early commits).
GH_AREA = re.compile(r"^([\w./ -]{1,24}):\s")
GH_AREAS = {
    "40": "/40", "wear": "/40", "make-wear": "/40",
    "fetch-backs": "/40", "fetch-albums": "/40", "fetch-previews": "/40",
    "log": "log", "life log": "log", "life log filter": "log",
    "stories": "stories", "build-story": "stories",
    "docs": None, "changelog": None, "ci": None, "gitignore": None,
}


# Commits whose subject left off the prefix: short SHA -> area.
GH_AREA_FIX = {
    "43c28a2": "log", "83534e8": "log", "35fee96": "log",
    "a91e6d3": "log", "1dd54e3": "log", "c4a9122": "log",
}


def _gh_area(subject):
    subject = re.sub(r'^Revert "', "", subject)
    m = GH_AREA.match(subject)
    key = m.group(1).lower() if m else ""
    return GH_AREAS.get(key, "homepage")


def _gh_day(iso):
    """GitHub ISO timestamp -> Denver-local YYYY-MM-DD."""
    if not iso:
        return ""
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return dt.astimezone(GH_TZ).strftime("%Y-%m-%d")


def _gh_headers():
    h = {"User-Agent": UA, "Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def _fetch_github_raw_repos():
    out = []
    page = 1
    while True:
        url = (f"https://api.github.com/users/{GH_USER}/repos"
               f"?per_page=100&type=owner&sort=created&direction=desc&page={page}")
        req = urllib.request.Request(url, headers=_gh_headers())
        with urllib.request.urlopen(req, timeout=30) as r:
            batch = json.loads(r.read())
        if not batch:
            break
        out.extend(batch)
        if len(batch) < 100:
            break
        page += 1
        time.sleep(1)
    return out


def _fetch_github_raw_commits(full):
    out = []
    page = 1
    while True:
        url = (f"https://api.github.com/repos/{full}/commits"
               f"?per_page=100&page={page}")
        req = urllib.request.Request(url, headers=_gh_headers())
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                batch = json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 409:   # empty repo
                break
            raise
        if not batch:
            break
        out.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return out


def _fetch_github_raw_events():
    raw = []
    page = 1
    while page <= 10:  # GH caps the events feed at ~300 entries
        url = (f"https://api.github.com/users/{GH_USER}/events/public"
               f"?per_page=100&page={page}")
        req = urllib.request.Request(url, headers=_gh_headers())
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                batch = json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code in (404, 422):   # 422 = past end of window
                break
            raise
        if not batch:
            break
        raw.extend(batch)
        if len(batch) < 100:
            break
        page += 1
        time.sleep(1)
    return raw


def _short(repo_full):
    # "drewroper/personal" → "personal"; lone names pass through.
    return repo_full.split("/", 1)[-1] if "/" in repo_full else repo_full


def fetch_github():
    # Day -> repo_full_name -> bucket of {commits, prs, releases, started}
    by_day = {}

    def bucket(date, repo):
        return by_day.setdefault(date, {}).setdefault(repo, {
            "commits": 0,
            "prs": [],         # list of (verb, number, title)
            "releases": [],    # list of tag strings
            "started": False,
            "started_blurb": None,
            "areas": {},       # commit-subject prefix -> count
            "push_url": None,
        })

    # Repos (permanent record of creation days).
    repos = []   # (full_name, default_branch)
    try:
        for repo in _fetch_github_raw_repos():
            if repo.get("fork") or repo.get("private"):
                continue
            full    = repo.get("full_name") or repo.get("name") or ""
            created = repo.get("created_at") or ""
            desc    = (repo.get("description") or "").strip()
            if not (full and created):
                continue
            b = bucket(_gh_day(repo.get("created_at")), full)
            b["started"] = True
            b["started_blurb"] = desc
            repos.append((full, repo.get("default_branch") or "main"))
    except Exception as ex:
        print(f"WARN: GitHub repos fetch failed: {ex}", file=sys.stderr)

    # Commits (full default-branch history, per repo).
    for full, branch in repos:
        try:
            for c in _fetch_github_raw_commits(full):
                if len(c.get("parents") or []) > 1:
                    continue
                commit = c.get("commit") or {}
                author = commit.get("author") or {}
                login = (c.get("author") or {}).get("login") or ""
                subject = (commit.get("message") or "").split("\n", 1)[0]
                if ("[bot]" in (author.get("name") or "") or login.endswith("[bot]")
                        or GH_SKIP_SUBJECT.match(subject)):
                    continue
                date = _gh_day(author.get("date"))
                if not date:
                    continue
                b = bucket(date, full)
                b["commits"] += 1
                area = GH_AREA_FIX.get((c.get("sha") or "")[:7]) or _gh_area(subject)
                if area:
                    b["areas"][area] = b["areas"].get(area, 0) + 1
                b["push_url"] = (f"https://github.com/{full}/commits/{branch}"
                                 f"?since={date}&until={date}")
        except Exception as ex:
            print(f"WARN: GitHub commits fetch failed for {full}: {ex}", file=sys.stderr)

    # Events (last ~90 days): PRs and releases. Pushes come from the
    # commits API above.
    try:
        for ev in _fetch_github_raw_events():
            typ = ev.get("type")
            repo_name = ((ev.get("repo") or {}).get("name") or "").strip()
            date = _gh_day(ev.get("created_at"))
            payload = ev.get("payload") or {}
            if not (typ and repo_name and date):
                continue
            if typ == "PullRequestEvent":
                action = payload.get("action")
                pr = payload.get("pull_request") or {}
                if action == "closed" and pr.get("merged"):
                    verb = "merged"
                elif action == "opened":
                    verb = "opened"
                else:
                    continue
                bucket(date, repo_name)["prs"].append(
                    (verb, pr.get("number"), (pr.get("title") or "").strip())
                )

            elif typ == "ReleaseEvent" and payload.get("action") == "published":
                rel = payload.get("release") or {}
                tag = (rel.get("tag_name") or "").strip()
                bucket(date, repo_name)["releases"].append(tag)
    except Exception as ex:
        print(f"WARN: GitHub events fetch failed: {ex}", file=sys.stderr)

    # Compose one entry per day.
    out = []
    for date, repos in by_day.items():
        active_repos = {r: b for r, b in repos.items()
                        if b["commits"] or b["prs"] or b["releases"] or b["started"]}
        if not active_repos:
            continue

        parts = []
        # Commits — sum across repos.
        total_commits = sum(b["commits"] for b in active_repos.values())
        if total_commits:
            push_repos = [r for r, b in active_repos.items() if b["commits"]]
            areas = {}
            for b in active_repos.values():
                for k, v in b["areas"].items():
                    areas[k] = areas.get(k, 0) + v
            top = sorted(areas, key=lambda k: -areas[k])[:3]
            area_tail = f" ({', '.join(top)})" if top else ""
            if len(push_repos) == 1:
                parts.append(f"{total_commits} commit{'s' if total_commits != 1 else ''}{area_tail}")
            else:
                parts.append(
                    f"{total_commits} commit{'s' if total_commits != 1 else ''} "
                    f"across {len(push_repos)} repos{area_tail}"
                )

        # PRs.
        all_prs = [(r, *p) for r, b in active_repos.items() for p in b["prs"]]
        if len(all_prs) == 1:
            r, verb, num, title = all_prs[0]
            parts.append(f"{verb} PR #{num}" + (f": {title}" if title else ""))
        elif all_prs:
            parts.append(f"{len(all_prs)} PRs")

        # Releases.
        all_releases = [(r, t) for r, b in active_repos.items() for t in b["releases"]]
        if len(all_releases) == 1:
            r, tag = all_releases[0]
            parts.append(f"released {tag}" if tag else "released")
        elif all_releases:
            parts.append(f"{len(all_releases)} releases")

        # Started repos.
        started_repos = [(r, b["started_blurb"]) for r, b in active_repos.items() if b["started"]]
        if len(started_repos) == 1:
            r, blurb = started_repos[0]
            tail = f" — {blurb}" if blurb else ""
            parts.append(f"started {_short(r)}{tail}")
        elif started_repos:
            parts.append(f"started {', '.join(_short(r) for r, _ in started_repos)}")

        if not parts:
            continue
        description = ", ".join(parts)

        # Title + url: if the day touches one repo, use it; else generic.
        if len(active_repos) == 1:
            only_repo = next(iter(active_repos))
            title = only_repo
            url = (active_repos[only_repo]["push_url"]
                   or f"https://github.com/{only_repo}")
        else:
            title = f"@{GH_USER}"
            url = f"https://github.com/{GH_USER}"

        out.append({
            "source": "github",
            "id":     f"github-day-{date}",
            "date":   date,
            "title":  title,
            "description": description,
            "url":    url,
        })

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

    # GitHub — full refresh of public, non-fork repos.
    try:
        fresh = fetch_github()
        if fresh:
            by_id = {k: v for k, v in by_id.items() if not k.startswith("github-")}
            for e in fresh:
                by_id[e["id"]] = e
    except Exception as ex:
        print(f"WARN: GitHub fetch failed: {ex}", file=sys.stderr)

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
