#!/usr/bin/env python3
"""
scrapers/soccer/scrape_soccer.py
Missouri Valley Conference collegiate soccer player & team stats scraper:
  - MVC Men's Soccer   (8 programs + non-conference slot)
  - MVC Women's Soccer (11 programs + non-conference slot)

Built from the hockey scraper. All sites are Sidearm; the scraper auto-detects the layout
(jQuery UI tabs vs. Nuxt/Vue dropdown) at runtime, so no per-team "style" is needed.

Output (repo-relative, resolved from this script's location):
  docs/soccer/<slug>.json
  docs/soccer/last_scan.json
  debug/<slug>_*.html|png   (only with --debug, only when a step fails)

TEAM stats (per JSON "team_stats"):
  games_played, goals, goals_per_game, shots, shots_per_game, sog, sog_per_game,
  yc, yc_per_game, rc, rc_per_game, assists, saves, fouls, corners, corners_per_game
  Sites publish season totals (and goals/game + shots/game). Games played is inferred as
  goals / goals-per-game (fallbacks: shots / shots-per-game, goalie W+L+T, max player GP),
  and every other per-game number is total / games played.

PLAYER stats:
  Field players: gp, gs, g, a, sh, sh_pct, sog, sog_pct, yc, rc   (YC-RC is split in two)
  Goalkeepers  : gp, gs, ga, gaa, sv, sv_pct, w_l_t               (W, L, T combined)
"""

from __future__ import annotations

import argparse
import asyncio
import difflib
import json
import logging
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup
from playwright.async_api import Browser, BrowserContext, Page, async_playwright

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("soccer_scraper")
sys.setrecursionlimit(20000)

# ── Dynamic Path Resolution ──────────────────────────────────────────────────
SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[1] if len(SCRIPT_DIR.parents) >= 2 else SCRIPT_DIR
OUT_DIR = REPO_ROOT / "docs" / "soccer"
DEBUG_DIR = REPO_ROOT / "debug"
NON_CONF_CONFIG_PATH = SCRIPT_DIR / "non_conf_config.json"
RUN_STATUS_FILE = "last_scan.json"

CONCURRENCY_LIMIT = 5
MIN_ROSTER_ENTRIES = 8
VIEW_SWITCH_ATTEMPTS = 3
DEBUG_MODE = False
CONFERENCE = "MVC"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


# ── Teams Registry ───────────────────────────────────────────────────────────
def _t(name: str, slug: str, gender: str, stats_url: str, roster_url: str) -> Dict[str, Any]:
    return {"name": name, "slug": slug, "gender": gender, "conference": CONFERENCE,
            "stats_url": stats_url, "roster_url": roster_url}


TEAMS_CONFIG: List[Dict[str, Any]] = [
    # ═════════════════════════ MVC MEN'S SOCCER ═════════════════════════
    _t("St. Thomas", "st_thomas_msoc", "men",
       "https://tommiesports.com/sports/msoc/stats/2026",
       "https://tommiesports.com/sports/msoc/roster/print"),
    _t("Bowling Green", "bowling_green_msoc", "men",
       "https://bgsufalcons.com/sports/mens-soccer/stats/2026",
       "https://bgsufalcons.com/sports/mens-soccer/roster/print"),
    _t("Evansville", "evansville_msoc", "men",
       "https://gopurpleaces.com/sports/mens-soccer/stats/2026",
       "https://gopurpleaces.com/sports/mens-soccer/roster?print=true"),
    _t("Western Michigan", "western_michigan_msoc", "men",
       "https://wmubroncos.com/sports/msoc/stats",
       "https://wmubroncos.com/sports/mens-soccer/roster?print=true"),
    _t("Belmont", "belmont_msoc", "men",
       "https://belmontbruins.com/sports/mens-soccer/stats",
       "https://belmontbruins.com/sports/mens-soccer/roster?print=true"),
    _t("UIC", "uic_msoc", "men",
       "https://uicflames.com/sports/mens-soccer/stats",
       "https://uicflames.com/sports/mens-soccer/roster?print=true"),
    _t("Drake", "drake_msoc", "men",
       "https://godrakebulldogs.com/sports/mens-soccer/stats/2026",
       "https://godrakebulldogs.com/sports/mens-soccer/roster?print=true"),
    _t("Bradley", "bradley_msoc", "men",
       "https://bradleybraves.com/sports/mens-soccer/stats",
       "https://bradleybraves.com/sports/mens-soccer/roster?print=true"),

    # ═════════════════════════ MVC WOMEN'S SOCCER ═════════════════════════
    _t("St. Thomas", "st_thomas_wsoc", "women",
       "https://tommiesports.com/sports/wsoc/stats/2026",
       "https://tommiesports.com/sports/wsoc/roster/print"),
    _t("Drake", "drake_wsoc", "women",
       "https://godrakebulldogs.com/sports/womens-soccer/stats/2026",
       "https://godrakebulldogs.com/sports/womens-soccer/roster?print=true"),
    _t("Southern Illinois", "southern_illinois_wsoc", "women",
       "https://siusalukis.com/sports/womens-soccer/stats/2026",
       "https://siusalukis.com/sports/womens-soccer/roster/print"),
    _t("Illinois State", "illinois_state_wsoc", "women",
       "https://goredbirds.com/sports/womens-soccer/stats/2026",
       "https://goredbirds.com/sports/womens-soccer/roster?print=true"),
    _t("Indiana State", "indiana_state_wsoc", "women",
       "https://gosycamores.com/sports/womens-soccer/stats/",
       "https://gosycamores.com/sports/womens-soccer/roster?print=true"),
    _t("Murray State", "murray_state_wsoc", "women",
       "https://goracers.com/sports/womens-soccer/stats/2026",
       "https://goracers.com/sports/womens-soccer/roster/print"),
    _t("Evansville", "evansville_wsoc", "women",
       "https://gopurpleaces.com/sports/womens-soccer/stats/2026",
       "https://gopurpleaces.com/sports/womens-soccer/roster?print=true"),
    _t("Belmont", "belmont_wsoc", "women",
       "https://belmontbruins.com/sports/womens-soccer/stats",
       "https://belmontbruins.com/sports/womens-soccer/roster?print=true"),
    _t("Valparaiso", "valparaiso_wsoc", "women",
       "https://valpoathletics.com/sports/womens-soccer/stats/2026",
       "https://valpoathletics.com/sports/womens-soccer/roster?print=true"),
    _t("UIC", "uic_wsoc", "women",
       "https://uicflames.com/sports/womens-soccer/stats?path=wsoc",
       "https://uicflames.com/sports/womens-soccer/roster?print=true"),
    _t("UNI", "uni_wsoc", "women",
       "https://unipanthers.com/sports/womens-soccer/stats/2026",
       "https://unipanthers.com/sports/womens-soccer/roster/print"),
]

TEAM_STAT_KEYS = [
    "games_played", "goals", "goals_per_game", "shots", "shots_per_game",
    "sog", "sog_per_game", "yc", "yc_per_game", "rc", "rc_per_game",
    "assists", "saves", "fouls", "corners", "corners_per_game",
]

DISCARD_TERMS = {
    "team", "tm", "total", "totals", "opponent", "opponents", "opp",
    "season", "overall", "conference", "goals", "assists", "points", "shots",
    "saves", "unassigned", "scoring", "averages", "minutes", "view bio", "bio link",
}

_POS_MAP = {
    "G": "G", "GK": "G", "GOALIE": "G", "GOALKEEPER": "G", "GOALTENDER": "G", "KEEPER": "G",
    "D": "D", "DF": "D", "DEF": "D", "DEFENDER": "D", "DEFENSE": "D", "DEFENCE": "D",
    "CB": "D", "LB": "D", "RB": "D", "FB": "D", "WB": "D", "SW": "D",
    "M": "M", "MF": "M", "MID": "M", "MIDFIELD": "M", "MIDFIELDER": "M",
    "CM": "M", "DM": "M", "CDM": "M", "AM": "M", "CAM": "M", "LM": "M", "RM": "M",
    "F": "F", "FW": "F", "FWD": "F", "FORWARD": "F", "ST": "F", "STRIKER": "F", "CF": "F",
    "LW": "F", "RW": "F", "W": "F", "WING": "F", "WINGER": "F", "ATTACKER": "F",
}

_CLASS_MAP = {
    "FR": "FR", "FRESHMAN": "FR", "FY": "FR", "FIRST": "FR", "1ST": "FR",
    "SO": "SO", "SOPHOMORE": "SO", "SECOND": "SO", "2ND": "SO",
    "JR": "JR", "JUNIOR": "JR", "THIRD": "JR", "3RD": "JR",
    "SR": "SR", "SENIOR": "SR", "FOURTH": "SR", "4TH": "SR",
    "GR": "GR", "GRAD": "GR", "GRADUATE": "GR", "GS": "GR", "FIFTH": "GR", "5TH": "GR",
}


# ── Cleaning & Formatting Helpers ────────────────────────────────────────────
def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_position(pos_str: str) -> str:
    if not pos_str:
        return ""
    p = re.sub(r"[^A-Z/]", "", str(pos_str).upper())
    for token in p.split("/"):
        if token in _POS_MAP:
            return _POS_MAP[token]
    return ""


def normalize_year(yr_str: str) -> str:
    if not yr_str:
        return ""
    y = re.sub(r"[^A-Z0-9]", "", str(yr_str).upper())
    if y in _CLASS_MAP:
        return _CLASS_MAP[y]
    for prefix in ("REDSHIRT", "RS", "R"):
        if y.startswith(prefix):
            rem = y[len(prefix):]
            if rem in _CLASS_MAP:
                base = _CLASS_MAP[rem]
                return f"R-{base}" if base != "GR" else "GR"
    return ""


def clean_name(raw_name: str) -> str:
    if not raw_name:
        return ""
    text = raw_name.replace("View Bio", "").replace("Bio Link", "").replace("Image", "").strip()
    text = re.sub(r"['\"]+", "", text).strip()
    text = re.sub(r"#\d{1,2}\b", " ", text)
    text = re.sub(r"#?tm\b", " ", text, flags=re.I)
    text = text.strip().rstrip(",").strip()
    if "," in text:
        parts = [p.strip() for p in text.split(",") if p.strip()]
        if len(parts) >= 2:
            text = f"{' '.join(parts[1:])} {parts[0]}"
    return " ".join(text.split()).strip()


def clean_number(raw_num: Any) -> str:
    if raw_num is None:
        return ""
    text = str(raw_num).strip().replace("#", "")
    m = re.match(r"^(\d{1,2})$", text)
    return str(int(m.group(1))) if m else ""


def clean_stat_int(val: Any) -> str:
    if val is None:
        return "0"
    s = str(val).strip()
    if not s or s in ("-", "--", "—", "null", "None", "N/A", "na"):
        return "0"
    try:
        return str(int(round(float(s))))
    except Exception:
        m = re.match(r"^(\d+)", s)
        return m.group(1) if m else "0"


def clean_stat_pct(val: Any) -> str:
    """'25.0%', '25', '.250', '0.25' -> '.250'  (1.0 / 100% -> '1.000')."""
    if val is None or str(val).strip() in ("", "-", "--", "—"):
        return ".000"
    s = str(val).strip()
    try:
        f = float(s.rstrip("%"))
        if f > 1.0:
            f = f / 100.0
        out = f"{f:.3f}"
        return out[1:] if out.startswith("0") else out
    except Exception:
        return s


def clean_gaa(val: Any) -> str:
    f = _f(val)
    return f"{f:.2f}" if f is not None else "0.00"


def clean_w_l_t(val: Any) -> str:
    if val is None:
        return "0-0-0"
    s = str(val).strip().replace("–", "-").replace("—", "-")
    m = re.match(r"^(\d+)\s*-\s*(\d+)(?:\s*-\s*(\d+))?$", s)
    if m:
        return f"{int(m.group(1))}-{int(m.group(2))}-{int(m.group(3) or 0)}"
    return "0-0-0"


def split_yc_rc(val: Any) -> Tuple[str, str]:
    """'2-0' / '2/0' -> ('2', '0'). Anything unparseable -> ('0', '0')."""
    if val is None:
        return "0", "0"
    m = re.match(r"^\s*(\d+)\s*[-/–—]\s*(\d+)", str(val))
    return (str(int(m.group(1))), str(int(m.group(2)))) if m else ("0", "0")


def _f(x: Any) -> Optional[float]:
    if x in (None, ""):
        return None
    s = str(x).strip().replace("−", "-").replace("–", "-").replace(",", "").rstrip("%")
    try:
        return float(s)
    except Exception:
        return None


def is_valid_player_candidate(name: str) -> bool:
    if not name or len(name) < 3:
        return False
    low = name.lower().strip()
    if low in DISCARD_TERMS:
        return False
    if low.startswith("at ") or low.startswith("vs ") or low.startswith("#"):
        return False
    if re.match(r"^[\d\.\-\s/%:]+$", low):
        return False
    return True


# ── Non-Conference Config Loader ─────────────────────────────────────────────
def load_non_conf_config() -> List[Dict[str, Any]]:
    path = NON_CONF_CONFIG_PATH
    if not path.exists():
        logger.info(f"{path} not found - skipping non-conference opponent loading")
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        teams: List[Dict[str, Any]] = []
        if isinstance(cfg, dict):
            for g_label, suffix, keys in (("men", "msoc", ["men", "msoc"]),
                                          ("women", "wsoc", ["women", "wsoc"])):
                info = next((cfg[k] for k in keys
                             if isinstance(cfg.get(k), dict) and cfg[k].get("stats_url")), None)
                if not info:
                    continue
                name = info.get("name") or f"Non-Conf {g_label.title()} Opponent"
                teams.append({
                    "name": name,
                    "slug": f"non_conf_{suffix}",
                    "gender": g_label,
                    "conference": "Non-Conference",
                    "stats_url": info["stats_url"],
                    "roster_url": info.get("roster_url") or "",
                })
                logger.info(f"Loaded Non-Conf {g_label.title()} soccer opponent: {name}")
        return teams
    except Exception as e:
        logger.warning(f"Could not load {path}: {e}")
        return []


# ── Output Helpers & Safeguards ───────────────────────────────────────────────
def read_existing_json(slug: str) -> Dict[str, Any]:
    try:
        with open(OUT_DIR / f"{slug}.json", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _has_team_stats(ts: Any) -> bool:
    return isinstance(ts, dict) and any(v not in ("-", "", None) for v in ts.values())


def _strip_volatile(d: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in d.items() if k not in ("generated_at", "updated_at", "last_scan", "last_updated")}


def _parse_ts(s: str) -> Optional[datetime]:
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def snapshot_updated_times() -> Dict[str, str]:
    snap: Dict[str, str] = {}
    for path in OUT_DIR.glob("*.json"):
        if path.name == RUN_STATUS_FILE:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(data, dict):
            snap[path.stem] = str(data.get("last_updated") or data.get("generated_at") or "")
    return snap


def write_run_status(sport: str, before: Dict[str, str]) -> None:
    after = snapshot_updated_times()
    teams_updated = sorted(slug for slug, ts in after.items() if before.get(slug) != ts)
    stamps = [d for d in (_parse_ts(ts) for ts in after.values()) if d]
    payload = {
        "sport": sport,
        "last_scan": now_iso(),
        "last_updated": max(stamps).isoformat() if stamps else None,
        "teams_updated": teams_updated,
    }
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / RUN_STATUS_FILE).write_text(json.dumps(payload, indent=2), encoding="utf-8")
    logger.info(f"Run status written to {RUN_STATUS_FILE}: {len(teams_updated)} team(s) updated this run")


def _is_goalie_record(p: Dict[str, Any]) -> bool:
    return str(p.get("is_goalie")).lower() == "true" or p.get("position") == "G"


def write_team_json(slug: str, team_data: Dict[str, Any]) -> Dict[str, Any]:
    """Writes docs/soccer/<slug>.json with empty-scrape safeguards and dual timestamps."""
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    existing = read_existing_json(slug)
    same_source = existing.get("source_stats_url") == team_data.get("source_stats_url")
    is_non_conf = slug.startswith("non_conf_")
    same_team = (existing.get("slug") == team_data.get("slug")) and (not is_non_conf or same_source)

    # 1. Empty player scrape must not wipe good data
    if not team_data.get("players") and existing.get("players") and same_team:
        logger.warning(f"[{team_data.get('team', slug)}] No players scraped - keeping existing {slug}.json")
        return existing

    # 2. Failed goalkeeper step must not wipe good keeper data
    new_players = team_data.get("players") or []
    old_goalies = [p for p in (existing.get("players") or []) if _is_goalie_record(p)]
    if new_players and not any(_is_goalie_record(p) for p in new_players) and old_goalies and same_team:
        team_data["players"] = new_players + old_goalies
        logger.warning(f"[{team_data.get('team', slug)}] No goalkeepers scraped - carrying forward "
                       f"{len(old_goalies)} from previous {slug}.json")

    # 3. Missing team stats
    if (not _has_team_stats(team_data.get("team_stats"))
            and _has_team_stats(existing.get("team_stats")) and same_team):
        team_data["team_stats"] = existing["team_stats"]
        logger.warning(f"[{team_data.get('team', slug)}] Team stats not found - keeping previous team_stats")

    now = now_iso()
    team_data["last_scan"] = now

    if existing and same_team and _strip_volatile(existing) == _strip_volatile(team_data):
        team_data["last_updated"] = existing.get("last_updated") or existing.get("generated_at") or now
        team_data["generated_at"] = team_data["last_updated"]
        with open(OUT_DIR / f"{slug}.json", "w", encoding="utf-8") as f:
            json.dump(team_data, f, indent=2)
        logger.info(f"[{team_data.get('team', slug)}] Stats unchanged — updated last_scan ({now[:16]})")
        return team_data

    team_data["last_updated"] = now
    team_data["generated_at"] = now
    with open(OUT_DIR / f"{slug}.json", "w", encoding="utf-8") as f:
        json.dump(team_data, f, indent=2)
    logger.info(f"[{team_data.get('team', slug)}] Fresh stats found! Updated last_updated ({now[:16]})")
    return team_data


async def dump_debug(page: Page, slug: str, tag: str) -> None:
    if not DEBUG_MODE:
        return
    try:
        DEBUG_DIR.mkdir(parents=True, exist_ok=True)
        (DEBUG_DIR / f"{slug}_{tag}.html").write_text(await page.content(), encoding="utf-8")
        await page.screenshot(path=str(DEBUG_DIR / f"{slug}_{tag}.png"), full_page=True)
        logger.info(f"[{slug}] debug snapshot saved: debug/{slug}_{tag}.*")
    except Exception as e:
        logger.debug(f"[{slug}] debug snapshot failed: {e}")


# ── Roster Resolution ────────────────────────────────────────────────────────
def _add_roster(lookup: Dict[str, Dict[str, str]], name: str, num: str, pos: str, yr: str) -> None:
    info = {"name": name, "number": num, "position": pos, "year": yr}
    lookup[name.lower()] = info
    if num != "":
        lookup[f"#{num}"] = info


def find_roster_entry(name: str, number: str, roster_lookup: Dict[str, Dict[str, str]]) -> Optional[Dict[str, str]]:
    if not roster_lookup:
        return None
    raw_low = name.lower().strip()
    if raw_low in roster_lookup:
        return roster_lookup[raw_low]
    if number and f"#{number}" in roster_lookup:
        return roster_lookup[f"#{number}"]
    close = difflib.get_close_matches(raw_low, [k for k in roster_lookup if not k.startswith("#")], n=1, cutoff=0.72)
    return roster_lookup[close[0]] if close else None


async def fetch_roster(context: BrowserContext, roster_url: str, label: str) -> Dict[str, Dict[str, str]]:
    roster_lookup: Dict[str, Dict[str, str]] = {}
    if not roster_url:
        return roster_lookup

    page: Optional[Page] = None
    try:
        page = await context.new_page()
        await page.goto(roster_url, wait_until="domcontentloaded", timeout=25000)
        try:
            await page.wait_for_selector("table, [class*='roster-player'], [class*='s-person-card']", timeout=6000)
        except Exception:
            pass

        soup = BeautifulSoup(await page.content(), "html.parser")

        # 1. Table rows
        for row in soup.find_all("tr"):
            cells = [c.get_text(strip=True) for c in row.find_all(["td", "th"])]
            if len(cells) < 3:
                continue
            num, pos, yr, name_cand = "", "", "", ""
            for col in cells:
                norm_pos = normalize_position(col)
                norm_yr = normalize_year(col)
                if not num and re.match(r"^\d{1,2}$", col):
                    num = clean_number(col)
                elif not pos and norm_pos:
                    pos = norm_pos
                elif not yr and norm_yr:
                    yr = norm_yr
                else:
                    c_clean = clean_name(col)
                    if not name_cand and is_valid_player_candidate(c_clean):
                        name_cand = c_clean
            if name_cand:
                _add_roster(roster_lookup, name_cand, num, pos, yr)

        # 2. Card / list view items
        for card in soup.select('[class*="roster-player"], [class*="s-person-card"], [class*="player-card"], [class*="roster__item"]'):
            name_el = card.select_one('[class*="player-name"], [class*="name"] a, a[href*="/roster/"], [class*="name"]')
            if not name_el:
                continue
            c_name = clean_name(name_el.get_text(strip=True))
            if not is_valid_player_candidate(c_name):
                continue
            jersey_el = card.select_one('[class*="jersey"], [class*="number"]')
            num = clean_number(jersey_el.get_text(strip=True)) if jersey_el else ""
            pos_el = card.select_one('[class*="position"]')
            pos = normalize_position(pos_el.get_text(strip=True)) if pos_el else ""
            yr_el = card.select_one('[class*="year"], [class*="class"], [class*="academic-year"]')
            yr = normalize_year(yr_el.get_text(strip=True)) if yr_el else ""
            _add_roster(roster_lookup, c_name, num, pos, yr)

    except Exception as e:
        logger.warning(f"[{label}] Error fetching roster: {e}")
    finally:
        if page:
            await page.close()
    return roster_lookup


# ── Header Normalization & Mappers ───────────────────────────────────────────
_NUM_NAME = {
    "#": "number", "NO": "number", "NO.": "number", "JERSEY": "number", "NUM": "number",
    "NUMBER": "number", "UNIFORM": "number",
    "PLAYER": "name", "NAME": "name", "PLAYERNAME": "name", "FULLNAME": "name", "ATHLETE": "name",
}

SKATER_HEADER_DICT = {
    **_NUM_NAME,
    "GP": "gp", "GAMES": "gp", "GAMESPLAYED": "gp",
    "GS": "gs", "GAMESSTARTED": "gs",
    "G": "g", "GOALS": "g",
    "A": "a", "AST": "a", "ASSISTS": "a",
    "SH": "sh", "SHOTS": "sh",
    "SH%": "sh_pct", "SHPCT": "sh_pct", "SHOT%": "sh_pct", "SHOTPCT": "sh_pct", "SHOTS%": "sh_pct",
    "SOG": "sog", "SHOTSONGOAL": "sog",
    "SOG%": "sog_pct", "SOGPCT": "sog_pct", "SHOTSONGOAL%": "sog_pct",
    "YC-RC": "yc_rc", "YC/RC": "yc_rc", "Y-R": "yc_rc", "CARDS": "yc_rc",
    "YC": "yc", "YELLOW": "yc", "YELLOWCARDS": "yc",
    "RC": "rc", "RED": "rc", "REDCARDS": "rc",
}

GOALIE_HEADER_DICT = {
    **_NUM_NAME,
    "GP": "gp", "GAMES": "gp", "GAMESPLAYED": "gp",
    "GS": "gs", "GAMESSTARTED": "gs",
    "GA": "ga", "GOALSAGAINST": "ga", "GOALSALLOWED": "ga",
    "GAA": "gaa", "GAAVG": "gaa", "GOALSAGAINSTAVERAGE": "gaa",
    "SV": "sv", "SAVES": "sv", "SVS": "sv",
    "SV%": "sv_pct", "SVPCT": "sv_pct", "SAVEPCT": "sv_pct", "SAVE%": "sv_pct", "SAVEPCT%": "sv_pct",
    "W": "w", "WIN": "w", "WINS": "w",
    "L": "l", "LOSS": "l", "LOSSES": "l",
    "T": "t", "TIE": "t", "TIES": "t", "D": "t", "DRAW": "t",
    "W-L-T": "w_l_t", "RECORD": "w_l_t", "WLT": "w_l_t", "W-L-D": "w_l_t",
}


def _hk(header_text: str) -> str:
    return re.sub(r"[^A-Z0-9%/+\-#.]", "", header_text.strip().upper())


def map_skater_header(header_text: str) -> Optional[str]:
    return SKATER_HEADER_DICT.get(_hk(header_text))


def map_goalie_header(header_text: str) -> Optional[str]:
    return GOALIE_HEADER_DICT.get(_hk(header_text))


# ── Table helpers (handle 1- or 2-row headers, rowspan/colspan) ──────────────
def _table_caption(table) -> str:
    cap = table.find("caption")
    return cap.get_text(" ", strip=True).lower() if cap else ""


def _candidate_tables(soup: BeautifulSoup) -> List[Any]:
    tables = soup.find_all("table")
    non_conf = [t for t in tables if "conference" not in _table_caption(t)]
    return non_conf or tables


def _header_row_list(table) -> List[Any]:
    thead = table.find("thead")
    if thead:
        rows = thead.find_all("tr")
        if rows:
            return rows
    header_rows: List[Any] = []
    for r in table.find_all("tr"):
        cells = r.find_all(["th", "td"])
        if cells and all(c.name == "th" for c in cells):
            header_rows.append(r)
        else:
            break
    if not header_rows:
        first = table.find("tr")
        if first:
            header_rows = [first]
    return header_rows


def build_header_labels(table) -> Tuple[List[str], List[Any]]:
    header_rows = _header_row_list(table)
    grid: Dict[Tuple[int, int], str] = {}
    max_col = 0
    for ri, r in enumerate(header_rows):
        col = 0
        for c in r.find_all(["th", "td"]):
            while (ri, col) in grid:
                col += 1
            try:
                cs = max(1, int(c.get("colspan", 1) or 1))
                rs = max(1, int(c.get("rowspan", 1) or 1))
            except ValueError:
                cs, rs = 1, 1
            text = c.get_text(" ", strip=True)
            for dr in range(rs):
                for dc in range(cs):
                    grid[(ri + dr, col + dc)] = text
            col += cs
        max_col = max(max_col, col)

    n_rows = len(header_rows)
    labels: List[str] = []
    for ci in range(max_col):
        label = ""
        for ri in range(n_rows - 1, -1, -1):
            t = grid.get((ri, ci), "")
            if t:
                label = t
                break
        labels.append(label)

    body_rows = [r for r in table.find_all("tr") if r not in header_rows]
    return labels, body_rows


def _grouped_mapping(table, mapper) -> Tuple[Dict[str, int], List[Any], int]:
    labels, body_rows = build_header_labels(table)
    mapping: Dict[str, int] = {}
    for idx, lab in enumerate(labels):
        f = mapper(lab) if lab else None
        if f and f not in mapping:
            mapping[f] = idx

    widths = [len(r.find_all(["td", "th"])) for r in body_rows if r.find_all(["td", "th"])]
    body_w = max(set(widths), key=widths.count) if widths else len(labels)
    if body_w != len(labels):
        shift = body_w - len(labels)
        mapping = {k: v + shift for k, v in mapping.items() if v + shift >= 0}
    return mapping, body_rows, body_w


def _cell(cells: List[str], mapping: Dict[str, int], key: str, default: str) -> str:
    i = mapping.get(key)
    return cells[i] if i is not None and i < len(cells) and cells[i] != "" else default


# ── Player Table Parser (works for both site layouts) ────────────────────────
def parse_players(soup: BeautifulSoup, kind: str) -> List[Dict[str, Any]]:
    """kind: 'skaters' (field players, "Offensive" table) or 'goalies' ("Goalkeeping" table)."""
    mapper = map_skater_header if kind == "skaters" else map_goalie_header
    out: List[Dict[str, Any]] = []

    for table in _candidate_tables(soup):
        mapping, body_rows, _ = _grouped_mapping(table, mapper)

        if kind == "skaters":
            if not ("gp" in mapping and "g" in mapping and "a" in mapping and ("sog" in mapping or "sh" in mapping)):
                continue
        else:
            if not ("gp" in mapping and ("gaa" in mapping or "sv_pct" in mapping)):
                continue

        name_idx = mapping.get("name", 1)
        num_idx = mapping.get("number", 0)

        for r in body_rows:
            cells = [" ".join(c.get_text(" ", strip=True).split()) for c in r.find_all(["td", "th"])]
            if len(cells) < 6:
                continue
            c_name = clean_name(cells[name_idx] if name_idx < len(cells) else "")
            if not is_valid_player_candidate(c_name):
                continue
            raw_num = cells[num_idx] if num_idx < len(cells) else ""

            if kind == "skaters":
                if "yc_rc" in mapping:
                    yc, rc = split_yc_rc(_cell(cells, mapping, "yc_rc", "0-0"))
                else:
                    yc = clean_stat_int(_cell(cells, mapping, "yc", "0"))
                    rc = clean_stat_int(_cell(cells, mapping, "rc", "0"))
                out.append({
                    "number": clean_number(raw_num), "name": c_name, "position": "", "year": "",
                    "is_goalie": False,
                    "gp": _cell(cells, mapping, "gp", "0"),
                    "gs": _cell(cells, mapping, "gs", "0"),
                    "g": _cell(cells, mapping, "g", "0"),
                    "a": _cell(cells, mapping, "a", "0"),
                    "sh": _cell(cells, mapping, "sh", "0"),
                    "sh_pct": _cell(cells, mapping, "sh_pct", ".000"),
                    "sog": _cell(cells, mapping, "sog", "0"),
                    "sog_pct": _cell(cells, mapping, "sog_pct", ".000"),
                    "yc": yc, "rc": rc,
                })
            else:
                if "w" in mapping and "l" in mapping:
                    wlt = (f"{clean_stat_int(_cell(cells, mapping, 'w', '0'))}-"
                           f"{clean_stat_int(_cell(cells, mapping, 'l', '0'))}-"
                           f"{clean_stat_int(_cell(cells, mapping, 't', '0'))}")
                else:
                    wlt = clean_w_l_t(_cell(cells, mapping, "w_l_t", "0-0-0"))
                out.append({
                    "number": clean_number(raw_num), "name": c_name, "position": "G", "year": "",
                    "is_goalie": True,
                    "gp": _cell(cells, mapping, "gp", "0"),
                    "gs": _cell(cells, mapping, "gs", "0"),
                    "ga": _cell(cells, mapping, "ga", "0"),
                    "gaa": _cell(cells, mapping, "gaa", "0.00"),
                    "sv": _cell(cells, mapping, "sv", "0"),
                    "sv_pct": _cell(cells, mapping, "sv_pct", ".000"),
                    "w_l_t": wlt,
                })
    return out


# ── Team Stats Parser (label based) ──────────────────────────────────────────
# Order matters: most specific labels first. Rows are [label, team, opponents].
TEAM_LABEL_RULES = [
    ("goals per game", "goals_per_game"),
    ("shots on goal percentage", "sog_pct"),
    ("shots on goal", "sog"),
    ("shots per game", "shots_per_game"),
    ("shots percentage", "shot_pct"),
    ("shot percentage", "shot_pct"),
    ("shots", "shots"),
    ("goals", "goals"),
    ("yellow cards", "yc"),
    ("red cards", "rc"),
    ("assists", "assists"),
    ("saves", "saves"),
    ("fouls", "fouls"),
    ("corner kicks", "corners"),
    ("corners", "corners"),
]


def _norm(text: Any) -> str:
    return " ".join(str(text).split()).lower()


def _team_table_rows(soup: BeautifulSoup) -> List[List[str]]:
    tables = soup.find_all("table")
    ordered = [t for t in tables if "team" in _table_caption(t) and "conference" not in _table_caption(t)]
    ordered += [t for t in tables if not any(t is o for o in ordered)]
    for table in ordered:
        rows = [[" ".join(c.get_text(" ", strip=True).split()) for c in r.find_all(["td", "th"])]
                for r in table.find_all("tr")]
        flat = " | ".join(_norm(r[0]) for r in rows if r)
        if "shots on goal" in flat or "goals per game" in flat or "corner kicks" in flat:
            return rows
    return []


def parse_team_stats_raw(soup: BeautifulSoup) -> Dict[str, str]:
    """Returns the site-published values for the TEAM column only."""
    found: Dict[str, str] = {}
    for cells in _team_table_rows(soup):
        if len(cells) < 2:
            continue
        label = _norm(cells[0])
        val = cells[1].strip()
        if not label or val == "" or _f(val) is None:
            continue  # section heading rows ("Shots", "Penalties") carry no value
        for prefix, key in TEAM_LABEL_RULES:
            if label == prefix or label.startswith(prefix + " "):
                if key not in found:
                    found[key] = val
                break
    return found


def infer_games_played(raw: Dict[str, str], players: List[Dict[str, Any]]) -> Optional[int]:
    """goals / goals-per-game, else shots / shots-per-game, else goalie W+L+T, else max player GP."""
    for tot, per in (("goals", "goals_per_game"), ("shots", "shots_per_game")):
        t, p = _f(raw.get(tot)), _f(raw.get(per))
        if t and p and p > 0:
            return int(round(t / p))
    wlt_total = 0
    for pl in players:
        if _is_goalie_record(pl):
            parts = str(pl.get("w_l_t") or "0-0-0").split("-")
            try:
                wlt_total += sum(int(x) for x in parts)
            except ValueError:
                pass
    if wlt_total:
        return wlt_total
    gps = [int(clean_stat_int(pl.get("gp"))) for pl in players]
    return max(gps) if gps and max(gps) > 0 else None


def compute_team_stats(raw: Dict[str, str], players: List[Dict[str, Any]]) -> Dict[str, str]:
    out = {k: "-" for k in TEAM_STAT_KEYS}
    gp = infer_games_played(raw, players)
    if gp:
        out["games_played"] = str(gp)

    for k in ("goals", "shots", "sog", "yc", "rc", "assists", "saves", "fouls", "corners"):
        v = _f(raw.get(k))
        if v is not None:
            out[k] = str(int(round(v)))

    # Site-published per-game values (goals, shots) are used as-is
    for k in ("goals_per_game", "shots_per_game"):
        v = _f(raw.get(k))
        if v is not None:
            out[k] = f"{v:.2f}"

    # Everything else is total / games played
    if gp:
        for total, per in (("goals", "goals_per_game"), ("shots", "shots_per_game"),
                           ("sog", "sog_per_game"), ("yc", "yc_per_game"),
                           ("rc", "rc_per_game"), ("corners", "corners_per_game")):
            if out[per] == "-" and out[total] != "-":
                out[per] = f"{int(out[total]) / gp:.2f}"
    return out


# ── Finalize / Merge ─────────────────────────────────────────────────────────
def finalize_player(p: Dict[str, Any]) -> Dict[str, str]:
    pos = (p.get("position") or "").upper()
    is_goalie = pos == "G" or p.get("is_goalie") is True or p.get("is_goalie") == "true"

    record: Dict[str, str] = {
        "number": p.get("number", ""),
        "name": p.get("name", ""),
        "position": "G" if is_goalie else pos,
        "year": p.get("year", ""),
        "is_goalie": "true" if is_goalie else "false",
    }
    record["gp"] = clean_stat_int(p.get("gp"))
    record["gs"] = clean_stat_int(p.get("gs"))

    if is_goalie:
        record["ga"] = clean_stat_int(p.get("ga"))
        record["gaa"] = clean_gaa(p.get("gaa"))
        record["sv"] = clean_stat_int(p.get("sv"))
        record["sv_pct"] = clean_stat_pct(p.get("sv_pct"))
        record["w_l_t"] = clean_w_l_t(p.get("w_l_t") or "0-0-0")
    else:
        record["g"] = clean_stat_int(p.get("g"))
        record["a"] = clean_stat_int(p.get("a"))
        record["sh"] = clean_stat_int(p.get("sh"))
        record["sh_pct"] = clean_stat_pct(p.get("sh_pct"))
        record["sog"] = clean_stat_int(p.get("sog"))
        record["sog_pct"] = clean_stat_pct(p.get("sog_pct"))
        record["yc"] = clean_stat_int(p.get("yc"))
        record["rc"] = clean_stat_int(p.get("rc"))
    return record


def merge_with_roster(raw_players: List[Dict[str, Any]], roster_lookup: Dict[str, Dict[str, str]]) -> List[Dict[str, str]]:
    merged: List[Dict[str, str]] = []
    seen = set()

    for sp in raw_players:
        name = sp.get("name", "")
        if not name or name.lower() in seen or not is_valid_player_candidate(name):
            continue

        r_info = find_roster_entry(name, sp.get("number", ""), roster_lookup)
        if roster_lookup and len(roster_lookup) >= MIN_ROSTER_ENTRIES and not r_info:
            if sp.get("is_goalie"):
                logger.warning(f"Goalkeeper '{name}' scraped from stats but not found on roster - dropped")
            continue

        seen.add(name.lower())
        p = dict(sp)
        if r_info:
            p["name"] = r_info.get("name") or name
            p["number"] = sp.get("number") or r_info.get("number", "")
            p["position"] = "G" if (sp.get("is_goalie") or sp.get("position") == "G") else (r_info.get("position") or sp.get("position", ""))
            p["year"] = r_info.get("year") or sp.get("year", "")
        merged.append(finalize_player(p))
    return merged


def build_team_data(team_cfg: Dict[str, Any], style_label: str, team_stats: Dict[str, str],
                    merged: List[Dict[str, str]]) -> Dict[str, Any]:
    gender = team_cfg.get("gender", "men")
    now = now_iso()
    return {
        "team": team_cfg["name"],
        "slug": team_cfg["slug"],
        "gender": gender,
        "sport": "soccer",
        "conference": team_cfg.get("conference", CONFERENCE),
        "last_scan": now,
        "last_updated": now,
        "generated_at": now,
        "source_stats_url": team_cfg["stats_url"],
        "source_roster_url": team_cfg.get("roster_url", ""),
        "site_style": style_label,
        "team_stats": team_stats,
        "players": merged,
    }


# ── Browser: switching views (tabs or dropdowns) ─────────────────────────────
GOALIE_VIEW_RE = r"goalkeep|goaltend|goalie|keeper"
OFFENSE_VIEW_RE = r"offens|skater|field player|^\s*players?\s*$"
TEAM_VIEW_RE = r"^\s*team(\s+stat\w*)?\s*$"

SELECT_BOXES = 'button[data-test-id="s-select__box"], button.s-select-box'


async def open_view(page: Page, pattern: str, label: str, attempts: int = VIEW_SWITCH_ATTEMPTS) -> bool:
    """
    Click a tab (jQuery UI / Nuxt) or pick a dropdown option whose text matches `pattern`.
    Retries because clicking before the page has hydrated silently does nothing.
    """
    rx = re.compile(pattern, re.I)
    for attempt in range(1, attempts + 1):
        try:
            # (a) tabs
            tabs = page.locator('[role="tab"]').filter(has_text=rx)
            if await tabs.count() > 0:
                tab = tabs.first
                if (await tab.get_attribute("aria-selected")) != "true":
                    try:
                        await tab.click(timeout=3000)
                    except Exception:
                        await tab.evaluate("el => el.click()")
                    await page.wait_for_timeout(700)
                return True

            # (b) Sidearm Nuxt dropdowns
            boxes = page.locator(SELECT_BOXES)
            for i in range(await boxes.count()):
                box = boxes.nth(i)
                try:
                    current = (await box.inner_text()).strip()
                except Exception:
                    continue
                if rx.search(current):
                    return True  # already showing it
                await box.scroll_into_view_if_needed()
                await box.click()
                option = page.locator('[role="option"]').filter(has_text=rx).first
                try:
                    await option.wait_for(state="visible", timeout=2500)
                except Exception:
                    await page.keyboard.press("Escape")
                    continue
                try:
                    await option.click(timeout=3000)
                except Exception:
                    await option.evaluate("el => el.click()")
                await page.wait_for_timeout(900)
                return True

            # (c) plain buttons / links
            btn = page.locator("button, a").filter(has_text=rx).first
            if await btn.count() > 0:
                await btn.click(timeout=3000)
                await page.wait_for_timeout(700)
                return True
        except Exception as e:
            first = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
            logger.debug(f"[{label}] open_view '{pattern}' {attempt}/{attempts}: {first}")
            try:
                await page.keyboard.press("Escape")
            except Exception:
                pass
        await page.wait_for_timeout(1200 * attempt)
    return False


async def _soup(page: Page) -> BeautifulSoup:
    return BeautifulSoup(await page.content(), "html.parser")


# ── Scrape a single team (auto-detects layout) ───────────────────────────────
async def scrape_single_team(context: BrowserContext, team_cfg: Dict[str, Any],
                             semaphore: asyncio.Semaphore) -> Dict[str, Any]:
    async with semaphore:
        slug, label = team_cfg["slug"], team_cfg["name"]
        gender_desc = "Women's" if team_cfg.get("gender") == "women" else "Men's"
        logger.info(f"Processing {label} ({gender_desc} Soccer)...")

        roster_task = asyncio.create_task(fetch_roster(context, team_cfg.get("roster_url", ""), label))

        skaters: List[Dict[str, Any]] = []
        goalies: List[Dict[str, Any]] = []
        raw_team: Dict[str, str] = {}
        style = "Sidearm"

        page: Optional[Page] = None
        try:
            page = await context.new_page()
            await page.goto(team_cfg["stats_url"], wait_until="domcontentloaded", timeout=35000)
            try:
                await page.wait_for_selector("table, button[data-test-id='s-select__box'], [role='tab']", timeout=8000)
            except Exception:
                pass
            try:
                await page.wait_for_load_state("networkidle", timeout=6000)
            except Exception:
                pass

            style = "Old Style (jQuery UI tabs)" if await page.locator('li[role="tab"]').count() > 0 \
                else "New Style (Sidearm Nuxt/Vue)"

            # Old style keeps every tab's table in the DOM; parse what is already there first.
            soup = await _soup(page)
            skaters = parse_players(soup, "skaters")
            goalies = parse_players(soup, "goalies")
            raw_team = parse_team_stats_raw(soup)

            # Individual > Overall wrappers (old style) - harmless when absent
            if not skaters or not goalies:
                await open_view(page, r"^\s*individual\s*$", label, attempts=1)
                await open_view(page, r"^\s*overall\s*$", label, attempts=1)
                soup = await _soup(page)
                skaters = skaters or parse_players(soup, "skaters")
                goalies = goalies or parse_players(soup, "goalies")

            if not skaters:
                if await open_view(page, OFFENSE_VIEW_RE, label):
                    skaters = parse_players(await _soup(page), "skaters")
                if not skaters:
                    await dump_debug(page, slug, "offense_missing")

            if not goalies:
                if await open_view(page, GOALIE_VIEW_RE, label):
                    goalies = parse_players(await _soup(page), "goalies")
                    logger.info(f"[{label}] switched to Goalkeeping view")
                if not goalies:
                    await dump_debug(page, slug, "goalie_switch_failed")

            if not raw_team:
                if await open_view(page, TEAM_VIEW_RE, label):
                    raw_team = parse_team_stats_raw(await _soup(page))
                if not raw_team:
                    await dump_debug(page, slug, "team_stats_missing")

        except Exception as e:
            logger.error(f"[{label}] Error navigating stats page: {e}")
        finally:
            if page:
                await page.close()

        roster_lookup = await roster_task
        # Goalkeepers first: they also appear (usually zero-filled) in the Offensive table.
        merged = merge_with_roster(goalies + skaters, roster_lookup)
        team_stats = compute_team_stats(raw_team, merged)

        logger.info(f"[{label}] {len(merged)} players ({sum(1 for p in merged if p.get('is_goalie') == 'true')} keepers), "
                    f"team stats found: {sum(1 for v in team_stats.values() if v != '-')}/{len(TEAM_STAT_KEYS)}")
        return write_team_json(slug, build_team_data(team_cfg, style, team_stats, merged))


# ── Per-Team Isolated Browser Context ────────────────────────────────────────
async def make_context(browser: Browser) -> BrowserContext:
    context = await browser.new_context(user_agent=USER_AGENT)
    await context.route(
        "**/*",
        lambda route: route.abort()
        if route.request.resource_type in {"image", "media", "font"}
        else route.continue_()
    )
    return context


async def scrape_team(browser: Browser, team_cfg: Dict[str, Any],
                      semaphore: asyncio.Semaphore) -> Dict[str, Any]:
    context = await make_context(browser)
    try:
        return await scrape_single_team(context, team_cfg, semaphore)
    finally:
        await context.close()


# ── Main Runner ──────────────────────────────────────────────────────────────
async def run_scraper(gender_filter: str, only: Optional[List[str]], debug: bool) -> None:
    global DEBUG_MODE
    DEBUG_MODE = debug

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    before_snapshot = snapshot_updated_times()
    semaphore = asyncio.Semaphore(CONCURRENCY_LIMIT)

    teams = list(TEAMS_CONFIG) + load_non_conf_config()
    if gender_filter != "all":
        teams = [t for t in teams if t.get("gender") == gender_filter]
    if only:
        wanted = [o.strip().lower() for o in only if o.strip()]
        teams = [t for t in teams if any(w in t["name"].lower() or w in t["slug"].lower() for w in wanted)]

    logger.info(f"=== Starting Scraping for {len(teams)} Soccer Team(s) (Gender: {gender_filter}) -> {OUT_DIR} ===")
    start = time.time()
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled"])
        results = await asyncio.gather(*[scrape_team(browser, t, semaphore) for t in teams],
                                       return_exceptions=True)
        await browser.close()

    for t, res in zip(teams, results):
        if isinstance(res, Exception):
            logger.error(f"[{t['name']} ({t.get('gender')})] scrape failed: {res!r}")

    write_run_status("soccer", before_snapshot)
    logger.info(f"Finished in {time.time() - start:.1f}s")


def main() -> None:
    ap = argparse.ArgumentParser(description="Missouri Valley Conference Men's and Women's Soccer Stats Scraper")
    ap.add_argument("--gender", choices=["all", "men", "women"], default="all",
                    help="Filter by gender (default: all)")
    ap.add_argument("--only", help='Comma-separated team names/slugs, e.g. "St. Thomas,Drake,belmont_wsoc"')
    ap.add_argument("--debug", action="store_true",
                    help="Save HTML + screenshot to debug/ when a view-switch step fails")
    args = ap.parse_args()

    asyncio.run(run_scraper(
        gender_filter=args.gender,
        only=args.only.split(",") if args.only else None,
        debug=args.debug,
    ))


if __name__ == "__main__":
    main()
