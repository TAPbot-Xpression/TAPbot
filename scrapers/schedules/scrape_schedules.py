#!/usr/bin/env python3
"""
St. Thomas (MN) Multi-Sport Unified Schedule & Score Scraper:
Football, Volleyball, Baseball, Softball, Men's Basketball, Women's Basketball,
Men's Hockey, Women's Hockey, Men's Soccer, Women's Soccer.

Outputs (all in docs/schedulers/):
  1. all_schedules.json : next N games from TODAY forward (Central Time, includes today)
                          for St. Thomas and for St. Thomas's next HOME opponent.
  2. all_scores.json    : completed games with final scores for St. Thomas and for
                          St. Thomas's next HOME opponent (the same opponent as above).
  3. last_scan.json     : run telemetry (last_scan / last_updated / sports updated).

Performance & Optimization Safeguards:
  - Smart Off-Season & Finished Season Stoppers:
      * Pre-Season: If today < season start, skips past scores completely.
      * Finished / Off-Season: If today > season end + grace days, skips all past scoreboard
        rescans (for Football, Volleyball, Men's & Women's Soccer) and immediately preserves
        last known good scores.
      * If today > season end, upcoming schedule scanning is skipped entirely.
  - Deep D2 / D3 Opponent Resolution (Past Scores & Full Upcoming Schedules):
      * When an in-season upcoming home opponent is identified (e.g. St. Olaf, Wis.-Superior),
        resolves their schedule and past scores across D3/D2 feeds without redundant scans.
  - Active Rate Limiting & Transient Retries.
  - Atomic File Writes (.tmp + os.replace).
  - Dual Timestamps (last_scan vs last_updated).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("schedule_scraper")

# ---------- CONFIG ----------
BASE_URL = "https://ncaa-api.henrygd.me"   # swap for self-hosted URL if applicable
TEAM_SEO = "st-thomas-mn"
TEAM_NAME = "St. Thomas (MN)"
MAX_GAMES = None                           # None = pull all upcoming games through season end
DELAY = 0.35                               # public API limit: ~3 requests/sec
SEASON_END_GRACE_DAYS = 14                 # after this, don't rescan a finished season's scores
SEASON_PRE_OPEN_SCAN_DAYS = 14             # don't deep-scan day-by-day until within 14 days of opening day

# Game states that mean "not finished" (scoreboard gameState values, upper-cased)
NOT_FINAL_STATES = {
    "PRE", "LIVE", "DELAYED", "POSTPONED", "CANCELED", "CANCELLED",
    "SUSPENDED", "INPROGRESS", "IN PROGRESS", "SCHEDULED",
}

# Timezone definition (Central Time / UTC-06:00)
try:
    from zoneinfo import ZoneInfo
    CENTRAL = ZoneInfo("America/Chicago")
except Exception:
    CENTRAL = timezone(timedelta(hours=-6))


def central_today() -> date:
    """Today's date in Central Time (so evening runs on UTC servers don't roll over early)."""
    return datetime.now(CENTRAL).date()


# ---------- Paths ----------
def find_repo_root(start: Path) -> Path:
    for p in [start, *start.parents]:
        if (p / ".git").exists() or (p / "docs").exists():
            return p
    return start


SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = find_repo_root(SCRIPT_DIR)
OUTPUT_DIR = REPO_ROOT / "docs" / "schedulers"
OUTPUT_SCHEDULES_FILE = OUTPUT_DIR / "all_schedules.json"
OUTPUT_SCORES_FILE = OUTPUT_DIR / "all_scores.json"
RUN_STATUS_FILE = "last_scan.json"
CONFIG_FILE = SCRIPT_DIR / "config_all.txt"       # primary override file
CONFIG_FALLBACK = SCRIPT_DIR / "config.txt"       # fallback if config_all.txt isn't present

# Complete Sport Matrix
SPORTS = [
    # Fall (Out of season by late Dec)
    {"key": "football",           "name": "Football",           "path": "football",         "division": "fcs",
     "scan": "week", "weeks": range(1, 17), "start": (8, 25, 0), "end": (12, 10, 0), "alt_year_offset": 0},
    {"key": "volleyball",         "name": "Volleyball",         "path": "volleyball-women", "division": "d1",
     "scan": "date", "start": (8, 15, 0), "end": (12, 25, 0), "alt_year_offset": 0},
    {"key": "mens_soccer",        "name": "Men's Soccer",       "path": "soccer-men",       "division": "d1",
     "scan": "date", "start": (8, 15, 0), "end": (12, 20, 0), "alt_year_offset": 0},
    {"key": "womens_soccer",      "name": "Women's Soccer",     "path": "soccer-women",     "division": "d1",
     "scan": "date", "start": (8, 15, 0), "end": (12, 10, 0), "alt_year_offset": 0},

    # Winter (Active in-season)
    {"key": "mens_hockey",        "name": "Men's Hockey",       "path": "icehockey-men",    "division": "d1",
     "scan": "date", "start": (10, 1, 0), "end": (4, 15, 1), "alt_year_offset": 0},
    {"key": "womens_hockey",      "name": "Women's Hockey",     "path": "icehockey-women",  "division": "d1",
     "scan": "date", "start": (9, 20, 0), "end": (4, 15, 1), "alt_year_offset": 0},
    {"key": "mens_basketball",    "name": "Men's Basketball",   "path": "basketball-men",   "division": "d1",
     "scan": "date", "start": (11, 1, 0), "end": (3, 31, 1), "alt_year_offset": 0},
    {"key": "womens_basketball",  "name": "Women's Basketball", "path": "basketball-women", "division": "d1",
     "scan": "date", "start": (11, 1, 0), "end": (3, 31, 1), "alt_year_offset": 0},

    # Spring / Diamond Sports (Pre-season in Dec/Jan)
    {"key": "baseball",           "name": "Baseball",           "path": "baseball",         "division": "d1",
     "scan": "date", "start": (2, 1, 1),  "end": (6, 30, 1), "alt_year_offset": 1},
    {"key": "softball",           "name": "Softball",           "path": "softball",         "division": "d1",
     "scan": "date", "start": (2, 1, 1),  "end": (5, 31, 1), "alt_year_offset": 1},
]

# Preferred opponent display names.
OPPONENT_NAMES = {
    "Arizona St.": "Arizona St.",
    "Colorado College": "Colorado College",
    "Denver": "Denver",
    "Miami": "Miami",
    "Miami (OH)": "Miami",
    "Minnesota Duluth": "Minnesota Duluth",
    "North Dakota": "North Dakota",
    "Omaha": "Omaha",
    "St. Cloud State": "St. Cloud State",
    "St. Thomas": "St. Thomas",
    "St. Thomas (MN)": "St. Thomas",
    "Western Michigan": "Western Michigan",
    "Kansas City": "Kansas City",
    "UMKC": "Kansas City",
    "North Dakota St.": "North Dakota St.",
    "Oral Roberts": "Oral Roberts",
    "South Dakota": "South Dakota",
    "South Dakota St.": "South Dakota St.",
    "Butler": "Butler",
    "Davidson": "Davidson",
    "Dayton": "Dayton",
    "Drake": "Drake",
    "Marist": "Marist",
    "Morehead St.": "Morehead St.",
    "Presbyterian": "Presbyterian",
    "San Diego": "San Diego",
    "Stetson": "Stetson",
    "Valparaiso": "Valparaiso",
    "Bemidji St.": "Bemidji St.",
    "Minnesota": "Minnesota",
    "Wisconsin": "Wisconsin",
    "Ohio St.": "Ohio St.",
    "Minnesota St.": "Minnesota St.",
}

MONTHS = {
    1: "Jan.", 2: "Feb.", 3: "Mar.", 4: "Apr.", 5: "May", 6: "June",
    7: "July", 8: "Aug.", 9: "Sept.", 10: "Oct.", 11: "Nov.", 12: "Dec.",
}

_ABBREV = {"col": "college", "mich": "michigan", "minn": "minnesota"}
_LOOKUP: Dict[str, str] = {}


def _init_lookup() -> None:
    global _LOOKUP
    _LOOKUP = {_norm(k): v for k, v in OPPONENT_NAMES.items()}


def _norm(name: Any) -> str:
    if not name:
        return ""
    words = str(name).lower().replace(".", "").replace("&", "and").split()
    words = [_ABBREV.get(w, w) for w in words]
    if len(words) > 1 and words[-1] == "st":
        words[-1] = "state"
    return " ".join(words)


def display_name(name: Any) -> str:
    if not _LOOKUP:
        _init_lookup()
    return _LOOKUP.get(_norm(name), str(name or ""))


def format_xpression_name(raw_name: Any, rank_val: Any = None) -> str:
    clean_n = display_name(raw_name)
    if not clean_n:
        return clean_n
    try:
        rank = int(str(rank_val).strip())
    except (ValueError, TypeError):
        rank = 0
    if rank > 0:
        return f"{{SUP}}{rank}{{}}{clean_n}"
    return clean_n


# ---------- Rate Limiter & HTTP ----------
_LAST_REQUEST_TIME = 0.0


def rate_limited_sleep(interval: float = DELAY) -> None:
    global _LAST_REQUEST_TIME
    elapsed = time.time() - _LAST_REQUEST_TIME
    if elapsed < interval:
        time.sleep(interval - elapsed)
    _LAST_REQUEST_TIME = time.time()


def get_json(path: str, retries: int = 3) -> Optional[Dict[str, Any]]:
    """GET an API path with backoff retry and active rate-limiting. 404 -> None."""
    req = urllib.request.Request(
        BASE_URL + path,
        headers={"User-Agent": "ncaa-scrape-schedules"}
    )
    for attempt in range(retries):
        rate_limited_sleep(DELAY)
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if attempt == retries - 1:
                raise
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
            if attempt == retries - 1:
                raise
        time.sleep(1.5 * (attempt + 1))
    return None


# ---------- Date & Normalization Helpers ----------
def default_season(today: Optional[date] = None) -> int:
    today = today or central_today()
    return today.year if today.month >= 6 else today.year - 1


def to_int(v: Any) -> Optional[int]:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def first_present(*vals: Any) -> Any:
    """First value that is not None / empty string (so a real score of 0 is kept)."""
    for v in vals:
        if v is not None and v != "":
            return v
    return None


def format_date(d: date) -> str:
    return f"{MONTHS[d.month]} {d.day}"


def parse_game_date(raw_date: Any, epoch: Optional[int]) -> Optional[date]:
    if raw_date:
        for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m-%d-%Y"):
            try:
                return datetime.strptime(str(raw_date)[:10], fmt).date()
            except ValueError:
                pass
    if epoch:
        return datetime.fromtimestamp(epoch, tz=timezone.utc).astimezone(CENTRAL).date()
    return None


def walk(node: Any):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from walk(v)


def team_info(t: Dict[str, Any]) -> Dict[str, Any]:
    names = t.get("names") or {}
    rank = t.get("teamRank") or t.get("gameRank") or t.get("rank") or names.get("rank")
    score_raw = first_present(t.get("score"), t.get("currentScore"), t.get("finalScore"))
    return {
        "name": t.get("nameShort") or names.get("short") or t.get("nameFull") or names.get("full"),
        "seo": t.get("seoname") or names.get("seo"),
        "home": t.get("isHome"),
        "rank": rank,
        "score": to_int(score_raw),
        "winner": bool(t.get("winner") or t.get("isWinner")),
    }


def is_st_thomas(t: Dict[str, Any]) -> bool:
    return t.get("seo") == TEAM_SEO or t.get("name") == TEAM_NAME


def normalize(o: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    gid = o.get("contestId") or o.get("gameID") or o.get("id")
    if gid is None:
        return None

    teams = []
    if isinstance(o.get("teams"), list) and len(o["teams"]) == 2 and all(isinstance(t, dict) for t in o["teams"]):
        teams = [team_info(t) for t in o["teams"]]
    elif isinstance(o.get("home"), dict) and isinstance(o.get("away"), dict):
        home, away = team_info(o["home"]), team_info(o["away"])
        home["home"], away["home"] = True, False
        teams = [home, away]
    else:
        return None

    raw_date = o.get("startDate") or o.get("contestDate")
    epoch = to_int(o.get("startTimeEpoch"))
    status = str(o.get("gameState") or o.get("status") or o.get("gameStatus") or "").upper()
    return {
        "id": str(gid),
        "teams": teams,
        "epoch": epoch,
        "date": raw_date,
        "gdate": parse_game_date(raw_date, epoch),
        "status": status,
    }


def extract_games(data: Any) -> List[Dict[str, Any]]:
    found = {}
    for obj in walk(data):
        rec = normalize(obj)
        if rec:
            found[rec["id"]] = rec
    return list(found.values())


def extract_calendar_dates(data: Any) -> List[date]:
    """Parse active game dates (count > 0) from schedule-alt calendar response."""
    dates: List[date] = []
    if not isinstance(data, dict):
        return dates
    sched = data.get("data", {}).get("schedules", {}) if "data" in data else data.get("schedules", {})
    games_list = sched.get("games", [])
    for g in games_list:
        if isinstance(g, dict) and g.get("count", 0) > 0 and g.get("contestDate"):
            try:
                d = datetime.strptime(str(g["contestDate"])[:10], "%m/%d/%Y").date()
                dates.append(d)
            except ValueError:
                pass
    dates.sort()
    return dates


def compute_outcome(my: Optional[int], opp: Optional[int], me_won: bool, opp_won: bool) -> Optional[str]:
    if my is None or opp is None:
        return None
    if my > opp:
        return "W"
    if my < opp:
        return "L"
    if me_won:
        return "W"
    if opp_won:
        return "L"
    return "T"


def build_entry(rec: Dict[str, Any], me: Dict[str, Any]) -> Dict[str, Any]:
    other = next((t for t in rec["teams"] if t is not me),
                 {"name": None, "rank": None, "score": None, "winner": False})

    if me.get("home") is True:
        home_away = "VS"
    elif me.get("home") is False:
        home_away = "AT"
    else:
        home_away = None

    my_score, opp_score = me.get("score"), other.get("score")
    game_date = rec["gdate"]
    return {
        "game_id": rec["id"],
        "date": format_date(game_date) if game_date else str(rec["date"]),
        "date_iso": game_date.isoformat() if game_date else None,
        "home_away": home_away,
        "opponent": format_xpression_name(other.get("name"), other.get("rank")),
        "my_score": my_score,
        "opp_score": opp_score,
        "outcome": compute_outcome(my_score, opp_score, bool(me.get("winner")), bool(other.get("winner"))),
        "score": f"{my_score}-{opp_score}" if my_score is not None and opp_score is not None else None,
        "_date": game_date,
        "_epoch": rec["epoch"] or 0,
        "_status": rec["status"],
    }


SCHEDULE_KEYS = ("game_id", "date", "home_away", "opponent", "_date", "_epoch")


def next_games(games: List[Dict[str, Any]], today: date, limit: Optional[int] = None) -> List[Dict[str, Any]]:
    """Games happening today or later (>= today)."""
    keep = [g for g in games if g.get("_date") is None or g["_date"] >= today]
    keep.sort(key=lambda g: (g.get("_date") or date.max, g.get("_epoch") or 0))
    return keep if limit is None else keep[:limit]


def is_completed(g: Dict[str, Any], today: date) -> bool:
    """True only for finished games that actually have both scores."""
    d = g.get("_date")
    if d is None or d > today:
        return False
    if g.get("my_score") is None or g.get("opp_score") is None:
        return False
    status = str(g.get("_status") or "")
    if status.startswith("FINAL"):
        return True
    if status in NOT_FINAL_STATES:
        return False
    return d < today


def past_games(games: List[Dict[str, Any]], today: date) -> List[Dict[str, Any]]:
    keep = [g for g in games if is_completed(g, today)]
    keep.sort(key=lambda g: (g.get("_date") or date.min, g.get("_epoch") or 0))
    return keep


def _entries_for(records: List[Dict[str, Any]], match: Callable[[Dict[str, Any]], bool]) -> List[Dict[str, Any]]:
    entries = []
    for rec in records:
        me = next((t for t in rec["teams"] if match(t)), None)
        if me is not None:
            entries.append(build_entry(rec, me))
    return entries


def games_for(records: List[Dict[str, Any]], match: Callable[[Dict[str, Any]], bool], today: date, limit: Optional[int] = None) -> List[Dict[str, Any]]:
    upcoming = next_games(_entries_for(records, match), today, limit)
    return [{k: g[k] for k in SCHEDULE_KEYS} for g in upcoming]


def scores_for(records: List[Dict[str, Any]], match: Callable[[Dict[str, Any]], bool], today: date) -> List[Dict[str, Any]]:
    return past_games(_entries_for(records, match), today)


# ---------- Opponent Lookup ----------
def matcher_for_team(team: Dict[str, Any]) -> Callable[[Dict[str, Any]], bool]:
    seo, nm = team.get("seo"), _norm(team.get("name"))
    if seo:
        return lambda t: t.get("seo") == seo
    return lambda t: _norm(t.get("name")) == nm


def matcher_for_name(text: str) -> Callable[[Dict[str, Any]], bool]:
    target = _norm(text)
    return lambda t: _norm(t.get("name")) == target or _norm(display_name(t.get("name"))) == target


def st_thomas_is_home(rec: Dict[str, Any]) -> bool:
    """True only when the record explicitly marks St. Thomas as the home team."""
    return any(is_st_thomas(t) and t.get("home") is True for t in rec["teams"])


def pick_opponent(records: List[Dict[str, Any]], today: date, override: Optional[str], warn: bool = False) -> Optional[Dict[str, Any]]:
    """Next opponent St. Thomas plays AT HOME, INCLUDING today's game (>= today)."""
    st_recs = [r for r in records
               if any(is_st_thomas(t) for t in r["teams"])
               and (r["gdate"] is None or r["gdate"] >= today)]
    st_recs.sort(key=lambda r: (r["gdate"] or date.max, r["epoch"] or 0))
    home_recs = [r for r in st_recs if st_thomas_is_home(r)]

    if override:
        m = matcher_for_name(override)
        teams = [t for r in records for t in r["teams"] if m(t) and not is_st_thomas(t)]
        if not teams:
            return None
        seos = {t["seo"] for t in teams if t.get("seo")}
        if len(seos) > 1:
            faced = {t["seo"] for r in st_recs for t in r["teams"] if not is_st_thomas(t)}
            chosen = next((t for t in teams if t["seo"] in faced), teams[0])
            if warn:
                logger.warning("'%s' matches multiple teams (%s). Using %s.",
                               override, ", ".join(sorted(seos)), chosen["seo"])
            return chosen
        return teams[0]

    for rec in home_recs:
        opp = next((t for t in rec["teams"] if not is_st_thomas(t)), None)
        if opp:
            return opp
    return None


def is_enough(records: List[Dict[str, Any]], today: date, limit: Optional[int], override: Optional[str]) -> bool:
    """True when St. Thomas AND the next opponent each have `limit` upcoming games (>= today)."""
    if limit is None:
        return False
    st_count = sum(1 for r in records
                   if any(is_st_thomas(t) for t in r["teams"])
                   and (r["gdate"] is None or r["gdate"] >= today))
    if st_count < limit:
        return False
    opp = pick_opponent(records, today, override)
    if opp is None:
        return False
    opp_matcher = matcher_for_team(opp)
    opp_count = sum(1 for r in records
                    if any(opp_matcher(t) for t in r["teams"])
                    and (r["gdate"] is None or r["gdate"] >= today))
    return opp_count >= limit


# ---------- Scanning Logic ----------
def scan_window(sport: Dict[str, Any], season: int) -> Tuple[date, date]:
    s, e = sport["start"], sport["end"]
    return date(season + s[2], s[0], s[1]), date(season + e[2], e[0], e[1])


def fetch_day(sport: Dict[str, Any], day: date, records: Dict[str, Any], division: Optional[str] = None) -> bool:
    """Load one daily scoreboard into `records`. Returns False only on a request failure."""
    div = division or sport["division"]
    path = f"/scoreboard/{sport['path']}/{div}/{day:%Y/%m/%d}/all-conf"
    try:
        data = get_json(path)
    except Exception as e:
        logger.debug("[%s] %s (%s): failed (%s)", sport["name"], day, div, e)
        return False
    if data:
        for rec in extract_games(data):
            records[rec["id"]] = rec
    return True


def scan_past_dates(sport: Dict[str, Any], season: int, today: date, records: Dict[str, Any], division: Optional[str] = None) -> int:
    """Scan every daily scoreboard from season start through TODAY (final scores)."""
    start, end = scan_window(sport, season)
    day, last = start, min(today, end)
    total = (last - day).days + 1
    div_lbl = f" ({division})" if division else ""
    logger.info("[%s] Scanning %d past day(s)%s (%s -> %s) for final scores...", sport["name"], total, div_lbl, day, last)

    failures = 0
    i = 0
    while day <= last:
        i += 1
        if not fetch_day(sport, day, records, division=division):
            failures += 1
        if i % 25 == 0:
            logger.info("[%s]   ...%d/%d days checked", sport["name"], i, total)
        day += timedelta(days=1)
    return failures


def scan_upcoming_dates(
    sport: Dict[str, Any],
    season: int,
    today: date,
    limit: Optional[int],
    records: Dict[str, Any],
    override: Optional[str],
    first_day: date,
    active_dates: Optional[List[date]] = None,
    division: Optional[str] = None,
) -> None:
    """Scan forward for upcoming games. Uses schedule-alt active dates if present, else falls back to day-by-day."""
    start, end = scan_window(sport, season)

    # 1. Season window already passed
    if today > end:
        logger.info("[%s] Season ended %s. Skipping upcoming scan.", sport["name"], end)
        return

    # 2. Season starts far in the future (> 14 days) and schedule-alt was empty -> skip 150+ day scan
    if today < start - timedelta(days=SEASON_PRE_OPEN_SCAN_DAYS) and not active_dates:
        logger.info("[%s] Season starts %s (more than %d days away) with no schedule-alt dates. Skipping deep scan.",
                    sport["name"], start, SEASON_PRE_OPEN_SCAN_DAYS)
        return

    # 3. Calendar dates available from schedule-alt: query ONLY active game days
    if active_dates:
        target_dates = [d for d in active_dates if d >= first_day and d <= end]
        logger.info("[%s] Scanning %d active game day(s) from calendar (%s -> %s)...",
                    sport["name"], len(target_dates), first_day, end)
        for day in target_dates:
            fetch_day(sport, day, records, division=division)
            if is_enough(list(records.values()), today, limit, override):
                break
        return

    # 4. Fallback: day-by-day scoreboard scan
    day = max(first_day, start)
    total = (end - day).days + 1
    logger.info("[%s] Fallback: scanning %d day(s) day-by-day (%s -> %s)...", sport["name"], total, day, end)

    i = 0
    while day <= end:
        i += 1
        fetch_day(sport, day, records, division=division)
        if is_enough(list(records.values()), today, limit, override):
            break
        if i % 25 == 0:
            logger.info("[%s]   ...%d/%d days checked", sport["name"], i, total)
        day += timedelta(days=1)


def resolve_lower_division_opponent(
    sport: Dict[str, Any],
    opp: Dict[str, Any],
    season: int,
    today: date,
    records: Dict[str, Any],
    want_past: bool = True,
) -> None:
    """
    When an in-season opponent belongs to D3 or D2 (e.g. St. Olaf, Wis.-Superior),
    pulls their past scores and remaining season games from their division.
    """
    if sport.get("scan") == "week" or sport.get("division") not in ("d1", "fcs"):
        return

    opp_matcher = matcher_for_team(opp)
    opp_name = opp.get("name") or "Opponent"
    year = season + sport["alt_year_offset"]
    start, end = scan_window(sport, season)

    logger.info("[%s] Resolving non-D1 opponent '%s' across D3/D2 feeds...", sport["name"], opp_name)

    for target_div in ("d3", "d2"):
        # 1. Try fast schedule-alt for this division
        alt_path = f"/schedule-alt/{sport['path']}/{target_div}/{year}"
        cal_dates: List[date] = []
        try:
            alt_data = get_json(alt_path)
            if alt_data:
                for rec in extract_games(alt_data):
                    records[rec["id"]] = rec
                cal_dates = extract_calendar_dates(alt_data)
                logger.info("[%s] Loaded %s schedule-alt with %d calendar dates.", sport["name"], target_div.upper(), len(cal_dates))
        except Exception as e:
            logger.debug("[%s] %s schedule-alt failed: %s", sport["name"], target_div, e)

        # 2. Check if we have past and future games now
        opp_past = [r for r in records.values() if any(opp_matcher(t) for t in r["teams"])
                    and (r["gdate"] is not None and r["gdate"] < today)]
        opp_future = [r for r in records.values() if any(opp_matcher(t) for t in r["teams"])
                      and (r["gdate"] is None or r["gdate"] >= today)]

        # If schedule-alt didn't yield enough past/future, scan division scoreboards
        if want_past and len(opp_past) == 0 and today >= start:
            logger.info("[%s] Scanning %s past scoreboards for '%s'...", sport["name"], target_div.upper(), opp_name)
            scan_past_dates(sport, season, today, records, division=target_div)

        if len(opp_future) <= 2 and today <= end:
            logger.info("[%s] Scanning %s upcoming scoreboards through %s for '%s'...",
                        sport["name"], target_div.upper(), end, opp_name)
            scan_upcoming_dates(sport, season, today, None, records, None,
                                first_day=today, active_dates=cal_dates, division=target_div)

        matched_games = [r for r in records.values() if any(opp_matcher(t) for t in r["teams"])]
        if len(matched_games) >= 2:
            logger.info("[%s] Found %d total games for '%s' in %s.",
                        sport["name"], len(matched_games), opp_name, target_div.upper())
            break


def scan_weeks(sport: Dict[str, Any], season: int, today: date, limit: Optional[int],
               records: Dict[str, Any], override: Optional[str], scan_all: bool) -> int:
    """Football weekly scoreboards. Returns the number of weeks that failed to load."""
    failures = 0
    for week in sport["weeks"]:
        path = f"/scoreboard/{sport['path']}/{sport['division']}/{season}/{week:02d}/all-conf"
        try:
            data = get_json(path)
        except Exception as e:
            logger.debug("[%s] week %d: failed (%s)", sport["name"], week, e)
            failures += 1
            continue
        if data:
            for rec in extract_games(data):
                records[rec["id"]] = rec
        if not scan_all and is_enough(list(records.values()), today, limit, override):
            break
    return failures


def collect_sport(
    sport: Dict[str, Any],
    season: int,
    today: date,
    limit: Optional[int],
    scan_only: bool,
    dump: bool,
    override: Optional[str],
    want_past: bool = True,
    has_prior_scores: bool = False,
) -> Dict[str, Any]:
    records: Dict[str, Any] = {}
    past_mode = "full"
    active_dates: List[date] = []
    start, end = scan_window(sport, season)
    is_season_finished = today > end
    is_season_pre_start = today < start

    logger.info("Processing %s...", sport["name"])

    # 1) schedule-alt (calendar & game discovery) - skip if season has already ended
    if not scan_only and not is_season_finished:
        year = season + sport["alt_year_offset"]
        path = f"/schedule-alt/{sport['path']}/{sport['division']}/{year}"
        try:
            data = get_json(path)
            if data is not None:
                if dump:
                    raw = SCRIPT_DIR / f"schedule_raw_{sport['key']}.json"
                    raw.write_text(json.dumps(data, indent=2), encoding="utf-8")
                for rec in extract_games(data):
                    records[rec["id"]] = rec
                active_dates = extract_calendar_dates(data)
                if active_dates:
                    logger.info("[%s] schedule-alt returned %d active date(s)", sport["name"], len(active_dates))
        except Exception as e:
            logger.warning("[%s] schedule-alt failed: %s", sport["name"], e)

    # 2) Scoreboard scans with hard stoppers for off-season & completed sports
    if sport.get("scan") == "week":
        if is_season_finished and has_prior_scores:
            logger.info("[%s] Season ended %s - keeping previously saved scores (skipping all rescans).", sport["name"], end)
            past_mode = "skipped"
        elif want_past or not is_enough(list(records.values()), today, limit, override):
            failures = scan_weeks(sport, season, today, limit, records, override, scan_all=want_past)
            if want_past and failures:
                past_mode = "partial"
                logger.warning("[%s] %d week(s) failed to load - merging with previous scores.", sport["name"], failures)
        if not want_past:
            past_mode = "skipped"
    else:
        past_scanned = False

        if not want_past:
            past_mode = "skipped"
        elif is_season_pre_start:
            logger.info("[%s] Season starts %s - no past games yet (skipping score scan).", sport["name"], start)
            past_mode = "skipped"
        elif is_season_finished and has_prior_scores:
            logger.info("[%s] Season ended %s - keeping previously saved scores (skipping all rescans).", sport["name"], end)
            past_mode = "skipped"
        else:
            failures = scan_past_dates(sport, season, today, records)
            past_scanned = True
            if failures:
                past_mode = "partial"
                logger.warning("[%s] %d day(s) failed to load - merging with previous scores.", sport["name"], failures)

        # Scan upcoming only if season is still ongoing/upcoming
        if not is_season_finished and not is_enough(list(records.values()), today, limit, override):
            first_day = today + timedelta(days=1) if past_scanned else today
            scan_upcoming_dates(sport, season, today, limit, records, override, first_day, active_dates)

    # 3) Check opponent: if sport is in season and home opponent has minimal D1 data, resolve across D3/D2
    recs = list(records.values())
    opp = pick_opponent(recs, today, override, warn=True) if not is_season_finished else None

    if opp is not None:
        opp_matcher = matcher_for_team(opp)
        opp_upcoming_count = sum(1 for r in recs if any(opp_matcher(t) for t in r["teams"])
                                 and (r["gdate"] is None or r["gdate"] >= today))
        opp_past_count = sum(1 for r in recs if any(opp_matcher(t) for t in r["teams"])
                             and (r["gdate"] is not None and r["gdate"] < today))
        if opp_upcoming_count <= 2 or (want_past and opp_past_count == 0):
            resolve_lower_division_opponent(sport, opp, season, today, records, want_past=want_past)
            recs = list(records.values())

    # 4) Build outputs
    st_upcoming = games_for(recs, is_st_thomas, today, limit) if not is_season_finished else []
    st_past = scores_for(recs, is_st_thomas, today)

    source = "config" if override else "auto"

    if opp is None:
        note = (f"'{override}' was not found in the API data." if override
                else "No upcoming St. Thomas home game, so there is no home opponent to look up.")
        opp_upcoming_block = {"team": override or "", "source": source, "game_count": 0, "games": [], "note": note}
        opp_past_block = {"team": override or "", "source": source, "game_count": 0, "games": [], "note": note}
    else:
        opp_matcher = matcher_for_team(opp)
        opp_upcoming_games = games_for(recs, opp_matcher, today, limit)
        opp_past_games = scores_for(recs, opp_matcher, today)
        opp_label = format_xpression_name(opp.get("name"), opp.get("rank"))
        opp_upcoming_block = {
            "team": opp_label, "source": source,
            "game_count": len(opp_upcoming_games), "games": opp_upcoming_games,
        }
        opp_past_block = {
            "team": opp_label, "source": source,
            "game_count": len(opp_past_games), "games": opp_past_games,
        }

    logger.info(
        "[%s] Upcoming: %d | Past scores: %d | Opponent: %s (next %d, past %d)",
        sport["name"], len(st_upcoming), len(st_past),
        opp_upcoming_block.get("team") or "None",
        opp_upcoming_block["game_count"], opp_past_block["game_count"],
    )

    return {
        "upcoming_games": st_upcoming,
        "past_scores": st_past,
        "opponent_upcoming": opp_upcoming_block,
        "opponent_past": opp_past_block,
        "past_mode": past_mode,
        "success": bool(st_upcoming or st_past or recs or is_season_finished),
    }


# ---------- Config & Output ----------
def load_config() -> Dict[str, str]:
    cfg_file = CONFIG_FILE if CONFIG_FILE.exists() else CONFIG_FALLBACK
    cfg: Dict[str, str] = {}
    if not cfg_file.exists():
        return cfg

    valid = {s["key"] for s in SPORTS}
    for line in cfg_file.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip().lower(), val.strip()
        if key not in valid:
            logger.warning("%s: ignoring unknown sport '%s'. Valid: %s",
                           cfg_file.name, key, ", ".join(sorted(valid)))
        elif val:
            cfg[key] = val
    return cfg


def strip(games: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    for g in games:
        g.pop("_epoch", None)
        g.pop("_date", None)
        g.pop("_status", None)
    return games


def read_existing_file(path: Path) -> Dict[str, Any]:
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


VOLATILE_KEYS = ("last_scan", "last_updated", "updated_at", "generated_at")


def _strip_volatile(d: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in d.items() if k not in VOLATILE_KEYS}


def _parse_ts(s: Any) -> Optional[datetime]:
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _latest(a: str, b: str) -> str:
    pa, pb = _parse_ts(a), _parse_ts(b)
    if pa and pb:
        return a if pa >= pb else b
    return a or b


def merge_past(old_games: Optional[List[Dict[str, Any]]], new_games: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Union of old + new completed games keyed by game_id (new wins), oldest -> newest."""
    merged: Dict[str, Dict[str, Any]] = {}
    for g in old_games or []:
        if isinstance(g, dict) and g.get("game_id") is not None:
            merged[str(g["game_id"])] = g
    for g in new_games:
        merged[str(g["game_id"])] = g
    out = list(merged.values())
    out.sort(key=lambda g: g.get("date_iso") or "")
    return out


def write_payload(path: Path, existing: Dict[str, Any], body: Dict[str, Any], now: str) -> Tuple[str, bool]:
    """Write a JSON payload atomically with dual timestamps. Returns (last_updated_value, content_changed)."""
    payload = {
        "last_scan": now,
        "last_updated": now,
        "updated_at": now,
        "generated_at": now,
        **body,
    }
    changed = (not existing) or (_strip_volatile(existing) != _strip_volatile(payload))
    if not changed:
        prev = (existing.get("last_updated") or existing.get("updated_at")
                or existing.get("generated_at") or now)
        payload["last_updated"] = prev
        payload["updated_at"] = prev
        payload["generated_at"] = prev

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return payload["last_updated"], changed


def write_run_status(sport: str, last_scan_ts: str, last_updated_ts: str, sports_updated: List[str]) -> None:
    """Writes docs/schedulers/last_scan.json for Hub Site health cards."""
    payload = {
        "sport": sport,
        "last_scan": last_scan_ts,
        "last_updated": last_updated_ts,
        "teams_updated": sports_updated,
    }
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUTPUT_DIR / RUN_STATUS_FILE).write_text(json.dumps(payload, indent=2), encoding="utf-8")
    logger.info("Run status written to %s: %d sport(s) updated this run", RUN_STATUS_FILE, len(sports_updated))


def write_outputs(results: Dict[str, Any]) -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc).isoformat()

    # ── 1. all_schedules.json ─────────────────────────────────────────────────
    existing_sched = read_existing_file(OUTPUT_SCHEDULES_FILE)
    old_sched_sports = existing_sched.get("sports", {})
    sched_out: Dict[str, Any] = {}
    sched_updated: List[str] = []

    for sport in SPORTS:
        key = sport["key"]
        res = results.get(key)
        old = old_sched_sports.get(key)

        if (not res or (len(res.get("upcoming_games", [])) == 0 and not res.get("success", True))) and old:
            logger.warning("[%s] Failed to fetch fresh upcoming schedule - preserving previous good data", sport["name"])
            sched_out[key] = old
            continue

        if not res:
            res = {"upcoming_games": [],
                   "opponent_upcoming": {"team": "", "source": "auto", "game_count": 0, "games": []}}

        opp = dict(res.get("opponent_upcoming") or {})
        opp["games"] = strip(opp.get("games", []))
        new_data = {
            "name": sport["name"],
            "game_count": len(res.get("upcoming_games", [])),
            "games": strip(res.get("upcoming_games", [])),
            "opponent_schedule": opp,
        }
        sched_out[key] = new_data
        if old != new_data:
            sched_updated.append(key)

    sched_ts, sched_changed = write_payload(
        OUTPUT_SCHEDULES_FILE, existing_sched, {"team": TEAM_NAME, "sports": sched_out}, now)
    if sched_changed:
        logger.info("Fresh schedules found - last_updated advanced (%d sport(s) changed)", len(sched_updated))
    else:
        logger.info("Schedules unchanged - only last_scan advanced")

    # ── 2. all_scores.json ────────────────────────────────────────────────────
    existing_scores = read_existing_file(OUTPUT_SCORES_FILE)
    old_score_sports = existing_scores.get("sports", {})
    score_out: Dict[str, Any] = {}
    score_updated: List[str] = []

    for sport in SPORTS:
        key = sport["key"]
        res = results.get(key)
        old = old_score_sports.get(key)

        if (not res or (len(res.get("past_scores", [])) == 0 and not res.get("success", True))) and old:
            logger.warning("[%s] Failed to fetch fresh past scores - preserving previous good data", sport["name"])
            score_out[key] = old
            continue

        if not res:
            res = {"past_scores": [], "past_mode": "full",
                   "opponent_past": {"team": "", "source": "auto", "game_count": 0, "games": []}}

        mode = res.get("past_mode", "full")

        if mode == "skipped" and old:
            score_out[key] = old
            continue

        games = strip(res.get("past_scores", []))
        opp = dict(res.get("opponent_past") or {})
        opp["games"] = strip(opp.get("games", []))

        if mode == "partial" and old:
            games = merge_past(old.get("games"), games)
            old_opp = old.get("opponent_scores") or {}
            if old_opp.get("team") and old_opp.get("team") == opp.get("team"):
                opp["games"] = merge_past(old_opp.get("games"), opp["games"])
                opp["game_count"] = len(opp["games"])

        new_data = {
            "name": sport["name"],
            "game_count": len(games),
            "games": games,
            "opponent_scores": opp,
        }
        score_out[key] = new_data
        if old != new_data:
            score_updated.append(key)

    scores_ts, scores_changed = write_payload(
        OUTPUT_SCORES_FILE, existing_scores, {"team": TEAM_NAME, "sports": score_out}, now)
    if scores_changed:
        logger.info("Fresh scores found - last_updated advanced (%d sport(s) changed)", len(score_updated))
    else:
        logger.info("Scores unchanged - only last_scan advanced")

    # ── 3. last_scan.json ─────────────────────────────────────────────────────
    combined_updated = sorted(set(sched_updated + score_updated))
    write_run_status("schedules_and_scores", now, _latest(sched_ts, scores_ts), combined_updated)


def main() -> None:
    ap = argparse.ArgumentParser(description="St. Thomas (MN) Unified multi-sport schedule and scores scraper")
    ap.add_argument("--season", type=int, default=default_season(),
                    help="academic year start, e.g. 2026 for 2026-27 (default: auto)")
    ap.add_argument("--games", type=int, default=MAX_GAMES,
                    help="upcoming games to keep per team, per sport, including today (default: None for all)")
    ap.add_argument("--no-past", action="store_true",
                    help="skip the past-scores scan (upcoming schedules only; previous scores are kept)")
    ap.add_argument("--dump", action="store_true", help="save raw schedule-alt responses")
    ap.add_argument("--scan", action="store_true", help="skip schedule-alt and scan scoreboards")
    args = ap.parse_args()

    today = central_today()
    logger.info("=== Scraping %d sport(s) | Central date: %s | season %s -> %s ===",
                len(SPORTS), today, args.season, OUTPUT_DIR)
    start_time = time.time()

    config = load_config()
    prior_scores = read_existing_file(OUTPUT_SCORES_FILE).get("sports", {})

    results: Dict[str, Any] = {}
    for sport in SPORTS:
        has_prior = bool((prior_scores.get(sport["key"]) or {}).get("games"))
        try:
            results[sport["key"]] = collect_sport(
                sport, args.season, today, args.games, args.scan, args.dump,
                config.get(sport["key"]),
                want_past=not args.no_past,
                has_prior_scores=has_prior,
            )
        except Exception as e:
            logger.error("[%s] Failed to collect schedule and scores: %s", sport["name"], e)
            results[sport["key"]] = None

    write_outputs(results)
    logger.info("Finished in %.1fs", time.time() - start_time)


if __name__ == "__main__":
    main()
