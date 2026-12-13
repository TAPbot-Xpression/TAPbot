#!/usr/bin/env python3
"""
scrapers/basketball/game_logs.py   (saved as game_logs_v2.txt - paste over the whole game_logs.py)

Game-by-game stats for the basketball scraper. Imported by scrape_basketball.py.

Only TWO teams per gender get a game log each run:
  1. St. Thomas                     (role "st_thomas")
  2. St. Thomas' next HOME opponent (role "next_home_opponent")

The next home opponent is read from docs/schedulers/all_schedules.json (written by
scrapers/schedules/scrape_schedules.py). It is re-evaluated on every run, so back-to-back
home games roll over by themselves: once a game's date has passed, the next "VS" (home)
game becomes the target.

Each target team's JSON gets:
    "game_log_role":  "st_thomas" | "next_home_opponent",
    "games_status":   "ok" | "partial" | "not_found" | "layout_changed" | "kept_previous",
    "games": [
      {
        "date": "2026-11-02", "opponent": "Presbyterian", "home_away": "away" | "home" | "",
        "result": "W" | "L", "ot": false, "score": "87-78",
        "boxscore_url": "https://.../boxscore/10284",
        "team": {pts, fgm, fga, fg3m, fg3a, ftm, fta, oreb, dreb, reb, pf, ast, to, blk, stl,
                 pts_1h, pts_2h, pts_ot},
        "opp":  { same keys } | null        # null if the box score could not be read
      }, ...
    ]

Completed games never change, so box scores already stored in the previous JSON are reused
and only NEW games trigger a box-score fetch.

v2: the Game-By-Game table is read BY COLUMN NAME, so both Sidearm layouts work:
  - "new style" (St. Thomas):  Opponent Date Score W/L PTS AVG FGM/A PCT 3FG/A PCT FTM/A PCT ...
  - "old style" (UCSD, Green Bay): Opponent Date Score W/L FGM/A PCT 3FG/A PCT FTM/A PCT ... PTS AVG
The box-score line score ("Team 1 2 Total Records") is also read for both layouts.
"""
from __future__ import annotations

import asyncio
import difflib
import json
import logging
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin

from bs4 import BeautifulSoup

logger = logging.getLogger("basketball_scraper")

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[1] if len(SCRIPT_DIR.parents) >= 2 else SCRIPT_DIR
SCHEDULE_PATH = REPO_ROOT / "docs" / "schedulers" / "all_schedules.json"

HOME_TEAM_SLUGS = {"men": "st_thomas_men", "women": "st_thomas_women"}
SCHEDULE_SPORT_KEYS = {"men": "mens_basketball", "women": "womens_basketball"}
BOXSCORE_CONCURRENCY = 3

# Filled by resolve_game_log_roles(); written into last_scan.json so graphics / people can see
# which opponent file is "live". Mutated in place (never reassigned) so imports stay valid.
GAME_LOG_TARGETS: Dict[str, Dict[str, Any]] = {}

# The table is recognised by its first four headers, then columns are looked up by name.
GAME_LOG_LEAD_HEADERS = ["opponent", "date", "score", "w/l"]
# Every one of these must exist (lower-cased). "pct" and "avg" repeat, so they are not used.
GAME_LOG_REQUIRED = {
    "opponent", "date", "score", "w/l", "fgm/a", "3fg/a", "ftm/a",
    "off", "def", "tot", "pf", "ast", "to", "blk", "stl", "pts",
}

FetchHtml = Callable[[str], Awaitable[Optional[str]]]


# -- Small helpers ------------------------------------------------------------------------
def _today() -> date:
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/Chicago")).date()
    except Exception:
        return datetime.now().date()


def _txt(cell: Any) -> str:
    return re.sub(r"\s+", " ", cell.get_text(" ", strip=True)).strip()


def _i(s: Any) -> Optional[int]:
    m = re.search(r"-?\d+", str(s or "").replace(",", ""))
    return int(m.group()) if m else None


def _ma(s: Any) -> Tuple[Optional[int], Optional[int]]:
    m = re.match(r"^\s*(\d+)\s*-\s*(\d+)\s*$", str(s or ""))
    return (int(m.group(1)), int(m.group(2))) if m else (None, None)


def _score_parts(score: str) -> Tuple[Optional[int], Optional[int]]:
    m = re.match(r"^\s*(\d+)\s*-\s*(\d+)", str(score or ""))
    return (int(m.group(1)), int(m.group(2))) if m else (None, None)


# -- Schedule: who is the next home opponent? ---------------------------------------------
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def parse_schedule_date(text: str, today: date) -> Optional[date]:
    """Schedule dates look like 'Dec. 12' (no year). Season runs Jul-Jun."""
    t = (text or "").strip()
    try:
        return date.fromisoformat(t[:10])
    except Exception:
        pass
    m = re.match(r"^([A-Za-z]{3})[A-Za-z]*\.?\s+(\d{1,2})\b", t)
    if not m:
        return None
    mon = _MONTHS.get(m.group(1).lower())
    if not mon:
        return None
    season_start = today.year if today.month >= 7 else today.year - 1
    year = season_start if mon >= 7 else season_start + 1
    try:
        return date(year, mon, int(m.group(2)))
    except ValueError:
        return None


def next_home_opponent(gender: str, schedule_path: Path = SCHEDULE_PATH,
                       today: Optional[date] = None) -> Optional[Dict[str, str]]:
    """First home ('VS') game dated today or later. Today's game still counts until tomorrow's run."""
    today = today or _today()
    try:
        data = json.loads(Path(schedule_path).read_text(encoding="utf-8"))
        games = data["sports"][SCHEDULE_SPORT_KEYS[gender]]["games"]
    except Exception as e:
        logger.warning(f"[game logs] Could not read {gender} schedule: {e!r}")
        return None
    for g in games:
        if str(g.get("home_away", "")).strip().upper() not in ("VS", "HOME"):
            continue
        d = parse_schedule_date(str(g.get("date", "")), today)
        if d is None or d < today:      # skips "TBD" and games already played
            continue
        return {"opponent": str(g.get("opponent", "")), "date": d.isoformat(),
                "game_id": str(g.get("game_id", ""))}
    return None


def norm_team(name: str) -> str:
    """'Arkansas St.' / 'Arkansas State' / 'Omaha (NE)' -> comparable lowercase key."""
    s = (name or "").lower().replace("&", "and")
    s = re.sub(r"\(.*?\)", "", s)
    s = re.sub(r"[^a-z0-9. ]", " ", s).strip()
    s = re.sub(r"\bst\.?$", "state", s)          # trailing 'St.' = State ('St. Olaf' untouched)
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def match_opponent_slug(gender: str, opponent: str, teams: List[Dict[str, Any]],
                        non_conf_cfg: Dict[str, Dict[str, str]],
                        non_conf_slugs: Dict[str, str]) -> Optional[str]:
    """Map a schedule opponent name to a Summit team slug or the Non-Conf slot slug."""
    n = norm_team(opponent)
    if not n:
        return None
    for cfg in teams:
        if cfg["slug"] != HOME_TEAM_SLUGS[gender] and norm_team(cfg["name"]) == n:
            return cfg["slug"]
    slot_name = norm_team((non_conf_cfg.get(gender) or {}).get("name", ""))
    if slot_name and (slot_name == n or difflib.SequenceMatcher(None, slot_name, n).ratio() >= 0.92):
        return non_conf_slugs[gender]
    return None


def resolve_game_log_roles(team_groups: List[Tuple[str, List[Dict[str, Any]]]],
                           non_conf_cfg: Dict[str, Dict[str, str]],
                           non_conf_slugs: Dict[str, str]) -> Dict[str, str]:
    """Return {slug: role} for this run and refresh GAME_LOG_TARGETS."""
    roles: Dict[str, str] = {}
    GAME_LOG_TARGETS.clear()
    today = _today()
    for gender, teams in team_groups:
        home_slug = HOME_TEAM_SLUGS[gender]
        roles[home_slug] = "st_thomas"
        info: Dict[str, Any] = {"st_thomas": home_slug, "next_home_opponent": None}
        nxt = next_home_opponent(gender, SCHEDULE_PATH, today)
        if not nxt:
            logger.info(f"[game logs] {gender}: no upcoming home game found; St. Thomas only")
        else:
            slug = match_opponent_slug(gender, nxt["opponent"], teams, non_conf_cfg, non_conf_slugs)
            info["next_home_opponent"] = {**nxt, "slug": slug,
                                          "status": "matched" if slug else "unmatched"}
            if slug:
                roles[slug] = "next_home_opponent"
                logger.info(f"[game logs] {gender}: next home opponent {nxt['opponent']} "
                            f"({nxt['date']}) -> {slug}")
            else:
                logger.warning(
                    f"[game logs] {gender}: next home opponent '{nxt['opponent']}' ({nxt['date']}) is "
                    f"not a Summit team and is not in non_conf_config.json -> no opponent game log. "
                    f"Update the '{gender}' slot in scrapers/basketball/non_conf_config.json.")
        GAME_LOG_TARGETS[gender] = info
    return roles


# -- Game-By-Game table (on the stats page we already download) ---------------------------
def _find_game_log_table(soup: BeautifulSoup) -> Tuple[Optional[Any], Dict[str, int], str]:
    """Return (table, {header_name: column_index}, status)."""
    candidate = None
    for table in soup.find_all("table"):
        first = table.find("tr")
        if not first:
            continue
        hdr = [_txt(c).lower() for c in first.find_all(["th", "td"])]
        if hdr[:4] != GAME_LOG_LEAD_HEADERS:
            continue
        cap = table.find("caption")
        cap_txt = _txt(cap).lower() if cap else ""
        if "opponents" in cap_txt or "comparison" in cap_txt:
            continue        # the Opponents table has the very same headers as the Team table
        idx: Dict[str, int] = {}
        for i, h in enumerate(hdr):
            idx.setdefault(h, i)             # first "pct" / "avg" wins; we never use those
        if GAME_LOG_REQUIRED.issubset(idx):
            return table, idx, "ok"
        candidate = candidate or table
    return (candidate, {}, "layout_changed") if candidate else (None, {}, "not_found")


def _parse_date(text: str) -> str:
    for fmt in ("%m/%d/%y", "%m/%d/%Y"):
        try:
            return datetime.strptime(text.strip(), fmt).date().isoformat()
        except ValueError:
            continue
    return text


def parse_game_log_table(soup: BeautifulSoup, stats_url: str) -> Tuple[List[Dict[str, Any]], str]:
    table, idx, status = _find_game_log_table(soup)
    if status != "ok":
        return [], status
    need = max(idx[k] for k in GAME_LOG_REQUIRED) + 1
    games: List[Dict[str, Any]] = []
    for tr in table.find_all("tr")[1:]:
        cells = tr.find_all(["td", "th"])
        if len(cells) < need:
            continue
        t = [_txt(c) for c in cells]

        def col(name: str) -> str:
            return t[idx[name]]

        if col("opponent").lower() in ("total", "totals", "opponent", "opponents"):
            continue
        # Skip season-total rows (score is "-") and games not played yet (no score).
        if not re.match(r"^\d+\s*-\s*\d+", col("score")):
            continue
        m = re.match(r"^(at|vs\.?|@)\s+(.*)$", col("opponent"), re.I)
        home_away = ""
        if m:
            home_away = "away" if m.group(1).lower() in ("at", "@") else "home"
        link = cells[idx["opponent"]].find("a", href=True)
        opp_name = _txt(link) if link else (m.group(2) if m else col("opponent"))
        wl = col("w/l")
        rm = re.match(r"^([WLT])\b", wl)
        fgm, fga = _ma(col("fgm/a"))
        f3m, f3a = _ma(col("3fg/a"))
        ftm, fta = _ma(col("ftm/a"))
        games.append({
            "date": _parse_date(col("date")),
            "opponent": opp_name,
            "home_away": home_away,
            "result": rm.group(1) if rm else wl,
            "ot": "OT" in (wl + " " + col("score")).upper(),
            "score": col("score"),
            "boxscore_url": urljoin(stats_url, link["href"]) if link else "",
            "team": {
                "pts": _i(col("pts")), "fgm": fgm, "fga": fga, "fg3m": f3m, "fg3a": f3a,
                "ftm": ftm, "fta": fta, "oreb": _i(col("off")), "dreb": _i(col("def")),
                "reb": _i(col("tot")), "pf": _i(col("pf")), "ast": _i(col("ast")),
                "to": _i(col("to")), "blk": _i(col("blk")), "stl": _i(col("stl")),
            },
            "opp": None,
        })
    return games, ("ok" if games else "not_found")


# -- Box score (opponent side + 1H / 2H / OT points) --------------------------------------
def _totals_from_cells(cells: List[str]) -> Optional[Dict[str, Optional[int]]]:
    idx = next((i for i, c in enumerate(cells) if re.match(r"^\d+\s*-\s*\d+$", c)), None)
    if idx is None or len(cells) < idx + 11:
        return None
    fgm, fga = _ma(cells[idx])
    f3m, f3a = _ma(cells[idx + 1])
    ftm, fta = _ma(cells[idx + 2])
    oreb, dreb = _ma(cells[idx + 3])
    return {
        "pts": _i(cells[idx + 10]), "fgm": fgm, "fga": fga, "fg3m": f3m, "fg3a": f3a,
        "ftm": ftm, "fta": fta, "oreb": oreb, "dreb": dreb, "reb": _i(cells[idx + 4]),
        "pf": _i(cells[idx + 5]), "ast": _i(cells[idx + 6]), "to": _i(cells[idx + 7]),
        "blk": _i(cells[idx + 8]), "stl": _i(cells[idx + 9]),
    }


def parse_boxscore(html: str, team_pts: Optional[int], opp_pts: Optional[int]
                   ) -> Optional[Tuple[Dict[str, Optional[int]], Dict[str, Optional[int]]]]:
    """
    Returns (our_extra, opp_stats):
      our_extra = {pts_1h, pts_2h, pts_ot};  opp_stats = full stat dict + the same 3 keys.
    Sides are matched by final score (no ties in basketball), so home/away order doesn't matter.
    """
    soup = BeautifulSoup(html, "html.parser")

    side_totals: List[Dict[str, Optional[int]]] = []
    for table in soup.find_all("table"):
        first = table.find("tr")
        if not first or "orb-drb" not in " ".join(_txt(c).lower() for c in first.find_all(["th", "td"])):
            continue
        for tr in table.find_all("tr"):
            cells = [_txt(c) for c in tr.find_all(["td", "th"])]
            if any(c.lower() in ("totals", "total") for c in cells[:2]):
                parsed = _totals_from_cells(cells)
                if parsed:
                    side_totals.append(parsed)
                break

    ours = next((s for s in side_totals if s["pts"] == team_pts), None)
    theirs = next((s for s in side_totals if s["pts"] == opp_pts and s is not ours), None)
    if not ours or not theirs:
        return None

    def halves(final_pts: Optional[int]) -> Dict[str, Optional[int]]:
        # Line score: header "Team | 1 | 2 | (OT...) | Total | Records(old style only)".
        # Old style prefixes the winner's name with "Winner" and ends with a text record cell,
        # so take the run of purely numeric cells after the team name.
        for table in soup.find_all("table"):
            first = table.find("tr")
            if not first or _txt(first.find(["th", "td"])).lower() != "team":
                continue
            for tr in table.find_all("tr")[1:]:
                cells = [_txt(c) for c in tr.find_all(["td", "th"])]
                vals: List[int] = []
                for c in cells[1:]:
                    if re.fullmatch(r"\d+", c):
                        vals.append(int(c))
                    else:
                        break
                if len(vals) >= 3 and vals[-1] == final_pts:
                    return {"pts_1h": vals[0], "pts_2h": vals[1],
                            "pts_ot": vals[-1] - vals[0] - vals[1]}
        return {"pts_1h": None, "pts_2h": None, "pts_ot": None}

    our_extra = halves(team_pts)
    opp_stats = {**theirs, **halves(opp_pts)}
    return our_extra, opp_stats


# -- Entry point used by scrape_single_team -----------------------------------------------
async def collect_game_log(fetch_html: FetchHtml, stats_html: Optional[str], stats_url: str,
                           previous_games: Optional[List[Dict[str, Any]]],
                           label: str) -> Tuple[List[Dict[str, Any]], str]:
    if not stats_html:
        return [], "not_found"
    soup = BeautifulSoup(stats_html, "html.parser")
    games, status = parse_game_log_table(soup, stats_url)
    if status != "ok":
        logger.warning(f"[{label}] Game-By-Game table: {status}")
        return [], status

    cache = {g["boxscore_url"]: g for g in (previous_games or [])
             if g.get("boxscore_url") and g.get("opp")}
    sem = asyncio.Semaphore(BOXSCORE_CONCURRENCY)

    async def enrich(g: Dict[str, Any]) -> None:
        url = g.get("boxscore_url")
        if not url:
            return
        cached = cache.get(url)
        if cached:                                   # finished games never change
            g["opp"] = cached["opp"]
            g["team"].update({k: v for k, v in cached["team"].items() if k.startswith("pts_") and k != "pts"})
            return
        async with sem:
            html = await fetch_html(url)
        if not html:
            logger.warning(f"[{label}] box score fetch returned nothing: {url}")
            return
        us, them = _score_parts(g["score"])
        try:
            parsed = parse_boxscore(html, us, them)
        except Exception as e:
            logger.warning(f"[{label}] box score parse error {url}: {e!r}")
            return
        if not parsed:
            logger.warning(f"[{label}] box score: no matching Totals rows for {us}-{them}: {url}")
            return
        g["team"].update(parsed[0])
        g["opp"] = parsed[1]

    await asyncio.gather(*(enrich(g) for g in games))

    missing = sum(1 for g in games if g["opp"] is None)
    logger.info(f"[{label}] game log: {len(games)} games, {len(games) - missing} with box-score detail")
    return games, ("ok" if missing == 0 else "partial")
