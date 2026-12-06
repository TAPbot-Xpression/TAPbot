#!/usr/bin/env python3
"""
St. Thomas (MN) Multi-Sport Unified Schedule & Score Scraper:
Football, Volleyball, Baseball, Softball, Men's Basketball, Women's Basketball,
Men's Hockey, Women's Hockey, Men's Soccer, Women's Soccer.

Outputs:
  1. Upcoming Schedules: 'docs/schedulers/all_schedules.json'
  2. Past Game Scores:    'docs/schedulers/all_scores.json'
  3. Telemetry / Status:  'docs/schedulers/last_scan.json'

Features & Logic:
  1. Upcoming Schedules ('all_schedules.json'):
     - Pulls next 9 upcoming games from TODAY forward (Central Time / UTC -06:00, >= today).
     - Identifies next opponent (including today's opponent) and pulls their upcoming schedule.
  2. Past Scores ('all_scores.json'):
     - Pulls all completed past games (< today) with final scores, outcome (W/L/T),
       score line, and opponent details for St. Thomas.
     - Also resolves that same next opponent and extracts their previously played games/scores.
  3. Automatic Scoreboard Scanning Fallbacks:
     - Football: weekly scoreboard scanning (weeks 01-16).
     - Other sports: daily scoreboard scanning across season windows.
  4. Formats ranked opponents with XPression superscript tags: '{SUP}14{}Opponent Name'.
  5. Config overrides: specify opponent override per sport in config_all.txt (or fallback config.txt).
  6. Dual-timestamp tracking with anti-churn comparison and empty-data safeguards.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("schedule_scraper")

# ---------- CONFIG ----------
BASE_URL = "https://ncaa-api.henrygd.me"   # swap for self-hosted URL if applicable
TEAM_SEO = "st-thomas-mn"
TEAM_NAME = "St. Thomas (MN)"
MAX_GAMES = 9                              # upcoming games to keep PER TEAM, PER SPORT (including today)
DELAY = 0.35                               # public API limit: 3 requests/sec (~0.33s interval)

# Timezone definition (Central Time / UTC -06:00)
try:
    from zoneinfo import ZoneInfo
    CENTRAL = ZoneInfo("America/Chicago")
except Exception:
    CENTRAL = timezone(timedelta(hours=-6))


def central_today() -> date:
    """Returns today's date strictly in Central Time (UTC -06:00)."""
    return datetime.now(CENTRAL).date()


# Dynamic paths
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
CONFIG_FILE = SCRIPT_DIR / "config_all.txt"               # primary override file
CONFIG_FALLBACK = SCRIPT_DIR / "config.txt"              # fallback if config_all.txt isn't present

# Complete Sport Matrix (All Campuses + Women's Hockey)
SPORTS = [
    # Fall / North Campus
    {"key": "football",           "name": "Football",           "path": "football",         "division": "fcs",
     "scan": "week", "weeks": range(1, 17), "alt_year_offset": 0},
    {"key": "volleyball",         "name": "Volleyball",         "path": "volleyball-women", "division": "d1",
     "scan": "date", "start": (8, 15, 0), "end": (12, 25, 0), "alt_year_offset": 0},
    {"key": "mens_soccer",        "name": "Men's Soccer",       "path": "soccer-men",       "division": "d1",
     "scan": "date", "start": (8, 15, 0), "end": (12, 20, 0), "alt_year_offset": 0},
    {"key": "womens_soccer",      "name": "Women's Soccer",     "path": "soccer-women",     "division": "d1",
     "scan": "date", "start": (8, 15, 0), "end": (12, 10, 0), "alt_year_offset": 0},

    # Winter / Ice Hockey & Basketball
    {"key": "mens_hockey",        "name": "Men's Hockey",       "path": "icehockey-men",    "division": "d1",
     "scan": "date", "start": (10, 1, 0), "end": (4, 15, 1), "alt_year_offset": 0},
    {"key": "womens_hockey",      "name": "Women's Hockey",     "path": "icehockey-women",  "division": "d1",
     "scan": "date", "start": (9, 20, 0), "end": (4, 15, 1), "alt_year_offset": 0},
    {"key": "mens_basketball",    "name": "Men's Basketball",   "path": "basketball-men",   "division": "d1",
     "scan": "date", "start": (11, 1, 0), "end": (3, 31, 1), "alt_year_offset": 0},
    {"key": "womens_basketball",  "name": "Women's Basketball", "path": "basketball-women", "division": "d1",
     "scan": "date", "start": (11, 1, 0), "end": (3, 31, 1), "alt_year_offset": 0},

    # Spring / Diamond Sports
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
    """GET an API path with backoff retry and active rate-limiting."""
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
    score_raw = t.get("score") or t.get("currentScore") or t.get("finalScore")
    return {
        "name": t.get("nameShort") or names.get("short") or t.get("nameFull") or names.get("full"),
        "seo": t.get("seoname") or names.get("seo"),
        "home": t.get("isHome"),
        "rank": rank,
        "score": to_int(score_raw) if score_raw is not None else None,
        "winner": t.get("winner") or t.get("isWinner"),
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


def build_entry(rec: Dict[str, Any], me: Dict[str, Any]) -> Dict[str, Any]:
    other = next((t for t in rec["teams"] if t is not me), {"name": None, "rank": None, "score": None, "winner": None})

    if me.get("home") is True:
        home_away = "VS"
    elif me.get("home") is False:
        home_away = "AT"
    else:
        home_away = None

    my_score = me.get("score")
    opp_score = other.get("score")

    # Determine outcome
    outcome = None
    if my_score is not None and opp_score is not None:
        if my_score > opp_score or me.get("winner") is True:
            outcome = "W"
        elif my_score < opp_score or other.get("winner") is True:
            outcome = "L"
        else:
            outcome = "T"

    score_display = f"{my_score}-{opp_score}" if my_score is not None and opp_score is not None else None

    game_date = rec["gdate"]
    return {
        "game_id": rec["id"],
        "date": format_date(game_date) if game_date else str(rec["date"]),
        "home_away": home_away,
        "opponent": format_xpression_name(other.get("name"), other.get("rank")),
        "my_score": my_score,
        "opp_score": opp_score,
        "outcome": outcome,
        "score": score_display,
        "_date": game_date,
        "_epoch": rec["epoch"] or 0,
    }


def next_games(games: List[Dict[str, Any]], today: date, limit: int) -> List[Dict[str, Any]]:
    """Keeps upcoming games happening today and in the future (>= today)."""
    keep = [g for g in games if g.get("_date") is None or g["_date"] >= today]
    keep.sort(key=lambda g: (g.get("_date") or date.max, g.get("_epoch") or 0))
    return keep[:limit]


def past_games(games: List[Dict[str, Any]], today: date) -> List[Dict[str, Any]]:
    """Keeps completed/past games happening strictly before today (< today or has final scores)."""
    keep = [g for g in games if g.get("_date") is not None and g["_date"] < today]
    # Chronological sort (oldest to newest)
    keep.sort(key=lambda g: (g.get("_date") or date.min, g.get("_epoch") or 0))
    return keep


def games_for(records: List[Dict[str, Any]], match: Callable[[Dict[str, Any]], bool], today: date, limit: int) -> List[Dict[str, Any]]:
    entries = []
    for rec in records:
        me = next((t for t in rec["teams"] if match(t)), None)
        if me is not None:
            entries.append(build_entry(rec, me))
    return next_games(entries, today, limit)


def scores_for(records: List[Dict[str, Any]], match: Callable[[Dict[str, Any]], bool], today: date) -> List[Dict[str, Any]]:
    entries = []
    for rec in records:
        me = next((t for t in rec["teams"] if match(t)), None)
        if me is not None:
            entries.append(build_entry(rec, me))
    return past_games(entries, today)


# ---------- Opponent Lookup ----------
def matcher_for_team(team: Dict[str, Any]) -> Callable[[Dict[str, Any]], bool]:
    seo, nm = team.get("seo"), _norm(team.get("name"))
    if seo:
        return lambda t: t.get("seo") == seo
    return lambda t: _norm(t.get("name")) == nm


def matcher_for_name(text: str) -> Callable[[Dict[str, Any]], bool]:
    target = _norm(text)
    return lambda t: _norm(t.get("name")) == target or _norm(display_name(t.get("name"))) == target


def pick_opponent(records: List[Dict[str, Any]], today: date, override: Optional[str], warn: bool = False) -> Optional[Dict[str, Any]]:
    st_recs = [r for r in records
               if any(is_st_thomas(t) for t in r["teams"])
               and (r["gdate"] is None or r["gdate"] >= today)]
    st_recs.sort(key=lambda r: (r["gdate"] or date.max, r["epoch"] or 0))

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
                logger.warning("[%s] '%s' matches multiple teams (%s). Using %s.",
                               override, override, ", ".join(sorted(seos)), chosen["seo"])
            return chosen
        return teams[0]

    for rec in st_recs:
        opp = next((t for t in rec["teams"] if not is_st_thomas(t)), None)
        if opp:
            return opp
    return None


def is_enough(records: List[Dict[str, Any]], today: date, limit: int, override: Optional[str]) -> bool:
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


def scan_dates(sport: Dict[str, Any], season: int, today: date, limit: int, records: Dict[str, Any], override: Optional[str]) -> None:
    start, end = scan_window(sport, season)
    # Start scanning from today forward for upcoming matches
    day = max(today, start)

    if day > end:
        logger.debug("[%s] Season window (%s to %s) is completed.", sport["name"], start, end)
        return

    # Skip aggressive scanning if we're more than 60 days before season starts
    if today < start - timedelta(days=60):
        logger.debug("[%s] Far out of season (starts %s). Skipping deep daily scan.", sport["name"], start)
        return

    total = (end - day).days + 1
    i = 0
    while day <= end:
        i += 1
        path = f"/scoreboard/{sport['path']}/{sport['division']}/{day:%Y/%m/%d}/all-conf"
        try:
            data = get_json(path)
        except Exception as e:
            logger.debug("[%s] %s: failed (%s)", sport["name"], day, e)
            data = None

        if data:
            for rec in extract_games(data):
                records[rec["id"]] = rec
            if is_enough(list(records.values()), today, limit, override):
                break
        day += timedelta(days=1)


def scan_weeks(sport: Dict[str, Any], season: int, today: date, limit: int, records: Dict[str, Any], override: Optional[str]) -> None:
    for week in sport["weeks"]:
        path = f"/scoreboard/{sport['path']}/{sport['division']}/{season}/{week:02d}/all-conf"
        try:
            data = get_json(path)
        except Exception as e:
            logger.debug("[%s] week %d: failed (%s)", sport["name"], week, e)
            data = None
        if data:
            for rec in extract_games(data):
                records[rec["id"]] = rec
            if is_enough(list(records.values()), today, limit, override):
                break


def collect_sport(
    sport: Dict[str, Any],
    season: int,
    today: date,
    limit: int,
    scan_only: bool,
    dump: bool,
    override: Optional[str]
) -> Dict[str, Any]:
    records: Dict[str, Any] = {}
    logger.info("Processing %s...", sport["name"])

    if not scan_only:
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
        except Exception as e:
            logger.debug("[%s] schedule-alt failed: %s", sport["name"], e)

    recs_list = list(records.values())
    if not is_enough(recs_list, today, limit, override):
        if sport.get("scan") == "week":
            scan_weeks(sport, season, today, limit, records, override)
        else:
            scan_dates(sport, season, today, limit, records, override)

    recs = list(records.values())

    # 1. Upcoming Games (for all_schedules.json)
    st_upcoming = games_for(recs, is_st_thomas, today, limit)

    # 2. Past Scores (for all_scores.json)
    st_past = scores_for(recs, is_st_thomas, today)

    # 3. Next Opponent Resolution (upcoming opponent for both next games and past scores)
    source = "config" if override else "auto"
    opp = pick_opponent(recs, today, override, warn=True)

    if opp is None:
        note = (f"'{override}' was not found in the API data." if override
                else "No upcoming St. Thomas game, so there is no opponent to look up.")
        opp_upcoming_block = {"team": override or "", "source": source, "game_count": 0, "games": [], "note": note}
        opp_past_block = {"team": override or "", "source": source, "game_count": 0, "games": [], "note": note}
    else:
        opp_matcher = matcher_for_team(opp)
        opp_upcoming_games = games_for(recs, opp_matcher, today, limit)
        opp_past_games = scores_for(recs, opp_matcher, today)

        formatted_opp_name = format_xpression_name(opp.get("name"), opp.get("rank"))
        opp_upcoming_block = {
            "team": formatted_opp_name,
            "source": source,
            "game_count": len(opp_upcoming_games),
            "games": opp_upcoming_games,
        }
        opp_past_block = {
            "team": formatted_opp_name,
            "source": source,
            "game_count": len(opp_past_games),
            "games": opp_past_games,
        }

    opp_name = opp_upcoming_block.get("team") or "None"
    logger.info(f"[{sport['name']}] Upcoming: {len(st_upcoming)} game(s), Past Scores: {len(st_past)} game(s) | Opponent: {opp_name} (Past: {opp_past_block['game_count']} game(s), Next: {opp_upcoming_block['game_count']} game(s))")

    return {
        "upcoming_games": st_upcoming,
        "past_scores": st_past,
        "opponent_upcoming": opp_upcoming_block,
        "opponent_past": opp_past_block,
        "success": bool(st_upcoming or st_past or recs)
    }


# ---------- Config & Output ----------
def load_config() -> Dict[str, str]:
    cfg_file = CONFIG_FILE if CONFIG_FILE.exists() else CONFIG_FALLBACK
    cfg = {}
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


def _strip_volatile(d: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in d.items() if k not in ("last_scan", "last_updated", "updated_at", "generated_at")}


def write_run_status(sport: str, last_scan_ts: str, last_updated_ts: str, sports_updated: List[str]) -> None:
    """Writes docs/schedulers/last_scan.json for Hub Site health cards."""
    payload = {
        "sport": sport,
        "last_scan": last_scan_ts,
        "last_updated": last_updated_ts,
        "teams_updated": sports_updated,
    }
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    status_path = OUTPUT_DIR / RUN_STATUS_FILE
    status_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    logger.info(f"Run status written to {RUN_STATUS_FILE}: {len(sports_updated)} sport(s) updated this run")


def write_outputs(results: Dict[str, Any]) -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc).isoformat()

    # 1. ── Write all_schedules.json ──
    existing_schedules = read_existing_file(OUTPUT_SCHEDULES_FILE)
    existing_sched_sports = existing_schedules.get("sports", {})

    sched_sports_out = {}
    sched_sports_updated = []

    for sport in SPORTS:
        s_key = sport["key"]
        res = results.get(s_key)
        old_data = existing_sched_sports.get(s_key)

        # Safeguard: preserve last known good data if scrape failed completely
        if (not res or (len(res.get("upcoming_games", [])) == 0 and not res.get("success", True))) and old_data:
            logger.warning(f"[{sport['name']}] Failed to fetch fresh upcoming schedule — preserving previous good data")
            sched_sports_out[s_key] = old_data
            continue

        if not res:
            res = {"upcoming_games": [], "opponent_upcoming": {"team": "", "source": "auto", "game_count": 0, "games": []}}

        opp_sched = res.get("opponent_upcoming") or {}
        opp_sched["games"] = strip(opp_sched.get("games", []))
        new_sched_data = {
            "name": sport["name"],
            "game_count": len(res.get("upcoming_games", [])),
            "games": strip(res.get("upcoming_games", [])),
            "opponent_schedule": opp_sched,
        }
        sched_sports_out[s_key] = new_sched_data

        if old_data is None or _strip_volatile(old_data) != _strip_volatile(new_sched_data):
            sched_sports_updated.append(s_key)

    schedules_payload = {
        "last_scan": now,
        "last_updated": now,
        "updated_at": now,
        "generated_at": now,
        "team": TEAM_NAME,
        "sports": sched_sports_out,
    }

    if existing_schedules and _strip_volatile(existing_schedules) == _strip_volatile(schedules_payload):
        prev_updated = (
            existing_schedules.get("last_updated")
            or existing_schedules.get("updated_at")
            or existing_schedules.get("generated_at")
            or now
        )
        schedules_payload["last_updated"] = prev_updated
        schedules_payload["updated_at"] = prev_updated
        schedules_payload["generated_at"] = prev_updated
        final_sched_updated = prev_updated
        logger.info(f"Schedules unchanged — updated last_scan ({now[:16]})")
    else:
        final_sched_updated = now
        logger.info(f"Fresh schedules found! Updated last_updated ({now[:16]}) across {len(sched_sports_updated)} sport(s)")

    tmp_sched = OUTPUT_SCHEDULES_FILE.with_suffix(".tmp")
    tmp_sched.write_text(json.dumps(schedules_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp_sched, OUTPUT_SCHEDULES_FILE)

    # 2. ── Write all_scores.json ──
    existing_scores = read_existing_file(OUTPUT_SCORES_FILE)
    existing_score_sports = existing_scores.get("sports", {})

    score_sports_out = {}
    score_sports_updated = []

    for sport in SPORTS:
        s_key = sport["key"]
        res = results.get(s_key)
        old_data = existing_score_sports.get(s_key)

        # Safeguard: preserve last known good data if scrape failed completely
        if (not res or (len(res.get("past_scores", [])) == 0 and not res.get("success", True))) and old_data:
            logger.warning(f"[{sport['name']}] Failed to fetch fresh past scores — preserving previous good data")
            score_sports_out[s_key] = old_data
            continue

        if not res:
            res = {"past_scores": [], "opponent_past": {"team": "", "source": "auto", "game_count": 0, "games": []}}

        opp_scores = res.get("opponent_past") or {}
        opp_scores["games"] = strip(opp_scores.get("games", []))
        new_score_data = {
            "name": sport["name"],
            "game_count": len(res.get("past_scores", [])),
            "games": strip(res.get("past_scores", [])),
            "opponent_scores": opp_scores,
        }
        score_sports_out[s_key] = new_score_data

        if old_data is None or _strip_volatile(old_data) != _strip_volatile(new_score_data):
            score_sports_updated.append(s_key)

    scores_payload = {
        "last_scan": now,
        "last_updated": now,
        "updated_at": now,
        "generated_at": now,
        "team": TEAM_NAME,
        "sports": score_sports_out,
    }

    if existing_scores and _strip_volatile(existing_scores) == _strip_volatile(scores_payload):
        prev_updated = (
            existing_scores.get("last_updated")
            or existing_scores.get("updated_at")
            or existing_scores.get("generated_at")
            or now
        )
        scores_payload["last_updated"] = prev_updated
        scores_payload["updated_at"] = prev_updated
        scores_payload["generated_at"] = prev_updated
        logger.info(f"Scores unchanged — updated last_scan ({now[:16]})")
    else:
        logger.info(f"Fresh scores found! Updated all_scores.json ({now[:16]}) across {len(score_sports_updated)} sport(s)")

    tmp_score = OUTPUT_SCORES_FILE.with_suffix(".tmp")
    tmp_score.write_text(json.dumps(scores_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp_score, OUTPUT_SCORES_FILE)

    # 3. ── Write last_scan.json ──
    combined_updated = sorted(set(sched_sports_updated + score_sports_updated))
    write_run_status("schedules_and_scores", now, final_sched_updated, combined_updated)


def main() -> None:
    ap = argparse.ArgumentParser(description="St. Thomas (MN) Unified multi-sport schedule and scores scraper")
    ap.add_argument("--season", type=int, default=default_season(),
                    help="academic year start, e.g. 2026 for 2026-27 (default: auto)")
    ap.add_argument("--games", type=int, default=MAX_GAMES,
                    help=f"upcoming games to keep per team, per sport (default: {MAX_GAMES})")
    ap.add_argument("--dump", action="store_true", help="save raw schedule-alt responses")
    ap.add_argument("--scan", action="store_true", help="skip schedule-alt and scan scoreboards")
    args = ap.parse_args()

    today = central_today()
    logger.info(f"=== Starting Scraping for {len(SPORTS)} Sport Schedule(s) & Scores (Central Date: {today}) -> {OUTPUT_DIR} ===")
    start_time = time.time()

    config = load_config()
    results = {}
    for sport in SPORTS:
        try:
            results[sport["key"]] = collect_sport(
                sport, args.season, today, args.games, args.scan, args.dump, config.get(sport["key"])
            )
        except Exception as e:
            logger.error(f"[{sport['name']}] Failed to collect schedule and scores: {e}")
            results[sport["key"]] = None

    write_outputs(results)
    logger.info(f"Finished in {time.time() - start_time:.1f}s")


if __name__ == "__main__":
    main()
