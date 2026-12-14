#!/usr/bin/env python3
"""
scrapers/hockey/game_logs.py   (saved as game_logs_hockey.txt - save it as scrapers/hockey/game_logs.py)

Game-by-game stats for the hockey scraper. Imported by scrape_hockey.py.

Only TWO teams per gender get a game log each run:
  1. St. Thomas                     (role "st_thomas")
  2. St. Thomas' next HOME opponent (role "next_home_opponent")

The next home opponent is read from docs/schedulers/all_schedules.json (written by
scrapers/schedules/scrape_schedules.py) and re-evaluated on every run, so back-to-back home
series roll over by themselves. Schedule names carry ranking markup ("{SUP}10{}Western Michigan");
it is stripped before matching.

Each target team's JSON gets:
    "game_log_role": "st_thomas" | "next_home_opponent",
    "games_status":  "ok" | "partial" | "not_found" | "layout_changed" | "unsupported_style" | "kept_previous",
    "games": [
      {
        "date": "2026-10-09", "opponent": "Air Force", "home_away": "home" | "away" | "neutral" | "",
        "result": "W" | "L" | "T", "ot": false, "score": "1-5",
        "team": {g, a, pts, sh, pct, pn, pim, pp, shg, en, gw, gtg, ht, ua, blk},
        "opp":  { same keys } | null        # null if the Opponent view could not be read
      }, ...
    ]

Key meanings (Sidearm Game-By-Game columns):
    g=Goals a=Assists pts=Points sh=Shots pct=Shot % pn/pim=Penalties/Penalty minutes (NO/MIN)
    pp=Power-play goals shg=Short-handed goals en=Empty-net goals gw=Game-winning goal
    gtg=Game-tying goal ht=Hat tricks ua=Unassisted goals blk=Blocked shots

Where the data comes from:
  - "new" style (Sidearm Nuxt/Vue): Game-by-Game tab. The table shows the TEAM view; the
    "Team / Opponent / Comparison" dropdown is switched to "Opponent" to read what the other
    side did in each game. The "Score" column in this layout is just the team's goals.
  - "old" style (jQuery UI tabs): both "Game-By-Game Team Statistics" and "Game-By-Game Opponent
    Statistics" tables are already on the page. "Score" is "us-them".
  - "asu" (Arizona State iframe): not supported yet -> games_status "unsupported_style".

Two header cells are both called "SH": the first is Shots, the second is Short-handed goals.
"""
from __future__ import annotations

import difflib
import json
import logging
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup

logger = logging.getLogger("hockey_scraper")

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[1] if len(SCRIPT_DIR.parents) >= 2 else SCRIPT_DIR
SCHEDULE_PATH = REPO_ROOT / "docs" / "schedulers" / "all_schedules.json"

HOME_TEAM_SLUGS = {"men": "st_thomas_mhockey", "women": "st_thomas_whockey"}
SCHEDULE_SPORT_KEYS = {"men": "mens_hockey", "women": "womens_hockey"}
NON_CONF_SLUGS = {"men": "non_conf_mhockey", "women": "non_conf_whockey"}

# Filled by resolve_game_log_roles() / the scrape pipelines. Mutated in place, never reassigned,
# so "from game_logs import ..." in scrape_hockey.py keeps seeing the same objects.
GAME_LOG_TARGETS: Dict[str, Dict[str, Any]] = {}      # written into last_scan.json
GAME_LOG_ROLES: Dict[str, str] = {}                   # slug -> role
GAME_LOG_RESULTS: Dict[str, Tuple[List[Dict[str, Any]], str]] = {}   # slug -> (games, status)

REQUIRED = {"date", "opponent", "w/l", "g", "a", "pts", "sh", "pct", "no/min",
            "pp", "shg", "en", "gw", "gtg", "ht", "ua", "blk"}
STAT_KEYS = ["g", "a", "pts", "sh", "pct", "pn", "pim", "pp", "shg", "en", "gw", "gtg", "ht", "ua", "blk"]
_DATE_RE = re.compile(r"^\d{1,2}/\d{1,2}/\d{2,4}$")


# -- Small helpers ------------------------------------------------------------------------
def _today() -> date:
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/Chicago")).date()
    except Exception:
        return datetime.now().date()


def _txt(cell: Any) -> str:
    if cell is None:
        return ""
    return re.sub(r"\s+", " ", cell.get_text(" ", strip=True)).strip()


def _i(s: Any) -> Optional[int]:
    m = re.search(r"-?\d+", str(s or "").replace(",", ""))
    return int(m.group()) if m else None


def _f(s: Any) -> Optional[float]:
    m = re.search(r"-?\d*\.\d+|-?\d+", str(s or ""))
    return float(m.group()) if m else None


def _pair(s: Any) -> Tuple[Optional[int], Optional[int]]:
    """'5 - 10' or '3-6' -> (5, 10)."""
    m = re.match(r"^\s*(\d+)\s*-\s*(\d+)\s*$", str(s or ""))
    return (int(m.group(1)), int(m.group(2))) if m else (None, None)


def clean_label(name: str) -> str:
    """'{SUP}10{}Western Michigan' -> 'Western Michigan'."""
    return re.sub(r"\{sup\}.*?\{\}", "", name or "", flags=re.I).strip()


# -- Schedule: who is the next home opponent? ---------------------------------------------
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def parse_schedule_date(text: str, today: date) -> Optional[date]:
    """Schedule dates look like 'Jan. 8' (no year). Season runs Jul-Jun."""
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
    """First home ('VS') game dated today or later."""
    today = today or _today()
    try:
        data = json.loads(Path(schedule_path).read_text(encoding="utf-8"))
        games = data["sports"][SCHEDULE_SPORT_KEYS[gender]]["games"]
    except Exception as e:
        logger.warning(f"[game logs] Could not read {gender} hockey schedule: {e!r}")
        return None
    for g in games:
        if str(g.get("home_away", "")).strip().upper() not in ("VS", "HOME"):
            continue
        d = parse_schedule_date(str(g.get("date", "")), today)
        if d is None or d < today:          # skips "TBD" and games already played
            continue
        return {"opponent": clean_label(str(g.get("opponent", ""))), "date": d.isoformat(),
                "game_id": str(g.get("game_id", ""))}
    return None


def norm_team(name: str) -> str:
    """'Arizona St.' / 'Arizona State' / 'Miami (OH)' / '{SUP}2{}Providence' -> comparable key."""
    s = (name or "").lower().replace("&", "and")
    s = re.sub(r"\{sup\}.*?\{\}", " ", s)
    s = re.sub(r"\(.*?\)", "", s)
    s = re.sub(r"[^a-z0-9. ]", " ", s).strip()
    s = re.sub(r"\bst\.?$", "state", s)          # trailing 'St.' = State ('St. Cloud State' untouched)
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def match_opponent_slug(gender: str, opponent: str, teams: List[Dict[str, Any]],
                        non_conf: Optional[Dict[str, Any]]) -> Optional[str]:
    """Map a schedule opponent name to a conference team slug or the Non-Conf slot slug."""
    n = norm_team(opponent)
    if not n:
        return None
    for cfg in teams:
        if cfg["slug"] != HOME_TEAM_SLUGS[gender] and norm_team(cfg["name"]) == n:
            return cfg["slug"]
    slot_name = norm_team((non_conf or {}).get("name", ""))
    if slot_name and (slot_name == n or difflib.SequenceMatcher(None, slot_name, n).ratio() >= 0.92):
        return NON_CONF_SLUGS[gender]
    return None


def resolve_game_log_roles(teams_by_gender: Dict[str, List[Dict[str, Any]]],
                           non_conf_by_gender: Dict[str, Dict[str, Any]]) -> Dict[str, str]:
    """Fill GAME_LOG_ROLES / GAME_LOG_TARGETS for this run. Returns {slug: role}."""
    GAME_LOG_ROLES.clear()
    GAME_LOG_TARGETS.clear()
    GAME_LOG_RESULTS.clear()
    today = _today()
    for gender, teams in teams_by_gender.items():
        home_slug = HOME_TEAM_SLUGS[gender]
        GAME_LOG_ROLES[home_slug] = "st_thomas"
        info: Dict[str, Any] = {"st_thomas": home_slug, "next_home_opponent": None}
        nxt = next_home_opponent(gender, SCHEDULE_PATH, today)
        if not nxt:
            logger.info(f"[game logs] {gender}: no upcoming home game found; St. Thomas only")
        else:
            slug = match_opponent_slug(gender, nxt["opponent"], teams, non_conf_by_gender.get(gender))
            info["next_home_opponent"] = {**nxt, "slug": slug,
                                          "status": "matched" if slug else "unmatched"}
            if slug:
                GAME_LOG_ROLES[slug] = "next_home_opponent"
                logger.info(f"[game logs] {gender}: next home opponent {nxt['opponent']} "
                            f"({nxt['date']}) -> {slug}")
            else:
                logger.warning(
                    f"[game logs] {gender}: next home opponent '{nxt['opponent']}' ({nxt['date']}) is "
                    f"not an NCHC/WCHA team and is not the Non-Conf slot -> no opponent game log. "
                    f"Update the '{gender}' entry in scrapers/hockey/non_conf_config.json.")
        GAME_LOG_TARGETS[gender] = info
    return dict(GAME_LOG_ROLES)


# -- Game-By-Game table parsing -----------------------------------------------------------
def _header_info(table: Any) -> Optional[Tuple[List[Any], int, Dict[str, int]]]:
    """Find the real header row (the one with Date/Opponent/W/L/NO/MIN) and index columns by name."""
    trs = table.find_all("tr")
    for pos, tr in enumerate(trs[:4]):
        hdr = [_txt(c).lower() for c in tr.find_all(["th", "td"])]
        if not {"date", "opponent", "w/l", "no/min"} <= set(hdr):
            continue                            # group row ("Shots | Penalty | Goals") or other table
        idx: Dict[str, int] = {}
        sh_seen = 0
        for i, h in enumerate(hdr):
            if h == "sh":                       # 1st SH = shots, 2nd SH = short-handed goals
                idx["sh" if sh_seen == 0 else "shg"] = i
                sh_seen += 1
            else:
                idx.setdefault(h, i)
        return trs, pos, idx
    return None


def _parse_date(text: str) -> str:
    for fmt in ("%m/%d/%y", "%m/%d/%Y"):
        try:
            return datetime.strptime(text.strip(), fmt).date().isoformat()
        except ValueError:
            continue
    return text


def _view(table: Any) -> str:
    """'team' or 'opp'. Old style has captions; new style is told apart by its last row label."""
    cap = table.find("caption")
    c = _txt(cap).lower() if cap else ""
    if "opponent statistics" in c:
        return "opp"
    if "team statistics" in c:
        return "team"
    trs = table.find_all("tr")
    if not trs:
        return "team"
    last = " ".join(_txt(x) for x in trs[-1].find_all(["th", "td"])[:2]).lower()
    # Team view ends with an "Opponent(s)" summary row; the Opponent view ends with the team's name.
    return "team" if "opponent" in last else "opp"


def parse_gbg_table(table: Any, style: str) -> Tuple[List[Dict[str, Any]], str]:
    info = _header_info(table)
    if not info:
        return [], "not_found"
    trs, pos, idx = info
    if not REQUIRED <= set(idx):
        return [], "layout_changed"
    need = max(idx[k] for k in REQUIRED) + 1
    rows: List[Dict[str, Any]] = []
    for tr in trs[pos + 1:]:
        cells = tr.find_all(["td", "th"])
        if len(cells) < need:
            continue
        t = [_txt(c) for c in cells]
        if not _DATE_RE.match(t[idx["date"]]):
            continue                            # Total / Opponent summary rows
        wl = t[idx["w/l"]]
        rm = re.match(r"^([WLT])\b", wl, re.I)
        if not rm:
            continue                            # not played yet
        raw = t[idx["opponent"]]
        m = re.match(r"^(at|vs\.?|@)\s+(.*)$", raw, re.I)
        prefix = m.group(1).lower() if m else ""
        name = (m.group(2) if m else raw).strip()
        name = re.sub(r"^#?\d+\s+", "", name)   # leading ranking, if any
        if prefix in ("at", "@"):
            home_away = "away"
        elif style == "old":                    # old layout: no prefix = home, 'vs' = neutral site
            home_away = "neutral" if prefix.startswith("vs") else "home"
        else:                                   # new layout: 'vs' = home
            home_away = "home" if prefix.startswith("vs") else ""
        pn, pim = _pair(t[idx["no/min"]])
        g, sh = _i(t[idx["g"]]), _i(t[idx["sh"]])
        pct = _f(t[idx["pct"]])
        if pct is None and g is not None and sh:
            pct = round(g / sh, 3)
        stats = {"g": g, "a": _i(t[idx["a"]]), "pts": _i(t[idx["pts"]]), "sh": sh, "pct": pct,
                 "pn": pn, "pim": pim, "pp": _i(t[idx["pp"]]), "shg": _i(t[idx["shg"]]),
                 "en": _i(t[idx["en"]]), "gw": _i(t[idx["gw"]]), "gtg": _i(t[idx["gtg"]]),
                 "ht": _i(t[idx["ht"]]), "ua": _i(t[idx["ua"]]), "blk": _i(t[idx["blk"]])}
        score = ""
        if "score" in idx:
            sm = re.match(r"^\s*(\d+)\s*-\s*(\d+)", t[idx["score"]])   # old layout: 'us-them'
            if sm:
                score = f"{sm.group(1)}-{sm.group(2)}"
        rows.append({"date": _parse_date(t[idx["date"]]), "opponent": name, "home_away": home_away,
                     "result": rm.group(1).upper(), "ot": bool(re.search(r"\b(OT|SO)\b", wl, re.I)),
                     "score": score, "stats": stats})
    return rows, ("ok" if rows else "not_found")


def _collect_from_soup(soup: BeautifulSoup, style: str
                       ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], str]:
    team_rows: List[Dict[str, Any]] = []
    opp_rows: List[Dict[str, Any]] = []
    status = "not_found"
    for table in soup.find_all("table"):
        if _header_info(table) is None:
            continue
        rows, st = parse_gbg_table(table, style)
        if st == "layout_changed":
            status = "layout_changed"
            continue
        if not rows:
            continue
        if _view(table) == "team":
            team_rows = team_rows or rows
        else:
            opp_rows = opp_rows or rows
    if team_rows:
        status = "ok"
    return team_rows, opp_rows, status


def _merge(team_rows: List[Dict[str, Any]], opp_rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Pair team and opponent rows by (date, nth game that day) so doubleheaders stay separate."""
    opp_map: Dict[Tuple[str, int], Dict[str, Any]] = {}
    seen: Dict[str, int] = {}
    for r in opp_rows:
        n = seen.get(r["date"], 0)
        seen[r["date"]] = n + 1
        opp_map[(r["date"], n)] = r
    seen = {}
    games: List[Dict[str, Any]] = []
    for r in team_rows:
        n = seen.get(r["date"], 0)
        seen[r["date"]] = n + 1
        o = opp_map.get((r["date"], n))
        opp_stats = o["stats"] if o else None
        score = r["score"]
        if not score and opp_stats and r["stats"]["g"] is not None and opp_stats["g"] is not None:
            score = f'{r["stats"]["g"]}-{opp_stats["g"]}'
        games.append({"date": r["date"], "opponent": r["opponent"], "home_away": r["home_away"],
                      "result": r["result"], "ot": r["ot"], "score": score,
                      "team": r["stats"], "opp": opp_stats})
    return games


def _finish(team_rows: List[Dict[str, Any]], opp_rows: List[Dict[str, Any]], status: str,
            label: str) -> Tuple[List[Dict[str, Any]], str]:
    if not team_rows:
        logger.warning(f"[{label}] Game-By-Game table: {status}")
        return [], status
    games = _merge(team_rows, opp_rows)
    missing = sum(1 for g in games if g["opp"] is None)
    logger.info(f"[{label}] game log: {len(games)} games, {len(games) - missing} with opponent stats")
    return games, ("ok" if missing == 0 else "partial")


# -- Collectors called from scrape_hockey.py ---------------------------------------------
def collect_game_log_old_style(soup: BeautifulSoup, label: str) -> Tuple[List[Dict[str, Any]], str]:
    """Old style: both tables are already in the page HTML."""
    team_rows, opp_rows, status = _collect_from_soup(soup, "old")
    return _finish(team_rows, opp_rows, status, label)


# True once the visible Game-by-Game table is the Opponent view (its last row is no longer "Opponent").
JS_OPP_VIEW = r"""
() => {
  const t = Array.from(document.querySelectorAll('table'))
    .find(t => /NO\/MIN/i.test(t.innerText) && t.offsetParent);
  if (!t || !t.rows.length) return false;
  const last = t.rows[t.rows.length - 1].cells[0];
  return !!last && !/^\s*opponents?\s*$/i.test(last.innerText);
}
"""


async def collect_game_log_new_style(page: Any, label: str) -> Tuple[List[Dict[str, Any]], str]:
    """New style: open the Game-by-Game tab (Team view), then switch the dropdown to Opponent."""
    try:
        tab = page.locator('button[data-test-id="s-tab__link"], button[role="tab"]').filter(
            has_text=re.compile(r"Game-by-Game", re.I)).first
        if await tab.count() > 0:
            await tab.click()
            try:
                await page.wait_for_selector("table th:has-text('NO/MIN')", timeout=6000)
            except Exception:
                await page.wait_for_timeout(800)
    except Exception as e:
        logger.warning(f"[{label}] Game-by-Game tab: {e!r}")

    soup = BeautifulSoup(await page.content(), "html.parser")
    team_rows, opp_rows, status = _collect_from_soup(soup, "new")
    if not team_rows:
        return _finish([], [], status, label)

    if not opp_rows:
        try:
            box = page.locator('button[data-test-id="s-select__box"], button.s-select-box').filter(
                has_text=re.compile(r"^\s*(Team|Opponent|Comparison)\s*$", re.I)).first
            await box.scroll_into_view_if_needed()
            await box.click()
            opt = page.locator('[role="option"]').filter(has_text=re.compile(r"^\s*Opponent\s*$", re.I)).first
            await opt.wait_for(state="visible", timeout=4000)
            await opt.click()
            await page.wait_for_function(JS_OPP_VIEW, timeout=6000)
            soup2 = BeautifulSoup(await page.content(), "html.parser")
            _t, opp_rows, _s = _collect_from_soup(soup2, "new")
        except Exception as e:
            logger.warning(f"[{label}] could not switch Game-by-Game to Opponent view: {e!r}")
            opp_rows = []
    return _finish(team_rows, opp_rows, status, label)


# -- Attach to the team JSON --------------------------------------------------------------
def apply_game_log(team_data: Dict[str, Any], slug: str, style: str,
                   previous: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Add game_log_role / games_status / games to a team's JSON (only for the two target teams)."""
    role = GAME_LOG_ROLES.get(slug)
    if not role:
        return team_data
    games, status = GAME_LOG_RESULTS.pop(slug, (None, None))
    if games is None:
        games, status = [], ("unsupported_style" if style == "asu" else "not_found")
    if not games and previous:
        same_team = previous.get("slug") == slug and previous.get("team") == team_data.get("team")
        if same_team and previous.get("games"):
            games, status = previous["games"], "kept_previous"
            logger.warning(f"[{team_data.get('team', slug)}] game log not read - keeping previous games")
    team_data["game_log_role"] = role
    team_data["games_status"] = status
    team_data["games"] = games
    return team_data
