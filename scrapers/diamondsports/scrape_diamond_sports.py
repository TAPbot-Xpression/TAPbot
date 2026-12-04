#!/usr/bin/env python3
"""
scrapers/diamondsports/scrape_diamond_sports.py
Unified multi-school scraper for Summit League baseball AND softball stats & rosters.

Site styles ("type" in TEAMS):
  - "sidearm"       NEW STYLE   (Nuxt data first, HTML table fallback)
  - "old"           OLD STYLE   (HTML tables first, Nuxt data fallback)
  - "statbroadcast" NDSU STYLE  (StatBroadcast custom pages, Sidearm fallback)

Outputs (docs/diamondsports/):
  *_baseball.json, *_softball.json, non_conf_baseball.json, non_conf_softball.json
  YYYYMMDD_TAPbotBaseballRoster.xlsx (and st_thomas_baseball_roster.xlsx)
  YYYYMMDD_TAPbotSoftballRoster.xlsx (and st_thomas_softball_roster.xlsx)
  last_scan.json

Excel Exports:
  - Two dedicated sheets per workbook: "BATTERS" and "PITCHERS"
  - St. Thomas Home Roster in Columns A:H with St. Thomas Purple banner (#510C76 / text #FFFFFF).
  - Away rosters placed horizontally to the right with 2-column spacer gaps (K:R, U:AB, AE:AL, etc.).
  - Away headers styled with each school's official Primary Color (BKGD) and Secondary Color (text),
    defaulting to Light Grey (#D9D9D9) / Black text (#000000) for Non-Conference opponents.
  - "BATTERS" Columns:  NUM, POS, NAME, YEAR, AVG, OPS, HR, RBI
  - "PITCHERS" Columns: NUM, POS, NAME, YEAR, IP, ERA, WHIP, SO
  - Fixed 1-99 jersey row grid across rows 3-101 with freeze panes set at A3.
"""

from __future__ import annotations

import argparse
import asyncio
import difflib
import json
import logging
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from playwright.async_api import BrowserContext, Page, async_playwright

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("diamondsports")
sys.setrecursionlimit(20000)

# ── Dynamic Path Resolution ──────────────────────────────────────────────────
SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[1] if len(SCRIPT_DIR.parents) >= 2 else SCRIPT_DIR
DEFAULT_DOCS_DIR = str(REPO_ROOT / "docs" / "diamondsports")
NON_CONF_CONFIG_PATH = SCRIPT_DIR / "non_conf_config.json"
RUN_STATUS_FILE = "last_scan.json"

SPORTS = ["baseball", "softball"]
CONCURRENCY_LIMIT = 4
MAX_CACHE_HOURS = 18

BATTING_FIELDS = ["AVG", "R", "H", "2B", "3B", "HR", "RBI", "OPS", "SLG%"]
PITCHING_FIELDS = ["ERA", "WHIP", "W-L", "IP", "SO"]

# Position given to a pitcher when the roster doesn't supply one (set per sport)
_DEFAULT_PITCH_POS = "RHP"

# ── Summit League Programs ────────────────────────────────────────────────────
TEAMS = [
    # ═════════════════════════ BASEBALL ═════════════════════════
    {
        "id": "st_thomas_baseball",
        "name": "St. Thomas Tommies",
        "sport": "baseball",
        "type": "sidearm",
        "stats_url": "https://tommiesports.com/sports/baseball/stats/{year}",
        "roster_candidates": [
            "https://tommiesports.com/sports/baseball/roster/print",
            "https://tommiesports.com/sports/baseball/roster/print/{year}",
            "https://tommiesports.com/sports/baseball/roster/{year}?print=true",
            "https://tommiesports.com/sports/baseball/roster"
        ],
        "out_file": "st_thomas_baseball.json"
    },
    {
        "id": "south_dakota_state_baseball",
        "name": "South Dakota State Jackrabbits",
        "sport": "baseball",
        "type": "sidearm",
        "stats_url": "https://gojacks.com/sports/baseball/stats/{year}",
        "roster_candidates": [
            "https://gojacks.com/sports/baseball/roster/print",
            "https://gojacks.com/sports/baseball/roster/print/{year}",
            "https://gojacks.com/sports/baseball/roster/{year}?print=true",
            "https://gojacks.com/sports/baseball/roster"
        ],
        "out_file": "south_dakota_state_baseball.json"
    },
    {
        "id": "northern_colorado_baseball",
        "name": "Northern Colorado Bears",
        "sport": "baseball",
        "type": "sidearm",
        "stats_url": "https://uncbears.com/sports/baseball/stats/{year}",
        "roster_candidates": [
            "https://uncbears.com/sports/baseball/roster/print",
            "https://uncbears.com/sports/baseball/roster/print/{year}",
            "https://uncbears.com/sports/baseball/roster/{year}?print=true",
            "https://uncbears.com/sports/baseball/roster"
        ],
        "out_file": "northern_colorado_baseball.json"
    },
    {
        "id": "omaha_baseball",
        "name": "Omaha Mavericks",
        "sport": "baseball",
        "type": "sidearm",
        "stats_url": "https://omahamavs.com/sports/baseball/stats/{year}",
        "roster_candidates": [
            "https://omahamavs.com/sports/baseball/roster/print",
            "https://omahamavs.com/sports/baseball/roster/print/{year}",
            "https://omahamavs.com/sports/baseball/roster/{year}?print=true",
            "https://omahamavs.com/sports/baseball/roster"
        ],
        "out_file": "omaha_baseball.json"
    },
    {
        "id": "oral_roberts_baseball",
        "name": "Oral Roberts Golden Eagles",
        "sport": "baseball",
        "type": "sidearm",
        "stats_url": "https://oruathletics.com/sports/baseball/stats/{year}",
        "roster_candidates": [
            "https://oruathletics.com/sports/baseball/roster?print=true",
            "https://oruathletics.com/sports/baseball/roster/{year}?print=true",
            "https://oruathletics.com/sports/baseball/roster/print/{year}",
            "https://oruathletics.com/sports/baseball/roster"
        ],
        "out_file": "oral_roberts_baseball.json"
    },
    {
        "id": "north_dakota_state_baseball",
        "name": "North Dakota State Bison",
        "sport": "baseball",
        "type": "statbroadcast",
        "stats_url": "https://stats.gobison.com/custompages/bsb/{year}/teamcume.htm",
        "fallback_stats_url": "https://gobison.com/sports/baseball/stats/{year}",
        "roster_candidates": [
            "https://gobison.com/sports/baseball/roster/print",
            "https://gobison.com/sports/baseball/roster/print/{year}",
            "https://gobison.com/sports/baseball/roster/{year}?print=true",
            "https://gobison.com/sports/baseball/roster"
        ],
        "out_file": "north_dakota_state_baseball.json"
    },

    # ═════════════════════════ SOFTBALL — NEW STYLE ═════════════════════════
    {
        "id": "st_thomas_softball",
        "name": "St. Thomas Tommies",
        "sport": "softball",
        "type": "sidearm",
        "stats_url": "https://tommiesports.com/sports/softball/stats/{year}",
        "roster_candidates": [
            "https://tommiesports.com/sports/softball/roster/print",
            "https://tommiesports.com/sports/softball/roster/print/{year}",
            "https://tommiesports.com/sports/softball/roster/{year}?print=true",
            "https://tommiesports.com/sports/softball/roster"
        ],
        "out_file": "st_thomas_softball.json"
    },
    {
        "id": "kansas_city_softball",
        "name": "Kansas City Roos",
        "sport": "softball",
        "type": "sidearm",
        "stats_url": "https://kcroos.com/sports/softball/stats/{year}",
        "roster_candidates": [
            "https://kcroos.com/sports/softball/roster/print",
            "https://kcroos.com/sports/softball/roster/print/{year}",
            "https://kcroos.com/sports/softball/roster/{year}?print=true",
            "https://kcroos.com/sports/softball/roster"
        ],
        "out_file": "kansas_city_softball.json"
    },
    {
        "id": "omaha_softball",
        "name": "Omaha Mavericks",
        "sport": "softball",
        "type": "sidearm",
        "stats_url": "https://omahamavs.com/sports/softball/stats/{year}",
        "roster_candidates": [
            "https://omahamavs.com/sports/softball/roster/print",
            "https://omahamavs.com/sports/softball/roster/print/{year}",
            "https://omahamavs.com/sports/softball/roster/{year}?print=true",
            "https://omahamavs.com/sports/softball/roster"
        ],
        "out_file": "omaha_softball.json"
    },
    {
        "id": "south_dakota_state_softball",
        "name": "South Dakota State Jackrabbits",
        "sport": "softball",
        "type": "sidearm",
        "stats_url": "https://gojacks.com/sports/softball/stats/{year}",
        "roster_candidates": [
            "https://gojacks.com/sports/softball/roster/print",
            "https://gojacks.com/sports/softball/roster/print/{year}",
            "https://gojacks.com/sports/softball/roster/{year}?print=true",
            "https://gojacks.com/sports/softball/roster"
        ],
        "out_file": "south_dakota_state_softball.json"
    },

    # ═════════════════════════ SOFTBALL — OLD STYLE ═════════════════════════
    {
        "id": "north_dakota_softball",
        "name": "North Dakota Fighting Hawks",
        "sport": "softball",
        "type": "old",
        "stats_url": "https://fightinghawks.com/sports/softball/stats/{year}",
        "roster_candidates": [
            "https://fightinghawks.com/sports/softball/roster?print=true",
            "https://fightinghawks.com/sports/softball/roster/{year}?print=true",
            "https://fightinghawks.com/sports/softball/roster"
        ],
        "out_file": "north_dakota_softball.json"
    },
    {
        "id": "south_dakota_softball",
        "name": "South Dakota Coyotes",
        "sport": "softball",
        "type": "old",
        "stats_url": "https://goyotes.com/sports/softball/stats/{year}",
        "roster_candidates": [
            "https://goyotes.com/sports/softball/roster?print=true",
            "https://goyotes.com/sports/softball/roster/{year}?print=true",
            "https://goyotes.com/sports/softball/roster"
        ],
        "out_file": "south_dakota_softball.json"
    },

    # ═════════════════════════ SOFTBALL — NDSU STYLE ═════════════════════════
    {
        "id": "north_dakota_state_softball",
        "name": "North Dakota State Bison",
        "sport": "softball",
        "type": "statbroadcast",
        "stats_url": "https://stats.gobison.com/custompages/sb/{year}/teamcume.htm",
        "fallback_stats_url": "https://gobison.com/sports/softball/stats/{year}",
        "roster_candidates": [
            "https://gobison.com/sports/softball/roster/print",
            "https://gobison.com/sports/softball/roster/print/{year}",
            "https://gobison.com/sports/softball/roster/{year}?print=true",
            "https://gobison.com/sports/softball/roster"
        ],
        "out_file": "north_dakota_state_softball.json"
    }
]

# Official Primary / Secondary Hex Colors for Banner Background & Text
TEAM_COLORS: Dict[str, Tuple[str, str]] = {
    "st_thomas_baseball": ("510C76", "FFFFFF"),          # Purple / White
    "st_thomas_softball": ("510C76", "FFFFFF"),          # Purple / White
    "south_dakota_state_baseball": ("0033A0", "FFFFFF"), # SDSU Blue / White
    "south_dakota_state_softball": ("0033A0", "FFFFFF"), # SDSU Blue / White
    "northern_colorado_baseball": ("002244", "EAAA00"),  # Navy / Gold
    "omaha_baseball": ("000000", "D71920"),              # Black / Red
    "omaha_softball": ("000000", "D71920"),              # Black / Red
    "oral_roberts_baseball": ("002D62", "C5B358"),       # Navy / Gold
    "north_dakota_state_baseball": ("005643", "FFC72C"), # Green / Gold
    "north_dakota_state_softball": ("005643", "FFC72C"), # Green / Gold
    "kansas_city_softball": ("004B87", "FFC72C"),        # Blue / Gold
    "north_dakota_softball": ("009A44", "FFFFFF"),       # Kelly Green / White
    "south_dakota_softball": ("C8102E", "FFFFFF"),       # Red / White
}

DEFAULT_NON_CONF_COLORS = ("D9D9D9", "000000")  # Light Grey / Black Text

EXCEL_HOME_SLUGS = {
    "baseball": "st_thomas_baseball",
    "softball": "st_thomas_softball"
}

BATTER_HEADERS = ["NUM", "POS", "NAME", "YEAR", "AVG", "OPS", "HR", "RBI"]
PITCHER_HEADERS = ["NUM", "POS", "NAME", "YEAR", "IP", "ERA", "WHIP", "SO"]
EXCEL_COL_WIDTHS = [8.0, 9.0, 26.0, 8.0, 10.0, 10.0, 8.0, 8.0]
SECTION_COL_WIDTH = 8
AWAY_GAP_COLS = 2

FETCH_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

# ── Non-Conference Config Loader ──────────────────────────────────────────────
_STYLE_TO_TYPE = {
    "new": "sidearm", "sidearm": "sidearm",
    "old": "old",
    "ndsu": "statbroadcast", "statbroadcast": "statbroadcast",
}

def load_non_conf_teams(sports: List[str]) -> List[Dict[str, Any]]:
    path = NON_CONF_CONFIG_PATH
    if not path.exists():
        return []
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning(f"Could not read {path}: {e}")
        return []
    if not isinstance(cfg, dict):
        logger.warning(f"{path} must be a JSON object keyed by sport.")
        return []

    teams: List[Dict[str, Any]] = []
    for sport in sports:
        info = cfg.get(sport)
        if not isinstance(info, dict) or not str(info.get("stats_url", "")).strip():
            continue
        style = str(info.get("style") or "new").strip().lower()
        ttype = _STYLE_TO_TYPE.get(style)
        if not ttype:
            logger.warning(f"Non-conf {sport}: unknown style '{style}' — using 'new'.")
            ttype = "sidearm"
        roster_url = str(info.get("roster_url") or "").strip()
        team: Dict[str, Any] = {
            "id": f"non_conf_{sport}",
            "name": str(info.get("name") or "Non-Conference Opponent").strip(),
            "sport": sport,
            "type": ttype,
            "stats_url": str(info["stats_url"]).strip(),
            "roster_candidates": [roster_url] if roster_url else [],
            "out_file": f"non_conf_{sport}.json",
        }
        fb = str(info.get("fallback_stats_url") or "").strip()
        if fb:
            team["fallback_stats_url"] = fb
        teams.append(team)
        logger.info(f"Loaded non-conf diamond sports opponent: {team['name']}")
    return teams


# ── Cleaners & Evaluators ─────────────────────────────────────────────────────
_BLANK = {"", "-1", "none", "null", "nan", "n/a", "na", "-", "--", "---", "-.---", "—"}

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

def _s(v: Any) -> str:
    if v is None or isinstance(v, bool):
        return ""
    return str(v).replace("\xa0", " ").strip()

def clean_val(v: Any, default: str = "0") -> str:
    if v is None or _s(v).lower() in _BLANK:
        return default
    s = _s(v).replace(",", "")
    try:
        return str(int(round(float(s))))
    except ValueError:
        m = re.match(r"^(\d+)", s)
        return m.group(1) if m else default

def clean_avg(v: Any, default: str = ".000") -> str:
    s = _s(v).replace(" ", "")
    if s.lower() in _BLANK:
        return default
    try:
        f = float(s)
    except ValueError:
        return default
    if f < 1:
        return f"{f:.3f}".lstrip("0") if f > 0 else ".000"
    return f"{f:.3f}"

def clean_rate(v: Any, default: str = "-") -> str:
    s = _s(v).replace(" ", "")
    if s.lower() in _BLANK:
        return default
    if s.lower() in ("inf", "infinity", "∞"):
        return "INF"
    try:
        return f"{float(s):.2f}"
    except ValueError:
        return default

def clean_ip(v: Any, default: str = "0.0") -> str:
    s = _s(v).replace(" ", "")
    if s.lower() in _BLANK:
        return default
    if re.fullmatch(r"\d+", s):
        return s + ".0"
    m = re.match(r"^(\d+)\.(\d)", s)
    return f"{m.group(1)}.{m.group(2)}" if m else default

def clean_wl(v: Any) -> str:
    s = _s(v).replace(" ", "")
    return s if re.fullmatch(r"\d+-\d+", s) else "0-0"

def parse_float(v: Any) -> float:
    try:
        return float(_s(v).replace(",", "").replace("-", "0"))
    except ValueError:
        return 0.0

def parse_ip(v: Any) -> float:
    m = re.match(r"^(\d+)(?:\.(\d))?", _s(v))
    if not m:
        return 0.0
    return int(m.group(1)) + min(int(m.group(2) or 0), 2) / 3.0

def compute_ops(obp: Any, slg: Any) -> str:
    return clean_avg(parse_float(obp) + parse_float(slg))

def compute_whip(bb: Any, h: Any, ip: Any) -> str:
    innings = parse_ip(ip)
    if innings <= 0:
        return "-"
    return f"{(parse_float(bb) + parse_float(h)) / innings:.2f}"


# ── Name, Number, Position & Academic Year Helpers ─────────────────────────────
_SUFFIXES = {"jr", "jr.", "sr", "sr.", "ii", "iii", "iv", "v"}
_POS_TOKENS = {
    "P", "RHP", "LHP", "C", "1B", "2B", "3B", "SS", "IF", "INF", "MIF", "CIF",
    "OF", "LF", "CF", "RF", "DH", "UT", "UTL", "UTIL",
    "DP", "FLEX", "EH",  # softball
}
_POS_WORDS = {
    "PITCHER": "P", "CATCHER": "C", "INFIELDER": "INF", "OUTFIELDER": "OF", "UTILITY": "UTIL",
    "RIGHTHANDEDPITCHER": "RHP", "LEFTHANDEDPITCHER": "LHP", "FIRSTBASE": "1B", "SECONDBASE": "2B",
    "THIRDBASE": "3B", "SHORTSTOP": "SS",
}

_CLASS_BASE = {
    "FR": "FR", "FRESH": "FR", "FRESHMAN": "FR", "FIRSTYEAR": "FR", "1ST": "FR", "1STYEAR": "FR", "1": "FR", "FY": "FR", "FIRST": "FR",
    "SO": "SO", "SOPH": "SO", "SOPHOMORE": "SO", "SECONDYEAR": "SO", "2ND": "SO", "2NDYEAR": "SO", "2": "SO", "SECOND": "SO",
    "JR": "JR", "JUNIOR": "JR", "THIRDYEAR": "JR", "3RD": "JR", "3RDYEAR": "JR", "3": "JR", "THIRD": "JR",
    "SR": "SR", "SENIOR": "SR", "FOURTHYEAR": "SR", "4TH": "SR", "4THYEAR": "SR", "4": "SR", "FOURTH": "SR",
    "GR": "GR", "GRAD": "GR", "GRADUATE": "GR", "GRADSTUDENT": "GR", "GRADUATESTUDENT": "GR",
    "5TH": "GR", "5THYEAR": "GR", "FIFTHYEAR": "GR", "5": "GR", "6TH": "GR", "GS": "GR", "FIFTH": "GR",
}

def format_player_name(raw: Any) -> str:
    if not raw:
        return ""
    name = _s(raw)
    name = re.sub(r"(?i)\bview bio\b|\bimage\b|\bjersey number\b", " ", name)
    name = re.sub(r"\([^)]*\)", " ", name)
    name = name.replace('"', " ").replace("\u201c", " ").replace("\u201d", " ")
    name = re.sub(r"#\s*\d+", " ", name)
    name = re.sub(r"^\s*\d{1,2}\s+", "", name)
    name = re.sub(r"\s+", " ", name).strip()
    if not name or "@" in name or "//" in name:
        return ""

    if "," in name:
        raw_parts = [re.sub(r"\b\d{1,2}\b", "", p).strip() for p in name.split(",") if p.strip()]
        last_name = raw_parts[0]
        first_name = ""
        suffix = ""

        remaining = raw_parts[1:]
        non_suffix = []
        for p in remaining:
            if p.lower() in _SUFFIXES or re.sub(r"[^a-z]", "", p.lower()) in {"jr", "sr", "ii", "iii", "iv", "v"}:
                suffix = p
            else:
                non_suffix.append(p)

        first_name = " ".join(non_suffix).strip()

        if first_name and last_name:
            if suffix:
                clean_suf = suffix if suffix.endswith(".") or suffix.upper() in {"II", "III", "IV", "V"} else f"{suffix}."
                name = f"{first_name} {last_name}, {clean_suf.title() if clean_suf.lower().startswith('j') or clean_suf.lower().startswith('s') else clean_suf.upper()}"
            else:
                name = f"{first_name} {last_name}"
        else:
            name = first_name or last_name

    words = name.split()
    half = len(words) // 2
    if len(words) >= 4 and len(words) % 2 == 0 and words[:half] == words[half:]:
        name = " ".join(words[:half])

    return name.title() if name.isupper() else name

def is_valid_player_name(name: Any) -> bool:
    n = _s(name)
    if len(n) < 3 or not re.search(r"[A-Za-z]", n):
        return False
    low = n.lower()
    if any(k in low for k in ("//", "totals", "opponents", "team", "score", "game", "date")):
        return False
    if re.fullmatch(r"[\d.\-/%\s]+", low):
        return False
    return True

def normalize_name_for_match(raw_name: Any) -> Tuple[str, str]:
    clean_n = format_player_name(raw_name).lower()
    clean_n = re.sub(r"[^a-z\s]", "", clean_n)
    tokens = [t for t in clean_n.split() if t not in _SUFFIXES]
    if not tokens:
        return "", ""
    if len(tokens) == 1:
        return "", tokens[0]
    return tokens[0], tokens[-1]

def normalize_position(s: Any) -> str:
    t = _s(s).upper().replace(".", "")
    if not t:
        return ""
    t = re.sub(r"\s*[/,&]\s*", "/", t)
    parts = [p for p in t.split("/") if p.strip()]
    out: List[str] = []
    for p in parts:
        key = re.sub(r"[^A-Z0-9]", "", p)
        if key in _POS_TOKENS:
            out.append(key)
        elif key in _POS_WORDS:
            out.append(_POS_WORDS[key])
        else:
            return ""
    return "/".join(out)

def normalize_year(s: Any) -> str:
    y = re.sub(r"[^A-Z0-9]", "", _s(s).upper())
    if not y:
        return ""
    if y in _CLASS_BASE:
        return _CLASS_BASE[y]
    for prefix in ("REDSHIRT", "RS", "R"):
        if y.startswith(prefix):
            base = _CLASS_BASE.get(y[len(prefix):])
            if base:
                return base if base == "GR" else f"R-{base}"
    return ""


# ── Nuxt 3 Resolver ────────────────────────────────────────────────────────────
_NUXT_WRAPPERS = {"Reactive", "ShallowReactive", "Ref", "ShallowRef", "EmptyRef", "EmptyShallowRef"}

def resolve_nuxt_payload(raw_json_str: str) -> Optional[List[Any]]:
    try:
        pool = json.loads(raw_json_str)
    except Exception:
        return None
    if not isinstance(pool, list):
        return pool

    memo: Dict[int, Any] = {}

    def resolve(idx: Any) -> Any:
        if not isinstance(idx, int) or isinstance(idx, bool):
            return idx
        if idx < 0 or idx >= len(pool):
            return None
        if idx in memo:
            return memo[idx]
        node = pool[idx]
        if isinstance(node, dict):
            out: Dict[str, Any] = {}
            memo[idx] = out
            for k, v in node.items():
                out[k] = resolve(v)
            return out
        if isinstance(node, list):
            if len(node) == 2 and isinstance(node[0], str) and node[0] in _NUXT_WRAPPERS:
                memo[idx] = None
                res = resolve(node[1])
                memo[idx] = res
                return res
            lst: List[Any] = []
            memo[idx] = lst
            for v in node:
                lst.append(resolve(v))
            return lst
        memo[idx] = node
        return node

    return [resolve(i) for i in range(len(pool))]

def iter_dicts(root: Any) -> Iterator[Dict[str, Any]]:
    stack = [root]
    seen: set = set()
    while stack:
        o = stack.pop()
        if isinstance(o, (dict, list)):
            if id(o) in seen:
                continue
            seen.add(id(o))
            if isinstance(o, dict):
                yield o
                stack.extend(o.values())
            else:
                stack.extend(o)


# ── Roster Parser ──────────────────────────────────────────────────────────────
def parse_roster_page(html: str) -> Tuple[Dict[str, Dict[str, str]], List[Dict[str, str]]]:
    soup = BeautifulSoup(html, "html.parser")
    roster_by_num: Dict[str, Dict[str, str]] = {}
    roster_list: List[Dict[str, str]] = []

    for staff in soup.find_all(class_=re.compile(r"staff|coaches|coach", re.I)):
        staff.decompose()
    for hdr in soup.find_all(["h2", "h3", "h4"], string=re.compile(r"coaching staff|coaches", re.I)):
        parent = hdr.find_parent(["section", "div", "table"])
        if parent:
            parent.decompose()

    def record_player(num: Any, name: Any, pos: Any, yr: Any):
        cleaned_num = re.sub(r"[^\d]", "", _s(num))
        formatted_name = format_player_name(name)
        norm_pos = normalize_position(pos)
        norm_yr = normalize_year(yr)

        if not norm_pos and normalize_position(yr):
            norm_pos = normalize_position(yr)
        if not norm_yr and normalize_year(pos):
            norm_yr = normalize_year(pos)

        if is_valid_player_name(formatted_name) and (cleaned_num or norm_pos or norm_yr):
            item = {
                "number": cleaned_num if cleaned_num else "999",
                "name": formatted_name,
                "position": norm_pos,
                "year": norm_yr
            }
            roster_list.append(item)
            if cleaned_num:
                roster_by_num[cleaned_num] = item
            roster_by_num[formatted_name.lower()] = item

    # 1. Standard table rows
    for tr in soup.find_all("tr"):
        cells = [td.get_text(" ", strip=True) for td in tr.find_all(["td", "th"])]
        if len(cells) >= 3:
            c_num, c_name, c_pos, c_yr = "", "", "", ""
            for c in cells:
                if not c_num and re.fullmatch(r"#?\d{1,2}", c):
                    c_num = c
                elif not c_pos and normalize_position(c):
                    c_pos = c
                elif not c_yr and normalize_year(c):
                    c_yr = c
                elif not c_name and is_valid_player_name(c) and len(c.split()) >= 2:
                    c_name = c
            if c_name:
                record_player(c_num, c_name, c_pos, c_yr)

    # 2. Sidearm Roster Player Cards
    if len(roster_list) < 5:
        cards = soup.select(".sidearm-roster-player, .sidearm-roster-item, [class*='roster-player-item']")
        for card in cards:
            name_el = card.select_one(".sidearm-roster-player-name, h3, .roster-player-name")
            num_el = card.select_one(".sidearm-roster-player-jersey-number, .roster-jersey")
            pos_el = card.select_one(".sidearm-roster-player-position, .roster-position")
            yr_el = card.select_one(".sidearm-roster-player-academic-year, .roster-class")

            name = name_el.get_text(" ", strip=True) if name_el else ""
            num = num_el.get_text(strip=True) if num_el else ""
            pos = pos_el.get_text(" ", strip=True) if pos_el else ""
            yr = yr_el.get_text(" ", strip=True) if yr_el else ""
            if name:
                record_player(num, name, pos, yr)

    # 3. Fallback to raw text line parsing
    if len(roster_list) < 5:
        body_text = soup.get_text(separator="\n", strip=True)
        lines = [line.strip() for line in body_text.split("\n") if line.strip()]
        i = 0
        while i < len(lines):
            line = lines[i]
            if re.match(r"^\d{1,2}$", line):
                p_num = line
                p_name, p_pos, p_yr = "", "", ""
                j = i + 1
                limit = min(len(lines), i + 8)
                while j < limit:
                    nxt = lines[j]
                    if re.match(r"^\d{1,2}$", nxt) and j > i + 1:
                        break
                    if not p_pos and normalize_position(nxt):
                        p_pos = nxt
                    elif not p_yr and normalize_year(nxt):
                        p_yr = nxt
                    elif not p_name and is_valid_player_name(nxt) and len(nxt.split()) >= 2:
                        p_name = nxt
                    j += 1
                if p_name and is_valid_player_name(p_name):
                    record_player(p_num, p_name, p_pos, p_yr)
                i = j - 1
            i += 1

    # 4. Fallback to Nuxt script tag on roster page
    if len(roster_list) < 5:
        tag = soup.find("script", id="__NUXT_DATA__")
        if tag and tag.string:
            pool = resolve_nuxt_payload(tag.string.strip())
            if pool:
                for rec in iter_dicts(pool):
                    num = _s(rec.get("jerseyNumber", rec.get("uniform", "")))
                    name = _s(rec.get("playerName", rec.get("name", "")))
                    pos = _s(rec.get("positionShort", rec.get("position", "")))
                    yr = _s(rec.get("academicYearShort", rec.get("academicYear", "")))
                    if name and (num or pos):
                        record_player(num, name, pos, yr)

    return roster_by_num, roster_list

def match_roster_meta(jersey_num: str, name: str, roster_by_num: Dict[str, Any], roster_list: List[Dict[str, Any]]) -> Tuple[str, str, str, str]:
    clean_num = _s(jersey_num).strip()
    if clean_num in roster_by_num and clean_num not in ("999", ""):
        entry = roster_by_num[clean_num]
        return clean_num, entry.get("name", name), entry.get("position", ""), entry.get("year", "")

    s_first, s_last = normalize_name_for_match(name)
    if s_last:
        for r in roster_list:
            r_first, r_last = normalize_name_for_match(r["name"])
            if s_last == r_last:
                if not s_first or not r_first or s_first == r_first or s_first.startswith(r_first) or r_first.startswith(s_first):
                    r_num = r.get("number", "")
                    if r_num == "999":
                        r_num = ""
                    return r_num or clean_num, r.get("name", name), r.get("position", ""), r.get("year", "")

    return clean_num, format_player_name(name), "", ""


# ── Nuxt 3 Stats Extractor (NEW STYLE) ─────────────────────────────────────────
def try_extract_nuxt(soup: BeautifulSoup, roster_by_num: Dict[str, Any], roster_list: List[Dict[str, Any]]) -> Optional[Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any], Dict[str, Any], Dict[int, Any]]]:
    payload_str = None
    tag = soup.find("script", id="__NUXT_DATA__")
    if tag and tag.string:
        payload_str = tag.string.strip()
    else:
        for script in soup.find_all("script"):
            text = script.string or ""
            if "overallIndividualStats" in text or "battingAverage" in text:
                m = re.search(r"(\[.*\])", text, re.DOTALL)
                if m:
                    payload_str = m.group(1)
                    break

    if not payload_str:
        return None

    resolved_pool = resolve_nuxt_payload(payload_str)
    if not resolved_pool:
        return None

    entries = []
    for rec in iter_dicts(resolved_pool):
        lst = rec.get("overallIndividualStats")
        if isinstance(lst, list):
            entries.extend(e for e in lst if isinstance(e, dict))

    if not entries:
        entries = [rec for rec in iter_dicts(resolved_pool) if "playerUniform" in rec]

    if not entries:
        return None

    hitting_map: Dict[str, Dict[str, Any]] = {}
    pitching_map: Dict[str, Dict[str, Any]] = {}
    players_map: Dict[int, Any] = {}

    for entry in entries:
        if entry.get("isAFooterStat") == 1 or entry.get("isAFooterStat") is True:
            continue

        raw_num = _s(entry.get("playerUniform", ""))
        raw_name = _s(entry.get("playerName", entry.get("name", "")))
        if not raw_name or not is_valid_player_name(raw_name) or raw_name == "-1":
            continue

        clean_num, clean_name, pos, yr = match_roster_meta(raw_num, raw_name, roster_by_num, roster_list)
        effective_num = clean_num or raw_num
        try:
            jersey_int = int(effective_num) if effective_num.isdigit() else 999
        except ValueError:
            jersey_int = 999

        avg = clean_avg(entry.get("battingAverage"))
        ab = clean_val(entry.get("atBats"))
        r = clean_val(entry.get("runs"))
        h = clean_val(entry.get("hits"))
        d2 = clean_val(entry.get("doubles"))
        d3 = clean_val(entry.get("triples"))
        hr = clean_val(entry.get("homeRuns"))
        rbi = clean_val(entry.get("runsBattedIn"))
        ops = clean_avg(entry.get("ops"))
        slg = clean_avg(entry.get("sluggingPercentage"))

        era = clean_rate(entry.get("earnedRunAverage"))
        whip = clean_rate(entry.get("whip"))
        wins = clean_val(entry.get("wins"))
        loss = clean_val(entry.get("losses"))
        ip = clean_ip(entry.get("inningsPitched"))
        so_raw = entry.get("strikeoutsPitching") or entry.get("strikeoutsAllowed") or entry.get("pitchingStrikeouts") or entry.get("strikeouts")
        so = clean_val(so_raw)
        wl = f"{wins}-{loss}"

        has_batting = parse_float(ab) > 0 or parse_float(h) > 0 or parse_float(r) > 0 or (avg != ".000" and avg != "-")
        has_pitching = parse_ip(ip) > 0 or era != "-" or wins != "0" or loss != "0"

        player_key = f"{jersey_int}_{clean_name.lower()}"

        if has_batting:
            cur_bat = hitting_map.get(player_key)
            if cur_bat is None or parse_float(ab) > parse_float(cur_bat.get("AB", 0)):
                hitting_map[player_key] = {
                    "number": str(jersey_int) if jersey_int != 999 else effective_num,
                    "player": clean_name,
                    "position": pos,
                    "year": yr,
                    "AVG": avg,
                    "R": r,
                    "H": h,
                    "2B": d2,
                    "3B": d3,
                    "HR": hr,
                    "RBI": rbi,
                    "OPS": ops,
                    "SLG%": slg,
                    "AB": ab,
                    "_sort": jersey_int
                }

        if has_pitching:
            cur_pit = pitching_map.get(player_key)
            if cur_pit is None or parse_ip(ip) > parse_ip(cur_pit.get("IP", "0.0")):
                pitching_map[player_key] = {
                    "number": str(jersey_int) if jersey_int != 999 else effective_num,
                    "player": clean_name,
                    "position": pos or _DEFAULT_PITCH_POS,
                    "year": yr,
                    "ERA": era,
                    "WHIP": whip,
                    "W-L": wl,
                    "IP": ip,
                    "SO": so,
                    "_sort": jersey_int
                }

        if has_batting or has_pitching:
            p = players_map.get(jersey_int, {
                "jersey_number": jersey_int,
                "player_name": clean_name,
                "position": pos,
                "year": yr
            })
            if has_batting:
                p["batting_stats"] = {
                    "AVG": avg, "R": r, "H": h, "2B": d2, "3B": d3, "HR": hr, "RBI": rbi, "OPS": ops, "SLG%": slg
                }
            if has_pitching:
                p["pitching_stats"] = {
                    "ERA": era, "WHIP": whip, "W-L": wl, "IP": ip, "SO": so
                }
            players_map[jersey_int] = p

    hitting_list = list(hitting_map.values())
    pitching_list = list(pitching_map.values())

    for b in hitting_list:
        b.pop("AB", None)

    hitting_by_num = {b["number"]: {k: v for k, v in b.items() if k != "_sort"} for b in hitting_list}
    pitching_by_num = {p["number"]: {k: v for k, v in p.items() if k != "_sort"} for p in pitching_list}

    return hitting_list, pitching_list, hitting_by_num, pitching_by_num, players_map


# ── Sidearm HTML Table Parser (OLD STYLE + Oral Roberts) ──────────────────────
def try_extract_sidearm_html(soup: BeautifulSoup, roster_by_num: Dict[str, Any], roster_list: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any], Dict[str, Any], Dict[int, Any]]:
    hitting_list, pitching_list = [], []
    hitting_by_num, pitching_by_num = {}, {}
    players_map = {}

    def extract_rows(table: Any, is_pitching: bool = False):
        if not table:
            return []
        rows_data = []
        thead = table.find("thead")
        header_cols = []
        if thead:
            last_head = thead.find_all("tr")[-1]
            header_cols = [th.get_text(" ", strip=True).upper() for th in last_head.find_all(["th", "td"])]

        tbody = table.find("tbody") or table
        for tr in tbody.find_all("tr"):
            if "footer_row" in (tr.get("class") or []) or tr.find("th", attrs={"colspan": True}):
                continue
            cells = tr.find_all(["td", "th"])
            if len(cells) < 4:
                continue

            num_span = tr.find("span", class_="mobile-jersey-number")
            raw_num = num_span.get_text(strip=True) if num_span else ""
            if not raw_num:
                num_td = tr.find("td", class_=lambda c: c and "hide-on-medium-down" in c)
                if num_td:
                    raw_num = num_td.get_text(strip=True)

            name_tag = tr.find("a", attrs={"data-player-id": True}) or tr.find("th", scope="row") or tr.find("a")
            raw_name = name_tag.get_text(" ", strip=True) if name_tag else ""

            if raw_num and raw_name.startswith(raw_num):
                raw_name = raw_name[len(raw_num):].strip()

            raw_name = format_player_name(raw_name)
            if not is_valid_player_name(raw_name):
                continue

            cell_map = {}
            for idx, c in enumerate(cells):
                label = (c.get("data-label") or (header_cols[idx] if idx < len(header_cols) else "")).strip().upper()
                if label:
                    cell_map[label] = c.get_text(" ", strip=True)

            clean_num, clean_name, pos, yr = match_roster_meta(raw_num, raw_name, roster_by_num, roster_list)
            effective_num = clean_num or raw_num
            try:
                jersey_int = int(effective_num) if effective_num.isdigit() else 999
            except ValueError:
                jersey_int = 999

            if not is_pitching:
                avg = clean_avg(cell_map.get("AVG"))
                ab = clean_val(cell_map.get("AB"))
                r = clean_val(cell_map.get("R"))
                h = clean_val(cell_map.get("H"))
                d2 = clean_val(cell_map.get("2B"))
                d3 = clean_val(cell_map.get("3B"))
                hr = clean_val(cell_map.get("HR"))
                rbi = clean_val(cell_map.get("RBI"))
                ops = clean_avg(cell_map.get("OPS"))
                slg = clean_avg(cell_map.get("SLG%"))
                if parse_float(ab) > 0 or parse_float(h) > 0 or parse_float(r) > 0:
                    rows_data.append({
                        "number": str(jersey_int) if jersey_int != 999 else effective_num,
                        "player": clean_name, "position": pos, "year": yr,
                        "AVG": avg, "R": r, "H": h, "2B": d2, "3B": d3, "HR": hr, "RBI": rbi, "OPS": ops, "SLG%": slg,
                        "_sort": jersey_int
                    })
            else:
                era = clean_rate(cell_map.get("ERA"))
                whip = clean_rate(cell_map.get("WHIP"))
                wl = clean_wl(cell_map.get("W-L"))
                ip = clean_ip(cell_map.get("IP"))
                so = clean_val(cell_map.get("SO"))
                if parse_ip(ip) > 0 or era != "-":
                    rows_data.append({
                        "number": str(jersey_int) if jersey_int != 999 else effective_num,
                        "player": clean_name, "position": pos or _DEFAULT_PITCH_POS, "year": yr,
                        "ERA": era, "WHIP": whip, "W-L": wl, "IP": ip, "SO": so,
                        "_sort": jersey_int
                    })
        return rows_data

    bat_sec = soup.find(id="individual-overall-batting") or soup.find(id="overall-batting")
    bat_tbl = bat_sec.find("table") if bat_sec else None
    if not bat_tbl:
        for t in soup.find_all("table"):
            cap = t.find("caption")
            if cap and "batting" in cap.get_text().lower() and "overall" in cap.get_text().lower():
                bat_tbl = t
                break
    hitting_list = extract_rows(bat_tbl, is_pitching=False)

    pit_sec = soup.find(id="individual-overall-pitching") or soup.find(id="overall-pitching")
    pit_tbl = pit_sec.find("table") if pit_sec else None
    if not pit_tbl:
        for t in soup.find_all("table"):
            cap = t.find("caption")
            if cap and "pitching" in cap.get_text().lower() and "overall" in cap.get_text().lower():
                pit_tbl = t
                break
    pitching_list = extract_rows(pit_tbl, is_pitching=True)

    for b in hitting_list:
        j = b["_sort"]
        hitting_by_num[b["number"]] = {k: v for k, v in b.items() if k != "_sort"}
        p = players_map.get(j, {"jersey_number": j, "player_name": b["player"], "position": b["position"], "year": b["year"]})
        p["batting_stats"] = {k: b[k] for k in BATTING_FIELDS}
        players_map[j] = p

    for pit in pitching_list:
        j = pit["_sort"]
        pitching_by_num[pit["number"]] = {k: v for k, v in pit.items() if k != "_sort"}
        p = players_map.get(j, {"jersey_number": j, "player_name": pit["player"], "position": pit["position"], "year": pit["year"]})
        p["pitching_stats"] = {k: pit[k] for k in PITCHING_FIELDS}
        players_map[j] = p

    hitting_list.sort(key=lambda x: x.pop("_sort", 999))
    pitching_list.sort(key=lambda x: x.pop("_sort", 999))

    return hitting_list, pitching_list, hitting_by_num, pitching_by_num, players_map


# ── StatBroadcast Parser (NDSU STYLE: Batting & Pitching) ─────────────────────
def parse_statbroadcast(html: str, roster_by_num: Dict[str, Any], roster_list: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any], Dict[str, Any], Dict[int, Any]]:
    soup = BeautifulSoup(html, "html.parser")
    hitting_list, pitching_list = [], []
    hitting_by_num, pitching_by_num = {}, {}
    players_map = {}

    for table in soup.find_all("table"):
        rows = [[c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])] for tr in table.find_all("tr")]
        if not rows:
            continue

        header_idx_bat = None
        header_idx_pit = None

        for i, r in enumerate(rows):
            r_low = [c.lower() for c in r]
            if "avg" in r_low and "ab" in r_low and header_idx_bat is None:
                header_idx_bat = i
            elif "era" in r_low and "w-l" in r_low and header_idx_pit is None:
                header_idx_pit = i

        # ── Parse Batting Table ──
        if header_idx_bat is not None:
            cols = [c.lower() for c in rows[header_idx_bat]]
            def col_b(names):
                for n in names:
                    if n in cols:
                        return cols.index(n)
                return None

            c_p, c_avg, c_ab, c_r, c_h = col_b(["player", "name"]), col_b(["avg"]), col_b(["ab"]), col_b(["r"]), col_b(["h"])
            c_2b, c_3b, c_hr, c_rbi = col_b(["2b"]), col_b(["3b"]), col_b(["hr"]), col_b(["rbi"])
            c_slg, c_obp, c_ops = col_b(["slg%", "slg"]), col_b(["ob%", "obp"]), col_b(["ops"])

            for r in rows[header_idx_bat + 1:]:
                if len(r) <= 3:
                    continue
                raw_name = r[c_p] if c_p is not None and c_p < len(r) else r[0]
                if not is_valid_player_name(raw_name) or raw_name.lower().startswith("total") or raw_name.lower().startswith("opponent"):
                    continue

                clean_num, clean_name, pos, yr = match_roster_meta("", raw_name, roster_by_num, roster_list)
                num = clean_num
                try:
                    jersey_int = int(num) if num.isdigit() else 999
                except ValueError:
                    jersey_int = 999

                ab = clean_val(r[c_ab]) if c_ab is not None and c_ab < len(r) else "0"
                h = clean_val(r[c_h]) if c_h is not None and c_h < len(r) else "0"
                rn = clean_val(r[c_r]) if c_r is not None and c_r < len(r) else "0"
                if parse_float(ab) > 0 or parse_float(h) > 0 or parse_float(rn) > 0:
                    ops = clean_avg(r[c_ops]) if c_ops is not None and c_ops < len(r) else compute_ops(r[c_obp] if c_obp is not None and c_obp < len(r) else "0", r[c_slg] if c_slg is not None and c_slg < len(r) else "0")
                    bat = {
                        "number": num, "player": clean_name, "position": pos, "year": yr,
                        "AVG": clean_avg(r[c_avg]) if c_avg is not None and c_avg < len(r) else ".000",
                        "R": rn, "H": h, "2B": clean_val(r[c_2b]) if c_2b is not None and c_2b < len(r) else "0",
                        "3B": clean_val(r[c_3b]) if c_3b is not None and c_3b < len(r) else "0", "HR": clean_val(r[c_hr]) if c_hr is not None and c_hr < len(r) else "0",
                        "RBI": clean_val(r[c_rbi]) if c_rbi is not None and c_rbi < len(r) else "0", "OPS": ops,
                        "SLG%": clean_avg(r[c_slg]) if c_slg is not None and c_slg < len(r) else ".000",
                        "_sort": jersey_int
                    }
                    hitting_list.append(bat)
                    hitting_by_num[num] = {k: v for k, v in bat.items() if k != "_sort"}
                    p = players_map.get(jersey_int, {"jersey_number": jersey_int, "player_name": clean_name, "position": pos, "year": yr})
                    p["batting_stats"] = {k: bat[k] for k in BATTING_FIELDS}
                    players_map[jersey_int] = p

        # ── Parse Pitching Table ──
        if header_idx_pit is not None:
            cols = [c.lower() for c in rows[header_idx_pit]]
            def col_p(names):
                for n in names:
                    if n in cols:
                        return cols.index(n)
                return None

            c_p = col_p(["player", "name"])
            c_era = col_p(["era"])
            c_wl = col_p(["w-l", "wl"])
            c_ip = col_p(["ip"])
            c_h = col_p(["h"])
            c_bb = col_p(["bb"])
            c_so = col_p(["so"])

            for r in rows[header_idx_pit + 1:]:
                if len(r) <= 3:
                    continue
                raw_name = r[c_p] if c_p is not None and c_p < len(r) else r[0]
                if not is_valid_player_name(raw_name) or raw_name.lower().startswith("total") or raw_name.lower().startswith("opponent"):
                    continue

                clean_num, clean_name, pos, yr = match_roster_meta("", raw_name, roster_by_num, roster_list)
                num = clean_num
                try:
                    jersey_int = int(num) if num.isdigit() else 999
                except ValueError:
                    jersey_int = 999

                era = clean_rate(r[c_era]) if c_era is not None and c_era < len(r) else "-"
                wl = clean_wl(r[c_wl]) if c_wl is not None and c_wl < len(r) else "0-0"
                ip = clean_ip(r[c_ip]) if c_ip is not None and c_ip < len(r) else "0.0"
                h = clean_val(r[c_h]) if c_h is not None and c_h < len(r) else "0"
                bb = clean_val(r[c_bb]) if c_bb is not None and c_bb < len(r) else "0"
                so = clean_val(r[c_so]) if c_so is not None and c_so < len(r) else "0"
                whip = compute_whip(bb, h, ip)

                if parse_ip(ip) > 0 or era != "-":
                    pit = {
                        "number": num, "player": clean_name, "position": pos or _DEFAULT_PITCH_POS, "year": yr,
                        "ERA": era, "WHIP": whip, "W-L": wl, "IP": ip, "SO": so,
                        "_sort": jersey_int
                    }
                    pitching_list.append(pit)
                    pitching_by_num[num] = {k: v for k, v in pit.items() if k != "_sort"}
                    p = players_map.get(jersey_int, {"jersey_number": jersey_int, "player_name": clean_name, "position": pos or _DEFAULT_PITCH_POS, "year": yr})
                    p["pitching_stats"] = {k: pit[k] for k in PITCHING_FIELDS}
                    players_map[jersey_int] = p

    hitting_list.sort(key=lambda x: x.pop("_sort", 999))
    pitching_list.sort(key=lambda x: x.pop("_sort", 999))

    return hitting_list, pitching_list, hitting_by_num, pitching_by_num, players_map


# ── Unified Extractor Router ──────────────────────────────────────────────────
def _has_rows(res: Any) -> bool:
    return bool(res and (res[0] or res[1]))

def extract_stats(stats_html: str, roster_html: str, school_meta: Dict[str, Any], year: str, roster_used_url: str = "") -> Dict[str, Any]:
    global _DEFAULT_PITCH_POS
    sport = school_meta.get("sport", "baseball")
    _DEFAULT_PITCH_POS = "P" if sport == "softball" else "RHP"

    roster_by_num, roster_list = parse_roster_page(roster_html)
    logger.debug("[%s] parsed %d roster records (%d mapped with jersey #s)", school_meta["name"], len(roster_list), len(roster_by_num))

    soup = BeautifulSoup(stats_html, "html.parser")
    style = school_meta.get("type", "sidearm")

    if style == "statbroadcast":
        attempts = [
            lambda: parse_statbroadcast(stats_html, roster_by_num, roster_list),
            lambda: try_extract_nuxt(soup, roster_by_num, roster_list),
            lambda: try_extract_sidearm_html(soup, roster_by_num, roster_list),
        ]
    elif style == "old":
        attempts = [
            lambda: try_extract_sidearm_html(soup, roster_by_num, roster_list),
            lambda: try_extract_nuxt(soup, roster_by_num, roster_list),
        ]
    else:  # "sidearm" = new style
        attempts = [
            lambda: try_extract_nuxt(soup, roster_by_num, roster_list),
            lambda: try_extract_sidearm_html(soup, roster_by_num, roster_list),
        ]

    res = None
    for i, attempt in enumerate(attempts):
        if i > 0:
            logger.debug("[%s] Primary parser found nothing — trying fallback parser #%d...", school_meta["name"], i)
        res = attempt()
        if _has_rows(res):
            break

    if res is None:
        res = ([], [], {}, {}, {})

    hitting_list, pitching_list, hitting_by_num, pitching_by_num, players_map = res

    hitting_list.sort(key=lambda x: x.pop("_sort", 999))
    pitching_list.sort(key=lambda x: x.pop("_sort", 999))
    players_sorted = [players_map[k] for k in sorted(players_map.keys())]

    now = now_iso()
    return {
        "team_id": school_meta["id"],
        "team": school_meta["name"],
        "sport": sport,
        "season": year,
        "source": school_meta["stats_url"].format(year=year),
        "source_roster": roster_used_url or (school_meta.get("roster_candidates", [""])[0] if school_meta.get("roster_candidates") else ""),
        "status": "ok" if (hitting_list or pitching_list) else "empty",
        "last_scan": now,
        "last_updated": now,
        "generated_at": now,
        "players": players_sorted,
        "hitting": hitting_list,
        "pitching": pitching_list,
        "batters": hitting_list,
        "pitchers": pitching_list,
        "hitting_by_number": hitting_by_num,
        "pitching_by_number": pitching_by_num,
        "batters_by_number": hitting_by_num,
        "pitchers_by_number": pitching_by_num
    }


# ── Fetch Helpers ──────────────────────────────────────────────────────────────
def fetch_html_static(url: str) -> str:
    req = urllib.request.Request(url, headers=FETCH_HEADERS)
    with urllib.request.urlopen(req, timeout=25) as r:
        return r.read().decode("utf-8", errors="replace")

async def fetch_page_html(context: BrowserContext, url: str) -> Optional[str]:
    page: Optional[Page] = None
    try:
        page = await context.new_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        try:
            await page.wait_for_selector("script#__NUXT_DATA__, table, .sidearm-roster-player", state="attached", timeout=12000)
        except Exception:
            await page.wait_for_timeout(1000)
        return await page.content()
    except Exception as e:
        logger.debug(f"Failed to fetch {url}: {e}")
        return None
    finally:
        if page:
            await page.close()

async def fetch_best_roster(context: BrowserContext, candidates: List[str], year: str) -> Tuple[str, str]:
    best_html = ""
    best_url = ""
    max_count = 0
    for cand in candidates:
        url = cand.format(year=year)
        html = await fetch_page_html(context, url)
        if not html:
            continue
        _, r_list = parse_roster_page(html)
        if len(r_list) > max_count:
            max_count = len(r_list)
            best_html = html
            best_url = url
        if max_count >= 15:
            break
    return best_html, best_url


# ── Output & Preservation Helpers ─────────────────────────────────────────────
def read_existing_json(out_path: str) -> Dict[str, Any]:
    try:
        with open(out_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def _strip_volatile(d: Dict[str, Any]) -> Dict[str, Any]:
    """Strip dynamic timestamps and metadata for content equality check."""
    return {k: v for k, v in d.items() if k not in ("generated_at", "updated_at", "last_scan", "last_updated")}

def _parse_ts(s: str) -> Optional[datetime]:
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None

def snapshot_updated_times(docs_dir: str) -> Dict[str, str]:
    """Map of file stem (e.g. st_thomas_baseball) -> last_updated for all team files in docs_dir."""
    snap: Dict[str, str] = {}
    docs_path = Path(docs_dir)
    if not docs_path.exists():
        return snap
    for path in docs_path.glob("*.json"):
        if path.name == RUN_STATUS_FILE:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(data, dict):
            snap[path.stem] = str(data.get("last_updated") or data.get("generated_at") or "")
    return snap

def write_run_status(docs_dir: str, before: Dict[str, str]) -> None:
    """Writes last_scan.json with sport-wide last_scan, last_updated, and teams_updated."""
    after = snapshot_updated_times(docs_dir)
    teams_updated = sorted(slug for slug, ts in after.items() if before.get(slug) != ts)
    stamps = [d for d in (_parse_ts(ts) for ts in after.values()) if d]
    payload = {
        "sport": "diamondsports",
        "last_scan": now_iso(),
        "last_updated": max(stamps).isoformat() if stamps else None,
        "teams_updated": teams_updated,
    }
    docs_path = Path(docs_dir)
    docs_path.mkdir(parents=True, exist_ok=True)
    (docs_path / RUN_STATUS_FILE).write_text(json.dumps(payload, indent=2), encoding="utf-8")
    logger.info(f"Run status written to {RUN_STATUS_FILE}: {len(teams_updated)} team(s) updated this run")

def save_team_json_safely(out_path: str, stats_payload: Dict[str, Any]) -> bool:
    """
    Saves JSON safely with dual-timestamps:
    1. Empty-scrape safeguard: If new scrape has 0 players but old file has data for
       this school/opponent, keep old data even if the source URL changed across seasons.
    2. Dual timestamps: last_scan is updated on every run. last_updated only changes
       when hitting, pitching, or player records change.
    """
    existing = read_existing_json(out_path)
    has_new = bool(stats_payload.get("hitting") or stats_payload.get("pitching") or stats_payload.get("players"))
    has_old = bool(existing.get("hitting") or existing.get("pitching") or existing.get("players"))
    same_source = existing.get("source") == stats_payload.get("source")
    team_name = stats_payload.get("team", os.path.basename(out_path))

    is_non_conf = str(stats_payload.get("team_id", "")).startswith("non_conf_")
    same_team = (existing.get("team_id") == stats_payload.get("team_id")) and (not is_non_conf or same_source)

    # 1. Empty scrape safeguard
    if not has_new and has_old and same_team:
        logger.warning(f"[{team_name}] New scrape found 0 players — keeping existing {os.path.basename(out_path)}")
        return False

    now = now_iso()
    stats_payload["last_scan"] = now

    # 2. Content comparison
    if existing and same_team:
        old_clean = _strip_volatile(existing)
        new_clean = _strip_volatile(stats_payload)

        if old_clean == new_clean:
            # Stats did NOT change: Keep previous last_updated, update last_scan only
            stats_payload["last_updated"] = existing.get("last_updated") or existing.get("generated_at") or now
            stats_payload["generated_at"] = stats_payload["last_updated"]  # backwards compatibility

            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(stats_payload, f, indent=2)
            logger.info(f"[{team_name}] Stats unchanged — updated last_scan ({now[:16]})")
            return True

    # Stats CHANGED: Update both timestamps
    stats_payload["last_updated"] = now
    stats_payload["generated_at"] = now

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(stats_payload, f, indent=2)
    logger.info(f"[{team_name}] Fresh stats found! Updated last_updated ({now[:16]})")
    return True

def write_empty_non_conf(docs_dir: str, sport: str, year: str) -> None:
    """
    Writes a placeholder non_conf_<sport>.json when no opponent is configured, so
    front-end fetches never 404. Skips the write if a placeholder already exists.
    """
    out_file = f"non_conf_{sport}.json"
    out_path = os.path.join(docs_dir, out_file)

    existing = read_existing_json(out_path)
    if existing.get("status") == "empty" and not existing.get("source"):
        return

    now = now_iso()
    payload = {
        "team_id": f"non_conf_{sport}",
        "team": "Non-Conf",
        "sport": sport,
        "season": year,
        "source": "",
        "source_roster": "",
        "status": "empty",
        "message": "No Non-Conf opponent loaded. Add a stats link to non_conf_config.json.",
        "last_scan": now,
        "last_updated": now,
        "generated_at": now,
        "players": [],
        "hitting": [],
        "pitching": [],
        "batters": [],
        "pitchers": [],
        "hitting_by_number": {},
        "pitching_by_number": {},
        "batters_by_number": {},
        "pitchers_by_number": {},
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    logger.info(f"Non-Conf ({sport}) slot is empty - wrote placeholder {out_file}")


# ── Excel Export (Dedicated BATTERS and PITCHERS Sheets) ──────────────────────
def _away_year(y: Any) -> str:
    y = str(y or "").strip().upper()
    return f"{y.title()}." if y else ""

def _batter_stat_values(p: Dict[str, Any]) -> List[Any]:
    """Returns [AVG, OPS, HR, RBI] for a batter row."""
    b_stats = p.get("batting_stats") or p
    avg = str(b_stats.get("AVG") or p.get("AVG") or ".000")
    ops = str(b_stats.get("OPS") or p.get("OPS") or ".000")
    hr = str(b_stats.get("HR") or p.get("HR") or "0")
    rbi = str(b_stats.get("RBI") or p.get("RBI") or "0")
    return [avg, ops, hr, rbi]

def _pitcher_stat_values(p: Dict[str, Any]) -> List[Any]:
    """Returns [IP, ERA, WHIP, SO] for a pitcher row."""
    pit = p.get("pitching_stats") or p
    ip = str(pit.get("IP") or p.get("IP") or "0.0")
    era = str(pit.get("ERA") or p.get("ERA") or "-")
    whip = str(pit.get("WHIP") or p.get("WHIP") or "-")
    so = str(pit.get("SO") or p.get("SO") or "0")
    return [ip, era, whip, so]

def _write_section_to_sheet(
    ws: Any,
    c0: int,
    title: str,
    headers: List[str],
    players: List[Dict[str, Any]],
    stat_fn: Any,
    default_pos: str,
    bg_color: str,
    text_color: str,
    away: bool
) -> None:
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    # Banner Header (Row 1)
    ws.merge_cells(start_row=1, start_column=c0, end_row=1, end_column=c0 + SECTION_COL_WIDTH - 1)
    t = ws.cell(row=1, column=c0, value=title)
    t.fill = PatternFill(start_color=bg_color, end_color=bg_color, fill_type="solid")
    t.font = Font(name="Calibri", size=11, bold=True, color=text_color)
    t.alignment = Alignment(horizontal="center", vertical="center")

    # Column Headers (Row 2)
    for i, h in enumerate(headers):
        c = ws.cell(row=2, column=c0 + i, value=h)
        c.font = Font(name="Calibri", size=11, bold=True)
        c.alignment = Alignment(horizontal="left" if i == 2 else "center", vertical="center")
        ws.column_dimensions[get_column_letter(c0 + i)].width = EXCEL_COL_WIDTHS[i]

    # Pre-fill NUM column with jersey numbers 1-99 across rows 3-101
    for n in range(1, 100):
        ws.cell(row=n + 2, column=c0, value=n)

    # Place players by jersey number
    extra_row = 103
    for p in players:
        num_str = str(p.get("jersey_number") or p.get("number") or "").strip()
        if num_str.isdigit() and 1 <= int(num_str) <= 99 and not ws.cell(row=int(num_str) + 2, column=c0 + 2).value:
            r = int(num_str) + 2
        else:
            r = extra_row
            extra_row += 1
            ws.cell(row=r, column=c0, value=int(num_str) if num_str.isdigit() else num_str)

        pos = str(p.get("position") or default_pos)
        name = str(p.get("player_name") or p.get("player") or p.get("name") or "")
        year = str(p.get("year") or "")

        # Column B/2: POS, Column C/3: NAME, Column D/4: YEAR
        ws.cell(row=r, column=c0 + 1, value=pos.upper())
        ws.cell(row=r, column=c0 + 2, value=name if away else name.upper())
        ws.cell(row=r, column=c0 + 3, value=_away_year(year) if away else year.upper())

        # Column E-H/5-8: Stat Columns
        for idx_s, val in enumerate(stat_fn(p)):
            if val is None:
                continue
            stat_cell = ws.cell(row=r, column=c0 + 4 + idx_s, value=val)
            if isinstance(val, str):
                stat_cell.number_format = "@"

def export_st_thomas_diamond_workbooks(
    docs_dir: str,
    sports: List[str],
    all_teams: List[Dict[str, Any]]
) -> None:
    """
    Builds docs/diamondsports/YYYYMMDD_TAPbot<Sport>Roster.xlsx and
    docs/diamondsports/st_thomas_<sport>_roster.xlsx with BATTERS and PITCHERS sheets.
    """
    try:
        import openpyxl
    except ImportError:
        logger.warning("openpyxl is not installed - skipping Excel export (pip install openpyxl)")
        return

    docs_path = Path(docs_dir)
    today_str = datetime.now().strftime("%Y%m%d")

    for sport in sports:
        home_slug = EXCEL_HOME_SLUGS.get(sport)
        if not home_slug:
            continue

        home_file = docs_path / f"{home_slug}.json"
        home_data = read_existing_json(str(home_file))
        home_batters = home_data.get("batters") or home_data.get("hitting") or []
        home_pitchers = home_data.get("pitchers") or home_data.get("pitching") or []

        if not home_batters and not home_pitchers:
            logger.warning(f"[{home_slug}] no player data in JSON - skipping Excel export")
            continue

        wb = openpyxl.Workbook()
        
        # ── Sheet 1: BATTERS ──
        ws_batters = wb.active
        ws_batters.title = "BATTERS"
        ws_batters.freeze_panes = "A3"

        # ── Sheet 2: PITCHERS ──
        ws_pitchers = wb.create_sheet(title="PITCHERS")
        ws_pitchers.freeze_panes = "A3"

        home_bg, home_text = TEAM_COLORS.get(home_slug, ("510C76", "FFFFFF"))

        # Write Home Team Sections
        _write_section_to_sheet(
            ws_batters,
            c0=1,
            title="HOME BATTERS",
            headers=BATTER_HEADERS,
            players=home_batters,
            stat_fn=_batter_stat_values,
            default_pos="INF",
            bg_color=home_bg,
            text_color=home_text,
            away=False
        )

        _write_section_to_sheet(
            ws_pitchers,
            c0=1,
            title="HOME PITCHERS",
            headers=PITCHER_HEADERS,
            players=home_pitchers,
            stat_fn=_pitcher_stat_values,
            default_pos="P" if sport == "softball" else "RHP",
            bg_color=home_bg,
            text_color=home_text,
            away=False
        )

        # Write Away Team Sections
        away_cfgs = [t for t in all_teams if t.get("sport") == sport and t["id"] != home_slug]
        away_cfgs.sort(key=lambda t: (t["id"].startswith("non_conf_"), t["name"].lower()))

        for k, cfg in enumerate(away_cfgs):
            away_file = docs_path / cfg.get("out_file", f"{cfg['id']}.json")
            away_data = read_existing_json(str(away_file))

            away_batters = [
                p for p in (away_data.get("batters") or away_data.get("hitting") or [])
                if str(p.get("player_name") or p.get("player") or p.get("name") or "").strip()
            ]
            away_pitchers = [
                p for p in (away_data.get("pitchers") or away_data.get("pitching") or [])
                if str(p.get("player_name") or p.get("player") or p.get("name") or "").strip()
            ]

            c0 = (SECTION_COL_WIDTH + AWAY_GAP_COLS) + 1 + k * (SECTION_COL_WIDTH + AWAY_GAP_COLS)

            if cfg["id"].startswith("non_conf_") or cfg["id"] not in TEAM_COLORS:
                bg_color, text_color = DEFAULT_NON_CONF_COLORS
            else:
                bg_color, text_color = TEAM_COLORS[cfg["id"]]

            _write_section_to_sheet(
                ws_batters,
                c0=c0,
                title=f"AWAY BATTERS - {cfg['name'].upper()}",
                headers=BATTER_HEADERS,
                players=away_batters,
                stat_fn=_batter_stat_values,
                default_pos="INF",
                bg_color=bg_color,
                text_color=text_color,
                away=True
            )

            _write_section_to_sheet(
                ws_pitchers,
                c0=c0,
                title=f"AWAY PITCHERS - {cfg['name'].upper()}",
                headers=PITCHER_HEADERS,
                players=away_pitchers,
                stat_fn=_pitcher_stat_values,
                default_pos="P" if sport == "softball" else "RHP",
                bg_color=bg_color,
                text_color=text_color,
                away=True
            )

        # File names: YYYYMMDD_TAPbot<Sport>Roster.xlsx and canonical st_thomas_<sport>_roster.xlsx
        sport_title = "Baseball" if sport == "baseball" else "Softball"
        dated_filename = f"{today_str}_TAPbot{sport_title}Roster.xlsx"
        canonical_filename = f"st_thomas_{sport}_roster.xlsx"

        docs_path.mkdir(parents=True, exist_ok=True)
        
        dated_path = docs_path / dated_filename
        canonical_path = docs_path / canonical_filename

        try:
            wb.save(dated_path)
            wb.save(canonical_path)
            logger.info(f"✓ Exported {dated_filename} & {canonical_filename}: BATTERS and PITCHERS tabs (Home + {len(away_cfgs)} Away teams)")
        except Exception as e:
            logger.error(f"[{home_slug}] could not save {dated_filename}: {e}")


# ── Concurrent Team Scraper ────────────────────────────────────────────────────
async def _fetch_and_extract(
    context: BrowserContext,
    school: Dict[str, Any],
    year: str
) -> Dict[str, Any]:
    stats_url = school["stats_url"].format(year=year)
    candidates = school.get("roster_candidates", [])

    async def _get_stats():
        if school.get("type") == "statbroadcast":
            try:
                return await asyncio.to_thread(fetch_html_static, stats_url)
            except Exception:
                fb = school.get("fallback_stats_url", school["stats_url"]).format(year=year)
                return await fetch_page_html(context, fb)
        return await fetch_page_html(context, stats_url)

    stats_html, (roster_html, roster_used_url) = await asyncio.gather(
        _get_stats(),
        fetch_best_roster(context, candidates, year)
    )
    return extract_stats(stats_html or "", roster_html or "", school, year, roster_used_url)


async def scrape_single_school(
    context: BrowserContext,
    school: Dict[str, Any],
    year: str,
    docs_dir: str,
    semaphore: asyncio.Semaphore,
    allow_year_fallback: bool = True
) -> Tuple[str, bool]:
    async with semaphore:
        style_desc = f"{school.get('type', 'sidearm')} style"
        logger.info(f"Processing {school['name']} ({school['sport'].title()}, {style_desc})...")

        try:
            payload = await _fetch_and_extract(context, school, year)

            # Fall back one season if this year's pages have no stats yet.
            if (payload["status"] == "empty" and allow_year_fallback
                    and year.isdigit() and "{year}" in school["stats_url"]):
                prev = str(int(year) - 1)
                logger.warning(f"[{school['name']}] No {year} stats yet - trying {prev} fallback...")
                prev_payload = await _fetch_and_extract(context, school, prev)
                if prev_payload["status"] == "ok":
                    payload = prev_payload

            out_path = os.path.join(docs_dir, school["out_file"])
            total_players = len(payload.get("players", []))
            batters_count = len(payload.get("hitting", []))
            pitchers_count = len(payload.get("pitching", []))
            logger.info(f"[{school['name']}] {total_players} players ({batters_count} batters, {pitchers_count} pitchers)")

            written = save_team_json_safely(out_path, payload)
            return school["id"], written
        except Exception as e:
            logger.error(f"[{school['name']}] Error processing: {e}")
            return school["id"], False


# ── Main Async Runner ──────────────────────────────────────────────────────────
async def run(args: argparse.Namespace) -> None:
    current_year = datetime.now().year
    explicit_year = bool(args.year)
    year = str(args.year or current_year)
    docs_dir = args.docs_dir
    os.makedirs(docs_dir, exist_ok=True)

    before_snapshot = snapshot_updated_times(docs_dir)

    sports = SPORTS if args.sport == "all" else [args.sport]

    schools_to_scrape = [t for t in TEAMS if t["sport"] in sports]
    non_conf_teams = load_non_conf_teams(sports)
    schools_to_scrape += non_conf_teams
    all_teams_snapshot = list(schools_to_scrape)

    if not args.school:
        loaded_sports = {t["sport"] for t in non_conf_teams}
        for sport in sports:
            if sport not in loaded_sports:
                write_empty_non_conf(docs_dir, sport, year)

    if args.school:
        key = args.school.lower()
        schools_to_scrape = [
            t for t in schools_to_scrape
            if t["id"] == key or t["id"].replace("_baseball", "").replace("_softball", "") == key
        ]

    logger.info(f"=== Starting Scraping for {len(schools_to_scrape)} Diamond Sports Team(s) (Sport: {args.sport}) -> {docs_dir} ===")
    start_time = time.time()

    semaphore = asyncio.Semaphore(CONCURRENCY_LIMIT)

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"]
        )
        context = await browser.new_context(
            user_agent=FETCH_HEADERS["User-Agent"],
            viewport={"width": 1280, "height": 800}
        )

        # Block media/fonts/images to drastically speed up network transfers
        await context.route(
            "**/*",
            lambda route: route.abort()
            if route.request.resource_type in {"image", "media", "font"}
            else route.continue_()
        )

        tasks = [
            scrape_single_school(
                context, school, year, docs_dir, semaphore,
                allow_year_fallback=not explicit_year
            )
            for school in schools_to_scrape
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        for res in results:
            if isinstance(res, Exception):
                logger.error(f"Scrape subtask raised exception: {res!r}")

        await browser.close()

    # Write overall status file for diamond sports
    write_run_status(docs_dir, before_snapshot)

    # Build St. Thomas roster Excel workbooks for Baseball and/or Softball
    export_st_thomas_diamond_workbooks(docs_dir, sports, all_teams_snapshot)

    logger.info(f"Finished in {time.time() - start_time:.1f}s")


def main() -> None:
    parser = argparse.ArgumentParser(description="Summit League Baseball & Softball Stats Scraper")
    parser.add_argument("--year", default=None, help="Season year (default: current year, automatically falls back to previous year if empty)")
    parser.add_argument("--sport", default="all", choices=["all", "baseball", "softball"], help="Which sport(s) to scrape")
    parser.add_argument("--docs-dir", default=DEFAULT_DOCS_DIR, help="Output destination folder")
    parser.add_argument("--school", default=None, help="Scrape one school by ID (e.g. omaha_softball) or short name (e.g. omaha)")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
