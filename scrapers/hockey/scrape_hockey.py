#!/usr/bin/env python3
"""
scrapers/hockey/scrape_hockey.py
Multi-division collegiate ice hockey player & team stats scraper:
  - NCHC Men's Hockey (10 conference programs + non-conference slot)
  - WCHA Women's Hockey (8 conference programs + non-conference slot)

Site styles ("style" in TEAMS_CONFIG):
  - "new"  Sidearm Nuxt/Vue (Skaters/Goaltenders dropdown + Team Stats tab)
  - "old"  Sidearm jQuery UI tabs (grouped two-row headers, section-title rows)
  - "asu"  Arizona State (WMT Digital) - stats app inside an <iframe> (own pipeline)

Output (repo-relative, resolved from this script's location):
  docs/hockey/<slug>.json
  docs/hockey/st_thomas_mhockey_roster.xlsx  (Men's Excel roster export)
  docs/hockey/st_thomas_whockey_roster.xlsx  (Women's Excel roster export)
  docs/hockey/last_scan.json
  debug/<slug>_*.html|png   (only with --debug, only when a goalie step fails)

Excel Exports (TEAM ROSTERS sheet):
  - Both Men's and Women's workbooks feature:
    * Home roster in Cols A:H with St. Thomas Purple banner (#510C76, text #FFFFFF).
    * Away rosters shifted horizontally to the right with 2-column spacer gaps.
    * Away headers styled with each team's Primary Color (BKGD) and Secondary Color (text),
      defaulting to Light Grey (#D9D9D9) / Black text (#000000) for Non-Conference opponents.
    * Freeze panes set at A3.
    * Clean class year formatting matching the JSON and HTML site ("FR", "SO", "JR", "SR", "GR").
  - Men's Workbook Specifics:
    * Columns: NUM, NAME, POS, YEAR, GOALS/GAA, STAT 2/SV%, STAT 3/REC, STAT 4/SO
    * Fixed 1-99 jersey row grid across rows 3-101.
  - Women's Workbook Specifics:
    * Columns: NUM, FIRST NAME, LAST NAME, POS, YEAR, GOALS (REC), GP (GAA), ASSISTS (SV%)
    * Skater stats: Goals, Games Played, Assists.
    * Goalie stats: Record (W-L-T), Goals Against Average (GAA), Save Percentage (SV%).
    * Grouped team-by-team sequentially row-by-row (starting at Row 3).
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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup
from playwright.async_api import Browser, BrowserContext, Page, async_playwright

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("hockey_scraper")
sys.setrecursionlimit(20000)

# ── Dynamic Path Resolution ──────────────────────────────────────────────────
SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[1] if len(SCRIPT_DIR.parents) >= 2 else SCRIPT_DIR
OUT_DIR = REPO_ROOT / "docs" / "hockey"
DEBUG_DIR = REPO_ROOT / "debug"
NON_CONF_CONFIG_PATH = SCRIPT_DIR / "non_conf_config.json"
RUN_STATUS_FILE = "last_scan.json"

# EDIT 1: Game log integration imports
sys.path.insert(0, str(SCRIPT_DIR))
from game_logs import (GAME_LOG_RESULTS, GAME_LOG_ROLES, GAME_LOG_TARGETS,
                       apply_game_log, collect_game_log_new_style,
                       collect_game_log_old_style, resolve_game_log_roles)

CONCURRENCY_LIMIT = 5
MIN_ROSTER_ENTRIES = 8
GOALIE_SWITCH_ATTEMPTS = 3
DEBUG_MODE = False

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

# ── Teams Registry ───────────────────────────────────────────────────────────
TEAMS_CONFIG: List[Dict[str, Any]] = [
    # ═════════════════════════ NCHC MEN'S HOCKEY ═════════════════════════
    {
        "name": "St. Thomas",
        "slug": "st_thomas_mhockey",
        "gender": "men",
        "conference": "NCHC",
        "style": "new",
        "stats_url": "https://tommiesports.com/sports/mhockey/stats/2026-27",
        "roster_url": "https://tommiesports.com/sports/mhockey/roster/print",
    },
    {
        "name": "Arizona State",
        "slug": "arizona_state_mhockey",
        "gender": "men",
        "conference": "NCHC",
        "style": "asu",
        "stats_url": "https://thesundevils.com/sports/ice-hockey/stats",
        "roster_url": "https://thesundevils.com/sports/ice-hockey/roster?view=table",
    },
    {
        "name": "Colorado College",
        "slug": "colorado_college_mhockey",
        "gender": "men",
        "conference": "NCHC",
        "style": "old",
        "stats_url": "https://cctigers.com/sports/mens-ice-hockey/stats/2026-2027",
        "roster_url": "https://cctigers.com/sports/mens-ice-hockey/roster?print=true",
    },
    {
        "name": "Denver",
        "slug": "denver_mhockey",
        "gender": "men",
        "conference": "NCHC",
        "style": "new",
        "stats_url": "https://denverpioneers.com/sports/mens-ice-hockey/stats/2026-27",
        "roster_url": "https://denverpioneers.com/sports/mens-ice-hockey/roster/print",
    },
    {
        "name": "Miami (OH)",
        "slug": "miami_oh_mhockey",
        "gender": "men",
        "conference": "NCHC",
        "style": "new",
        "stats_url": "https://miamiredhawks.com/sports/mens-ice-hockey/stats/2026-27",
        "roster_url": "https://miamiredhawks.com/sports/mens-ice-hockey/roster/print",
    },
    {
        "name": "Minnesota Duluth",
        "slug": "minnesota_duluth_mhockey",
        "gender": "men",
        "conference": "NCHC",
        "style": "old",
        "stats_url": "https://umdbulldogs.com/sports/mens-ice-hockey/stats",
        "roster_url": "https://umdbulldogs.com/sports/mens-ice-hockey/roster?print=true",
    },
    {
        "name": "North Dakota",
        "slug": "north_dakota_mhockey",
        "gender": "men",
        "conference": "NCHC",
        "style": "old",
        "stats_url": "https://fightinghawks.com/sports/mens-ice-hockey/stats",
        "roster_url": "https://fightinghawks.com/sports/mens-ice-hockey/roster?print=true",
    },
    {
        "name": "Omaha",
        "slug": "omaha_mhockey",
        "gender": "men",
        "conference": "NCHC",
        "style": "new",
        "stats_url": "https://omahamavs.com/sports/mens-ice-hockey/stats/2026-27",
        "roster_url": "https://omahamavs.com/sports/mens-ice-hockey/roster/print",
    },
    {
        "name": "St. Cloud State",
        "slug": "st_cloud_state_mhockey",
        "gender": "men",
        "conference": "NCHC",
        "style": "new",
        "stats_url": "https://scsuhuskies.com/sports/mens-ice-hockey/stats/2026-27",
        "roster_url": "https://scsuhuskies.com/sports/mens-ice-hockey/roster/print",
    },
    {
        "name": "Western Michigan",
        "slug": "western_michigan_mhockey",
        "gender": "men",
        "conference": "NCHC",
        "style": "old",
        "stats_url": "https://wmubroncos.com/sports/mens-ice-hockey/stats",
        "roster_url": "https://wmubroncos.com/sports/mens-ice-hockey/roster?print=true",
    },

    # ═════════════════════════ WCHA WOMEN'S HOCKEY ═════════════════════════
    {
        "name": "St. Thomas",
        "slug": "st_thomas_whockey",
        "gender": "women",
        "conference": "WCHA",
        "style": "new",
        "stats_url": "https://tommiesports.com/sports/whockey/stats/2026-27",
        "roster_url": "https://tommiesports.com/sports/whockey/roster/print",
    },
    {
        "name": "Minnesota",
        "slug": "minnesota_whockey",
        "gender": "women",
        "conference": "WCHA",
        "style": "new",
        "stats_url": "https://gophersports.com/sports/womens-ice-hockey/stats/2026-27",
        "roster_url": "https://gophersports.com/sports/womens-ice-hockey/roster/print",
    },
    {
        "name": "Wisconsin",
        "slug": "wisconsin_whockey",
        "gender": "women",
        "conference": "WCHA",
        "style": "new",
        "stats_url": "https://uwbadgers.com/sports/womens-ice-hockey/stats/2026-27",
        "roster_url": "https://uwbadgers.com/sports/womens-ice-hockey/roster/print",
    },
    {
        "name": "Ohio State",
        "slug": "ohio_state_whockey",
        "gender": "women",
        "conference": "WCHA",
        "style": "new",
        "stats_url": "https://ohiostatebuckeyes.com/sports/womens-ice-hockey/stats/2026-27",
        "roster_url": "https://ohiostatebuckeyes.com/sports/womens-ice-hockey/roster/print",
    },
    {
        "name": "St. Cloud State",
        "slug": "st_cloud_state_whockey",
        "gender": "women",
        "conference": "WCHA",
        "style": "new",
        "stats_url": "https://scsuhuskies.com/sports/womens-ice-hockey/stats/2026-27",
        "roster_url": "https://scsuhuskies.com/sports/womens-ice-hockey/roster/print",
    },
    {
        "name": "Bemidji State",
        "slug": "bemidji_state_whockey",
        "gender": "women",
        "conference": "WCHA",
        "style": "old",
        "stats_url": "https://bsubeavers.com/sports/womens-ice-hockey/stats/2026-27",
        "roster_url": "https://bsubeavers.com/sports/womens-ice-hockey/roster?print=true",
    },
    {
        "name": "Minnesota Duluth",
        "slug": "minnesota_duluth_whockey",
        "gender": "women",
        "conference": "WCHA",
        "style": "old",
        "stats_url": "https://umdbulldogs.com/sports/womens-ice-hockey/stats",
        "roster_url": "https://umdbulldogs.com/sports/whockey/roster?print=true",
    },
    {
        "name": "Minnesota State",
        "slug": "minnesota_state_whockey",
        "gender": "women",
        "conference": "WCHA",
        "style": "old",
        "stats_url": "https://msumavericks.com/sports/womens-ice-hockey/stats/2026-27?path=whockey",
        "roster_url": "https://msumavericks.com/sports/womens-ice-hockey/roster?print=true",
    },
]

TEAM_STAT_KEYS = [
    "goals_per_game", "goals_against_per_game", "shots_per_game", "shot_pct",
    "pp_pct", "pk_pct", "pen_per_game", "pim_per_game", "faceoff_pct",
]

# Official Primary / Secondary Hex Colors for Banner Background & Text
TEAM_COLORS: Dict[str, Tuple[str, str]] = {
    "st_thomas_mhockey": ("510C76", "FFFFFF"),        # Purple / White
    "st_thomas_whockey": ("510C76", "FFFFFF"),        # Purple / White
    "arizona_state_mhockey": ("8C1D40", "FFC627"),    # Maroon / Gold
    "colorado_college_mhockey": ("CC8A00", "000000"), # Gold / Black
    "denver_mhockey": ("BA0C2F", "A89968"),           # Crimson / Gold
    "miami_oh_mhockey": ("B61E2E", "000000"),          # Red / Black
    "minnesota_duluth_mhockey": ("7A0019", "FFCC33"), # Maroon / Gold
    "north_dakota_mhockey": ("009A44", "000000"),     # Kelly Green / Black
    "omaha_mhockey": ("000000", "D71920"),            # Black / Red
    "st_cloud_state_mhockey": ("CD1041", "000000"),   # Spirit Red / Black
    "western_michigan_mhockey": ("532E1F", "F1C500"), # Brown / Gold
    "minnesota_whockey": ("7A0019", "FFCC33"),        # Maroon / Gold
    "wisconsin_whockey": ("C5050C", "FFFFFF"),        # Badger Red / White
    "ohio_state_whockey": ("BB0000", "FFFFFF"),       # Scarlet / White
    "st_cloud_state_whockey": ("CD1041", "000000"),   # Spirit Red / Black
    "bemidji_state_whockey": ("004D44", "FFFFFF"),    # Forest Green / White
    "minnesota_duluth_whockey": ("7A0019", "FFCC33"), # Maroon / Gold
    "minnesota_state_whockey": ("480059", "F7E400"),  # Purple / Gold
}

DEFAULT_NON_CONF_COLORS = ("D9D9D9", "000000")  # Light Grey / Black Text

DISCARD_TERMS = {
    "team", "tm", "total", "totals", "opponent", "opponents", "opp",
    "season", "overall", "conference", "goals", "assists", "points", "shots",
    "penalties", "penalty minutes", "power play goals", "saves", "unassigned",
    "scoring", "averages", "minutes", "view bio", "arizona st.", "arizona state",
    "sun devils", "minnesota", "gophers", "badgers", "buckeyes", "huskies", "beavers",
}

_POS_MAP = {
    "G": "G", "GK": "G", "GOALIE": "G", "GOALTENDER": "G", "GOALKEEPER": "G", "GOALTENDERS": "G",
    "D": "D", "DEF": "D", "DEFENSE": "D", "DEFENSEMAN": "D", "DEFENSEMEN": "D", "DEFENSEWOMAN": "D",
    "DEFENCE": "D", "DEFENCEMAN": "D", "DMAN": "D", "LD": "D", "RD": "D",
    "F": "F", "FWD": "F", "FORWARD": "F", "C": "F", "CENTER": "F", "CENTRE": "F",
    "LW": "F", "RW": "F", "W": "F", "WING": "F", "WINGER": "F", "LEFTWING": "F", "RIGHTWING": "F",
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
    text = raw_name.replace("View Bio", "").replace("Image", "").strip()
    text = re.sub(r"['\"]+", "", text).strip()
    text = re.sub(r"#\d{1,2}\b", " ", text)
    text = re.sub(r"#?tm\b", " ", text, flags=re.I)
    text = text.strip().rstrip(",").strip()
    if "," in text:
        parts = [p.strip() for p in text.split(",") if p.strip()]
        if len(parts) >= 2:
            last = parts[0]
            first = " ".join(parts[1:])
            text = f"{first} {last}"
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
    if val is None or val == "":
        return ".000"
    s = str(val).strip()
    try:
        f = float(s.rstrip("%"))
        if f > 1.0:
            f = f / 100.0
        return f"{f:.3f}".lstrip("0") if f < 1.0 else f"{f:.3f}"
    except Exception:
        return s

def clean_pn_pim(val: Any) -> str:
    if val is None:
        return "0-0"
    s = str(val).strip().replace("–", "-").replace("—", "-")
    m = re.match(r"^(\d+)\s*[-/]\s*(\d+)$", s)
    if m:
        return f"{int(m.group(1))}-{int(m.group(2))}"
    if re.fullmatch(r"^\d+$", s):
        return f"0-{int(s)}"
    return "0-0"

def clean_w_l_t(val: Any) -> str:
    if val is None:
        return "0-0-0"
    s = str(val).strip().replace("–", "-").replace("—", "-")
    m = re.match(r"^(\d+)\s*-\s*(\d+)(?:\s*-\s*(\d+))?$", s)
    if m:
        w = int(m.group(1))
        l = int(m.group(2))
        t = int(m.group(3)) if m.group(3) is not None else 0
        return f"{w}-{l}-{t}"
    return s if s and s != "-" else "0-0-0"

def _f(x: Any) -> Optional[float]:
    if x in (None, ""):
        return None
    s = str(x).strip().replace("−", "-").replace("–", "-").replace(",", "").rstrip("%")
    try:
        return float(s)
    except Exception:
        return None

def _compute_gaa(raw_gaa: Any, ga_val: Any, min_val: Any) -> str:
    """Computes or verifies GAA formatting. If raw_gaa is missing or 0.00 while GA/MIN exist, calculates it."""
    parsed = _f(raw_gaa)
    if parsed is not None and parsed > 0.0:
        return f"{parsed:.2f}"
    
    # Calculate fallback from GA and Minutes (GA * 60 / Minutes)
    try:
        ga = float(clean_stat_int(ga_val))
        min_str = str(min_val or "").strip()
        if ":" in min_str:
            parts = min_str.split(":")
            mins = float(parts[0]) + (float(parts[1]) / 60.0 if len(parts) > 1 and parts[1] else 0.0)
        else:
            mins = float(min_str) if min_str else 0.0

        if mins > 0:
            calc_gaa = (ga * 60.0) / mins
            return f"{calc_gaa:.2f}"
    except Exception:
        pass
    
    return f"{parsed:.2f}" if parsed is not None else "0.00"

def _pct_str(raw: Any) -> Optional[str]:
    """Returns a 3-decimal string like '.257' for team statistics."""
    v = _f(raw)
    if v is None:
        return None
    if v > 1.0:
        v /= 100.0
    s = f"{v:.3f}"
    return s[1:] if s.startswith("0") else s

def _pk_str(opp_raw: Any) -> Optional[str]:
    """Penalty kill = 1.000 - Opponent Power Play conversion, returned as decimal like '.765'."""
    v = _f(opp_raw)
    if v is None:
        return None
    if v > 1.0:
        v /= 100.0
    return _pct_str(1.0 - v)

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
        teams = []
        if isinstance(cfg, dict):
            gender_keys = [
                ("men", "mhockey", ["men", "mhockey"]),
                ("women", "whockey", ["women", "whockey"])
            ]
            for g_label, default_slug, keys in gender_keys:
                info = None
                for k in keys:
                    if k in cfg and isinstance(cfg[k], dict) and cfg[k].get("stats_url"):
                        info = cfg[k]
                        break

                if info:
                    name = info.get("name") or f"Non-Conf {g_label.title()} Opponent"
                    style = str(info.get("style") or "new").strip().lower()
                    if style not in ("new", "old", "asu"):
                        style = "new"
                    teams.append({
                        "name": name,
                        "slug": f"non_conf_{default_slug}",
                        "gender": g_label,
                        "conference": "Non-Conference",
                        "style": style,
                        "stats_url": info["stats_url"],
                        "roster_url": info.get("roster_url") or "",
                    })
                    logger.info(f"Loaded Non-Conf {g_label.title()} hockey opponent: {name}")

        return teams
    except Exception as e:
        logger.warning(f"Could not load {path}: {e}")
        return []

# ── Excel Export Helpers ──────────────────────────────────────────────────────
EXCEL_HOME_SLUGS = {"men": "st_thomas_mhockey", "women": "st_thomas_whockey"}

# Men's headers & column widths (8 columns total)
MENS_HEADERS = ["NUM", "NAME", "POS", "YEAR", "GOALS/GAA", "STAT 2/SV%", "STAT 3/REC", "STAT 4/SO"]
MENS_COL_WIDTHS = [8.0, 39.3, 8.0, 8.0, 12.0, 12.0, 12.0, 13.0]

# Women's headers & column widths (8 columns total)
WOMENS_HEADERS = ["NUM", "FIRST NAME", "LAST NAME", "POS", "YEAR", "GOALS (REC)", "GP (GAA)", "ASSISTS (SV%)"]
WOMENS_COL_WIDTHS = [8.0, 18.0, 22.0, 8.0, 8.0, 14.0, 14.0, 14.0]

SECTION_COL_WIDTH = 8
AWAY_GAP_COLS = 2

_NAME_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v"}
_NAME_PARTICLES = {"van", "von", "de", "del", "di", "da", "du", "la", "le", "der", "den", "ten", "st", "st."}

def _split_name(full: Any) -> Tuple[str, str]:
    """Splits 'Mary Van Der Berg' -> ('Mary', 'Van Der Berg') and 'John Smith Jr.' -> ('John', 'Smith Jr.')."""
    parts = str(full or "").split()
    if len(parts) <= 1:
        return (parts[0] if parts else ""), ""
    suffix = ""
    if len(parts) > 2 and parts[-1].lower().rstrip(".") in _NAME_SUFFIXES:
        suffix = parts.pop()
    i = len(parts) - 1
    while i > 1 and parts[i - 1].lower() in _NAME_PARTICLES:
        i -= 1
    return " ".join(parts[:i]), f"{' '.join(parts[i:])} {suffix}".strip()

def _mens_stat_values(p: Dict[str, Any]) -> List[Any]:
    """[stat1..stat4]. Skaters: goals only. Goalies: GAA, SV%, record, shutouts."""
    if _is_goalie_record(p):
        try:
            sho = int(p.get("sho") or 0)
        except (TypeError, ValueError):
            sho = 0
        return [
            str(p.get("gaa") or "0.00"),
            str(p.get("sv_pct") or ".000"),
            str(p.get("w_l_t") or "0-0-0"),
            sho,
        ]
    return [str(p.get("g") or "0"), None, None, None]

def _womens_stat_values(p: Dict[str, Any]) -> List[Any]:
    """[stat1..stat3]. Skater: Goals, GP, Assists. Goalie: Record (W-L-T), GAA, SV%."""
    if _is_goalie_record(p):
        return [
            str(p.get("w_l_t") or "0-0-0"),
            str(p.get("gaa") or "0.00"),
            str(p.get("sv_pct") or ".000"),
        ]
    return [
        str(p.get("g") or "0"),
        str(p.get("gp") or "0"),
        str(p.get("a") or "0"),
    ]

def _write_mens_team_section(
    ws: Any,
    c0: int,
    title: str,
    players: List[Dict[str, Any]],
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
    for i, h in enumerate(MENS_HEADERS):
        c = ws.cell(row=2, column=c0 + i, value=h)
        c.font = Font(name="Calibri", size=11, bold=True)
        c.alignment = Alignment(horizontal="left" if i == 1 else "center", vertical="center")
        ws.column_dimensions[get_column_letter(c0 + i)].width = MENS_COL_WIDTHS[i]

    # Pre-fill NUM column with jersey numbers 1-99 for Men's grid
    for n in range(1, 100):
        ws.cell(row=n + 2, column=c0, value=n)

    # Place players by jersey number
    extra_row = 103
    for p in players:
        num_str = str(p.get("number") or "").strip()
        if num_str.isdigit() and 1 <= int(num_str) <= 99 and not ws.cell(row=int(num_str) + 2, column=c0 + 1).value:
            r = int(num_str) + 2
        else:
            r = extra_row
            extra_row += 1
            ws.cell(row=r, column=c0, value=int(num_str) if num_str.isdigit() else num_str)

        name = str(p.get("name") or "")
        pos = str(p.get("position") or "")
        year = str(p.get("year") or "")

        ws.cell(row=r, column=c0 + 1, value=name if away else name.upper())
        ws.cell(row=r, column=c0 + 2, value=pos.upper())
        ws.cell(row=r, column=c0 + 3, value=year.upper())

        for idx, val in enumerate(_mens_stat_values(p)):
            if val is None:
                continue
            stat_cell = ws.cell(row=r, column=c0 + 4 + idx, value=val)
            if isinstance(val, str):
                stat_cell.number_format = "@"

def _write_womens_team_section(
    ws: Any,
    c0: int,
    title: str,
    players: List[Dict[str, Any]],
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
    for i, h in enumerate(WOMENS_HEADERS):
        c = ws.cell(row=2, column=c0 + i, value=h)
        c.font = Font(name="Calibri", size=11, bold=True)
        c.alignment = Alignment(horizontal="left" if i in (1, 2) else "center", vertical="center")
        ws.column_dimensions[get_column_letter(c0 + i)].width = WOMENS_COL_WIDTHS[i]

    # Sequential compact roster grouping starting at Row 3
    for idx_p, p in enumerate(players):
        r = idx_p + 3
        num_str = str(p.get("number") or "").strip()
        ws.cell(row=r, column=c0, value=int(num_str) if num_str.isdigit() else num_str)

        first_name, last_name = _split_name(p.get("name"))
        pos = str(p.get("position") or "")
        year = str(p.get("year") or "")

        ws.cell(row=r, column=c0 + 1, value=first_name if away else first_name.upper())
        ws.cell(row=r, column=c0 + 2, value=last_name if away else last_name.upper())
        ws.cell(row=r, column=c0 + 3, value=pos.upper())
        ws.cell(row=r, column=c0 + 4, value=year.upper())

        for idx_s, val in enumerate(_womens_stat_values(p)):
            if val is None:
                continue
            stat_cell = ws.cell(row=r, column=c0 + 5 + idx_s, value=val)
            if isinstance(val, str):
                stat_cell.number_format = "@"

def export_st_thomas_workbooks(all_teams: List[Dict[str, Any]], gender_filter: str = "all") -> None:
    """
    Builds docs/hockey/<st_thomas_slug>_roster.xlsx (TEAM ROSTERS sheet) for Men and Women.
    """
    try:
        import openpyxl
    except ImportError:
        logger.warning("openpyxl is not installed - skipping Excel export (pip install openpyxl)")
        return

    for gender, home_slug in EXCEL_HOME_SLUGS.items():
        if gender_filter not in ("all", gender):
            continue

        home = read_existing_json(home_slug)
        home_players = home.get("players") or []
        if not home_players:
            logger.warning(f"[{home_slug}] no players in JSON - skipping Excel export")
            continue

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "TEAM ROSTERS"

        home_bg, home_text = TEAM_COLORS.get(home_slug, ("510C76", "FFFFFF"))

        if gender == "men":
            # 1. Men's HOME TEAM ROSTER (Cols A:H -> c0=1)
            _write_mens_team_section(
                ws,
                c0=1,
                title="HOME TEAM ROSTER",
                players=home_players,
                bg_color=home_bg,
                text_color=home_text,
                away=False
            )

            # 2. Men's AWAY TEAM ROSTERS (Cols K:R -> c0=11, U:AB -> c0=21, etc.)
            away_cfgs = [t for t in all_teams if t.get("gender") == gender and t["slug"] != home_slug]
            away_cfgs.sort(key=lambda t: (t.get("conference") == "Non-Conference", t["name"].lower()))

            for k, cfg in enumerate(away_cfgs):
                away_data = read_existing_json(cfg["slug"])
                away_players = [p for p in (away_data.get("players") or []) if str(p.get("name") or "").strip()]
                c0 = (SECTION_COL_WIDTH + AWAY_GAP_COLS) + 1 + k * (SECTION_COL_WIDTH + AWAY_GAP_COLS)

                if cfg.get("conference") == "Non-Conference" or cfg["slug"] not in TEAM_COLORS:
                    bg_color, text_color = DEFAULT_NON_CONF_COLORS
                else:
                    bg_color, text_color = TEAM_COLORS[cfg["slug"]]

                _write_mens_team_section(
                    ws,
                    c0=c0,
                    title=f"AWAY TEAM ROSTER - {cfg['name'].upper()}",
                    players=away_players,
                    bg_color=bg_color,
                    text_color=text_color,
                    away=True
                )
        else:
            # 1. Women's HOME TEAM ROSTER (Cols A:H -> c0=1)
            _write_womens_team_section(
                ws,
                c0=1,
                title="HOME TEAM ROSTER",
                players=home_players,
                bg_color=home_bg,
                text_color=home_text,
                away=False
            )

            # 2. Women's AWAY TEAM ROSTERS (Cols K:R -> c0=11, U:AB -> c0=21, etc.)
            away_cfgs = [t for t in all_teams if t.get("gender") == gender and t["slug"] != home_slug]
            away_cfgs.sort(key=lambda t: (t.get("conference") == "Non-Conference", t["name"].lower()))

            for k, cfg in enumerate(away_cfgs):
                away_data = read_existing_json(cfg["slug"])
                away_players = [p for p in (away_data.get("players") or []) if str(p.get("name") or "").strip()]
                c0 = (SECTION_COL_WIDTH + AWAY_GAP_COLS) + 1 + k * (SECTION_COL_WIDTH + AWAY_GAP_COLS)

                if cfg.get("conference") == "Non-Conference" or cfg["slug"] not in TEAM_COLORS:
                    bg_color, text_color = DEFAULT_NON_CONF_COLORS
                else:
                    bg_color, text_color = TEAM_COLORS[cfg["slug"]]

                _write_womens_team_section(
                    ws,
                    c0=c0,
                    title=f"AWAY TEAM ROSTER - {cfg['name'].upper()}",
                    players=away_players,
                    bg_color=bg_color,
                    text_color=text_color,
                    away=True
                )

        ws.freeze_panes = "A3"

        out_path = OUT_DIR / f"{home_slug}_roster.xlsx"
        try:
            OUT_DIR.mkdir(parents=True, exist_ok=True)
            wb.save(out_path)
            layout_desc = "1-99 grid" if gender == "men" else "split name + row-by-row"
            logger.info(f"✓ Exported {out_path.name}: Home (A:H) + {len(away_cfgs)} Away teams side-by-side ({layout_desc})")
        except Exception as e:
            logger.error(f"[{home_slug}] could not save {out_path}: {e}")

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
    """Exclude volatile timestamps when comparing data for changes."""
    return {k: v for k, v in d.items() if k not in ("generated_at", "updated_at", "last_scan", "last_updated")}

def _parse_ts(s: str) -> Optional[datetime]:
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None

def snapshot_updated_times() -> Dict[str, str]:
    """Map of team slug -> last_updated for every team JSON in OUT_DIR."""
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
    """Writes last_scan.json with sport-wide last_scan and last_updated."""
    after = snapshot_updated_times()
    teams_updated = sorted(slug for slug, ts in after.items() if before.get(slug) != ts)
    stamps = [d for d in (_parse_ts(ts) for ts in after.values()) if d]
    payload = {
        "sport": sport,
        "last_scan": now_iso(),
        "last_updated": max(stamps).isoformat() if stamps else None,
        "teams_updated": teams_updated,
        "game_log_targets": GAME_LOG_TARGETS,  # EDIT 6
    }
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / RUN_STATUS_FILE).write_text(json.dumps(payload, indent=2), encoding="utf-8")
    logger.info(f"Run status written to {RUN_STATUS_FILE}: {len(teams_updated)} team(s) updated this run")

def _is_goalie_record(p: Dict[str, Any]) -> bool:
    return str(p.get("is_goalie")).lower() == "true" or p.get("position") == "G"

def write_team_json(slug: str, team_data: Dict[str, Any]) -> Dict[str, Any]:
    """Writes docs/hockey/<slug>.json with empty scrape safeguards and dual timestamps."""
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    existing = read_existing_json(slug)
    same_source = existing.get("source_stats_url") == team_data.get("source_stats_url")
    is_non_conf = slug.startswith("non_conf_")
    same_team = (existing.get("slug") == team_data.get("slug")) and (not is_non_conf or same_source)

    # 1. Safeguard against empty player scrape
    if not team_data.get("players") and existing.get("players") and same_team:
        logger.warning(f"[{team_data.get('team', slug)}] No players scraped - keeping existing {slug}.json")
        return existing

    # 2. Safeguard against missing goalies (a failed Skaters->Goaltenders switch must not wipe good goalie data)
    new_players = team_data.get("players") or []
    old_goalies = [p for p in (existing.get("players") or []) if _is_goalie_record(p)]
    if new_players and not any(_is_goalie_record(p) for p in new_players) and old_goalies and same_team:
        team_data["players"] = new_players + old_goalies
        logger.warning(f"[{team_data.get('team', slug)}] No goalies scraped - carrying forward "
                       f"{len(old_goalies)} goalie(s) from previous {slug}.json")

    # 3. Safeguard against missing team stats
    if (not _has_team_stats(team_data.get("team_stats"))
            and _has_team_stats(existing.get("team_stats")) and same_team):
        team_data["team_stats"] = existing["team_stats"]
        logger.warning(f"[{team_data.get('team', slug)}] Team stats not found - keeping previous team_stats")

    now = now_iso()
    team_data["last_scan"] = now

    # 4. Compare stripped content
    if existing and same_team:
        old_clean = _strip_volatile(existing)
        new_clean = _strip_volatile(team_data)

        if old_clean == new_clean:
            # Stats did NOT change: Keep previous last_updated, update last_scan only
            team_data["last_updated"] = existing.get("last_updated") or existing.get("generated_at") or now
            team_data["generated_at"] = team_data["last_updated"]  # backwards compatibility

            with open(OUT_DIR / f"{slug}.json", "w", encoding="utf-8") as f:
                json.dump(team_data, f, indent=2)
            logger.info(f"[{team_data.get('team', slug)}] Stats unchanged — updated last_scan ({now[:16]})")
            return team_data

    # Stats CHANGED: Update both timestamps
    team_data["last_updated"] = now
    team_data["generated_at"] = now

    with open(OUT_DIR / f"{slug}.json", "w", encoding="utf-8") as f:
        json.dump(team_data, f, indent=2)
    logger.info(f"[{team_data.get('team', slug)}] Fresh stats found! Updated last_updated ({now[:16]})")
    return team_data

# ── Debug Snapshots (only with --debug) ───────────────────────────────────────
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

# ── Roster Resolution Helpers ────────────────────────────────────────────────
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

        html = await page.content()
        soup = BeautifulSoup(html, "html.parser")

        # 1. Standard table rows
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
SKATER_HEADER_DICT = {
    "#": "number", "NO": "number", "NO.": "number", "JERSEY": "number", "NUM": "number", "NUMBER": "number", "UNIFORM": "number",
    "PLAYER": "name", "NAME": "name", "PLAYERNAME": "name", "FULLNAME": "name", "ATHLETE": "name", "SKATER": "name",
    "GP": "gp", "GAMES": "gp", "GAMESPLAYED": "gp",
    "G": "g", "GOALS": "g",
    "A": "a", "AST": "a", "ASSISTS": "a",
    "PTS": "pts", "POINTS": "pts", "TP": "pts", "PT": "pts",
    "SH": "sh", "SOG": "sh", "SHOTS": "sh", "SHOTSONGOAL": "sh",
    "PPG": "ppg", "PP": "ppg", "PPGOALS": "ppg", "POWERPLAYGOALS": "ppg", "POWERPLAYG": "ppg", "POWERPLAYGOAL": "ppg",
    "SHG": "shg", "SHGOALS": "shg", "SHORTHANDEDGOALS": "shg", "SHORTHANDGOALS": "shg", "SHORTHANDEDG": "shg", "SHORTHANDG": "shg",
    "GWG": "gwg", "GW": "gwg", "GAMEWINNINGGOALS": "gwg", "GWGOALS": "gwg", "GAMEWINNINGG": "gwg",
    "BLK": "blk", "BLKS": "blk", "BS": "blk", "BLOCKS": "blk", "BLOCKEDSHOTS": "blk", "BLKD": "blk", "SHOTSBLOCKED": "blk",
    "PN-PIM": "pn_pim", "PEN-PIM": "pn_pim", "PEN-MIN": "pn_pim", "PN-MIN": "pn_pim", "PEN/PIM": "pn_pim", "PN/PIM": "pn_pim",
    "PENALTIES-PIM": "pn_pim", "PENALTIES-MINUTES": "pn_pim", "PENALTIES/PIM": "pn_pim", "PN/MIN": "pn_pim",
    "PEN": "pen", "PN": "pen", "PENALTIES": "pen",
    "PIM": "pim", "PENALTYMINUTES": "pim", "PENMIN": "pim"
}

GOALIE_HEADER_DICT = {
    "#": "number", "NO": "number", "NO.": "number", "JERSEY": "number", "NUM": "number", "NUMBER": "number", "UNIFORM": "number",
    "PLAYER": "name", "NAME": "name", "PLAYERNAME": "name", "FULLNAME": "name", "ATHLETE": "name",
    "GOALIE": "name", "GOALTENDER": "name",
    "GP": "gp", "GP-GS": "gp_gs", "GP/GS": "gp_gs", "GAMES": "gp", "GS": "gs",
    "GA": "ga", "GOALSAGAINST": "ga", "GOALSALLOW": "ga", "GOALSALLOWED": "ga",
    # Comprehensive GAA Header Spellings
    "GAA": "gaa", "GAAVG": "gaa", "GA/AVG": "gaa", "GA-AVG": "gaa", "GA/G": "gaa", "GA/GM": "gaa",
    "AVG": "gaa", "AVERAGE": "gaa", "GOALSAGAINSTAVG": "gaa", "GOALSAGAINSTAVERAGE": "gaa", "GOALSAVG": "gaa",
    "SV": "sv", "SAVES": "sv", "SVS": "sv",
    "SV%": "sv_pct", "SV_PCT": "sv_pct", "SAVEPCT": "sv_pct", "SAVEPCT%": "sv_pct", "PCT": "sv_pct",
    "SAVE%": "sv_pct", "SAVINGPCT": "sv_pct", "SAVES%": "sv_pct",
    "SO": "sho", "SHO": "sho", "SHUTOUTS": "sho", "SHUTOUT": "sho",
    "W": "w", "WIN": "w", "WINS": "w",
    "L": "l", "LOSS": "l", "LOSSES": "l",
    "T": "t", "TIE": "t", "TIES": "t",
    "W-L-T": "w_l_t", "W-L-T-SHO": "w_l_t", "RECORD": "w_l_t", "WL": "w_l_t", "W-L": "w_l_t", "WLT": "w_l_t",
    "MIN": "min", "MINUTES": "min", "TOI": "min", "TIME": "min"
}

def map_skater_header(header_text: str) -> Optional[str]:
    hk = re.sub(r"[^A-Z0-9%/+\-]", "", header_text.strip().upper())
    return SKATER_HEADER_DICT.get(hk)

def map_goalie_header(header_text: str) -> Optional[str]:
    hk = re.sub(r"[^A-Z0-9%/+\-]", "", header_text.strip().upper())
    return GOALIE_HEADER_DICT.get(hk)

# ── New-Style Table Parsers ──────────────────────────────────────────────────
def parse_skaters_table(soup: BeautifulSoup) -> List[Dict[str, Any]]:
    skaters: List[Dict[str, Any]] = []

    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if len(rows) < 2:
            continue

        header_row = rows[0]
        cols = [c.get_text(" ", strip=True) for c in header_row.find_all(["th", "td"])]

        mapping: Dict[str, int] = {}
        for idx, col in enumerate(cols):
            f = map_skater_header(col)
            if f and f not in mapping:
                mapping[f] = idx

        if not ("g" in mapping and "pts" in mapping):
            continue

        name_idx = mapping.get("name")
        num_idx = mapping.get("number")

        for r in rows[1:]:
            cells = [c.get_text(" ", strip=True) for c in r.find_all(["td", "th"])]
            if len(cells) < 4:
                continue

            def g(key: str, default: str = "0") -> str:
                return cells[mapping[key]] if key in mapping and mapping[key] < len(cells) else default

            raw_name = cells[name_idx] if name_idx is not None and name_idx < len(cells) else cells[1]
            c_name = clean_name(raw_name)
            if not is_valid_player_candidate(c_name):
                continue

            raw_num = cells[num_idx] if num_idx is not None and num_idx < len(cells) else (cells[0] if cells[0].isdigit() else "")

            p = {
                "number": clean_number(raw_num),
                "name": c_name,
                "position": "F",
                "year": "",
                "is_goalie": False,
                "gp": g("gp"),
                "g": g("g"),
                "a": g("a"),
                "pts": g("pts"),
                "sh": g("sh"),
                "blk": g("blk"),
                "ppg": g("ppg"),
                "shg": g("shg"),
                "gwg": g("gwg"),
            }

            if "pn_pim" in mapping and mapping["pn_pim"] < len(cells):
                p["pn_pim"] = cells[mapping["pn_pim"]]
            elif "pen" in mapping and "pim" in mapping and mapping["pen"] < len(cells) and mapping["pim"] < len(cells):
                p["pn_pim"] = f"{cells[mapping['pen']]}-{cells[mapping['pim']]}"
            else:
                p["pn_pim"] = "0-0"

            skaters.append(p)

    return skaters

def parse_goalies_table(soup: BeautifulSoup) -> List[Dict[str, Any]]:
    goalies: List[Dict[str, Any]] = []

    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if len(rows) < 2:
            continue

        header_row = rows[0]
        cols = [c.get_text(" ", strip=True) for c in header_row.find_all(["th", "td"])]

        mapping: Dict[str, int] = {}
        for idx, col in enumerate(cols):
            f = map_goalie_header(col)
            if f and f not in mapping:
                mapping[f] = idx

        if not ("gaa" in mapping or "sv_pct" in mapping or "sv" in mapping or "ga" in mapping):
            continue

        name_idx = mapping.get("name")
        num_idx = mapping.get("number")

        for r in rows[1:]:
            cells = [c.get_text(" ", strip=True) for c in r.find_all(["td", "th"])]
            if len(cells) < 4:
                continue

            def g(key: str, default: str = "0") -> str:
                return cells[mapping[key]] if key in mapping and mapping[key] < len(cells) else default

            raw_name = cells[name_idx] if name_idx is not None and name_idx < len(cells) else cells[1]
            c_name = clean_name(raw_name)
            if not is_valid_player_candidate(c_name):
                continue

            raw_num = cells[num_idx] if num_idx is not None and num_idx < len(cells) else (cells[0] if cells[0].isdigit() else "")

            gp_val = g("gp")
            gs_val = g("gs")
            gp_gs_str = g("gp_gs", f"{gp_val}-{gs_val}")

            if "w" in mapping and "l" in mapping:
                w_val = clean_stat_int(g("w"))
                l_val = clean_stat_int(g("l"))
                t_val = clean_stat_int(g("t"))
                wlt_str = f"{w_val}-{l_val}-{t_val}"
            elif "w_l_t" in mapping and mapping["w_l_t"] < len(cells):
                wlt_str = clean_w_l_t(cells[mapping["w_l_t"]])
            else:
                wlt_str = "0-0-0"

            ga_str = g("ga")
            min_str = g("min", "0:00")
            final_gaa = _compute_gaa(g("gaa", "0.00"), ga_str, min_str)

            goalies.append({
                "number": clean_number(raw_num),
                "name": c_name,
                "position": "G",
                "year": "",
                "is_goalie": True,
                "gp_gs": gp_gs_str,
                "ga": ga_str,
                "gaa": final_gaa,
                "sv": g("sv"),
                "sv_pct": g("sv_pct", ".000"),
                "sho": g("sho"),
                "w_l_t": wlt_str,
                "min": min_str,
            })

    return goalies

# ── Section-Scoped Team Stats Parser (Sidearm New Style) ─────────────────────
def parse_team_stats(soup: BeautifulSoup) -> Dict[str, str]:
    found: Dict[str, str] = {}
    current_section = ""

    for table in soup.find_all("table"):
        for row in table.find_all("tr"):
            th_cells = row.find_all("th")
            if th_cells:
                th_text = " ".join(c.get_text(" ", strip=True) for c in th_cells).upper()
                if "SHOT" in th_text:
                    current_section = "SHOTS"
                    continue
                elif "POWER PLAY" in th_text:
                    current_section = "POWER_PLAYS"
                    continue
                elif "PENALT" in th_text:
                    current_section = "PENALTIES"
                    continue
                elif "FACEOFF" in th_text:
                    current_section = "FACEOFFS"
                    continue
                elif "GOAL BREAKDOWN" in th_text or "GOAL" in th_text:
                    current_section = "GOALS"
                    continue

            cells = [c.get_text(" ", strip=True) for c in row.find_all(["td", "th"])]
            if len(cells) < 2:
                continue

            label = cells[0].strip().lower()
            val_home = cells[1].strip() if len(cells) > 1 else ""
            val_opp = cells[2].strip() if len(cells) > 2 else ""

            if "power play" in label:
                current_section = "POWER_PLAYS"
            elif "penalt" in label:
                current_section = "PENALTIES"
            elif "faceoff" in label:
                current_section = "FACEOFFS"
            elif "shot" in label and len(cells) == 1:
                current_section = "SHOTS"

            if current_section == "SHOTS":
                if ("goals per game" in label or "goals/game" in label) and "goals_per_game" not in found:
                    found["goals_per_game"] = val_home
                    if val_opp:
                        found["goals_against_per_game"] = val_opp
                elif ("shot percentage" in label or "shot pct" in label or "shot %" in label) and "shot_pct" not in found:
                    v = _pct_str(val_home)
                    if v:
                        found["shot_pct"] = v
                elif ("shots per game" in label or "shots/game" in label) and "shots_per_game" not in found:
                    found["shots_per_game"] = val_home

            elif current_section == "POWER_PLAYS":
                if "conversion percentage" in label or "percentage" in label or "pp pct" in label or "power play %" in label:
                    if val_home and "pp_pct" not in found:
                        v = _pct_str(val_home)
                        if v:
                            found["pp_pct"] = v
                    if val_opp and "pk_pct" not in found:
                        pk = _pk_str(val_opp)
                        if pk:
                            found["pk_pct"] = pk

            elif current_section == "PENALTIES":
                if (label == "per game" or "pen/g" in label or "penalties per game" in label) and "pen_per_game" not in found:
                    found["pen_per_game"] = val_home
                elif ("minutes per game" in label or "pim/g" in label or "minutes/game" in label) and "pim_per_game" not in found:
                    found["pim_per_game"] = val_home

            elif current_section == "FACEOFFS":
                if ("percentage" in label or "faceoff %" in label or "pct" in label or "faceoff" in label) and "faceoff_pct" not in found:
                    v = _pct_str(val_home)
                    if v:
                        found["faceoff_pct"] = v

    return {k: found.get(k, "-") for k in TEAM_STAT_KEYS}

# ══ OLD-STYLE (jQuery UI tabs) SIDEARM SUPPORT ═══════════════════════════════
def _table_caption(table) -> str:
    cap = table.find("caption")
    return cap.get_text(" ", strip=True).lower() if cap else ""

def _candidate_tables(soup: BeautifulSoup) -> List[Any]:
    tables = soup.find_all("table")
    # Exclude conference-only tables so overall season stats are prioritized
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

    # Exclude thead and footer rows from body_rows
    all_rows = table.find_all("tr")
    body_rows = [r for r in all_rows if r not in header_rows and "footer_row" not in (r.get("class") or [])]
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

def parse_skaters_table_grouped(soup: BeautifulSoup) -> List[Dict[str, Any]]:
    skaters: List[Dict[str, Any]] = []
    for table in _candidate_tables(soup):
        # 1. Try data-label extraction on rows (Sidearm responsive standard)
        data_label_rows = []
        for r in table.find_all("tr"):
            if "footer_row" in (r.get("class") or []):
                continue
            cells = r.find_all(["td", "th"])
            row_map = {}
            for c in cells:
                dl = c.get("data-label")
                if dl:
                    row_map[dl.strip().upper()] = c.get_text(" ", strip=True)
            if "G" in row_map and ("PTS" in row_map or "TP" in row_map or "A" in row_map):
                data_label_rows.append((r, row_map, cells))

        if data_label_rows:
            for r, rmap, cells in data_label_rows:
                raw_name = rmap.get("PLAYER") or rmap.get("NAME") or ""
                if not raw_name and len(cells) > 1:
                    raw_name = cells[1].get_text(" ", strip=True)
                c_name = clean_name(raw_name)
                if not is_valid_player_candidate(c_name):
                    continue

                raw_num = rmap.get("#") or rmap.get("NO") or (cells[0].get_text(strip=True) if cells else "")
                p: Dict[str, Any] = {
                    "number": clean_number(raw_num),
                    "name": c_name,
                    "position": "F",
                    "year": "",
                    "is_goalie": False,
                    "gp": rmap.get("GP", "0"),
                    "g": rmap.get("G", "0"),
                    "a": rmap.get("A", "0"),
                    "pts": rmap.get("PTS") or rmap.get("TP", "0"),
                    "sh": rmap.get("SH") or rmap.get("SOG") or rmap.get("SHOTS", "0"),
                    "blk": rmap.get("BLK") or rmap.get("BS") or rmap.get("BLKS", "0"),
                    "ppg": rmap.get("PPG") or rmap.get("PP", "0"),
                    "shg": rmap.get("SHG") or rmap.get("SH", "0"),
                    "gwg": rmap.get("GWG") or rmap.get("GW", "0"),
                    "pn_pim": rmap.get("PEN/PIM") or rmap.get("PEN-PIM") or rmap.get("PN-PIM", "0-0")
                }
                skaters.append(p)
            if skaters:
                return skaters

        # 2. Fallback to coordinate-grid grouped mapping
        mapping, body_rows, _ = _grouped_mapping(table, map_skater_header)
        if not ("g" in mapping and "pts" in mapping and "gp" in mapping):
            continue

        name_idx = mapping.get("name", 1)
        num_idx = mapping.get("number", 0)

        for r in body_rows:
            cells = [c.get_text(" ", strip=True) for c in r.find_all(["td", "th"])]
            if len(cells) < 6:
                continue

            c_name = clean_name(cells[name_idx] if name_idx < len(cells) else "")
            if not is_valid_player_candidate(c_name):
                continue

            raw_num = cells[num_idx] if num_idx < len(cells) else ""
            p = {
                "number": clean_number(raw_num),
                "name": c_name,
                "position": "F",
                "year": "",
                "is_goalie": False,
            }
            for key in ("gp", "g", "a", "pts", "sh", "blk", "ppg", "shg", "gwg"):
                p[key] = _cell(cells, mapping, key, "0")

            if "pn_pim" in mapping:
                p["pn_pim"] = _cell(cells, mapping, "pn_pim", "0-0")
            elif "pen" in mapping and "pim" in mapping:
                p["pn_pim"] = f"{_cell(cells, mapping, 'pen', '0')}-{_cell(cells, mapping, 'pim', '0')}"
            else:
                p["pn_pim"] = "0-0"

            skaters.append(p)
    return skaters

def parse_goalies_table_grouped(soup: BeautifulSoup) -> List[Dict[str, Any]]:
    goalies: List[Dict[str, Any]] = []
    for table in _candidate_tables(soup):
        # 1. Primary: Parse directly by data-label attributes (Sidearm 2-row table rows)
        data_label_rows = []
        for r in table.find_all("tr"):
            if "footer_row" in (r.get("class") or []):
                continue
            cells = r.find_all(["td", "th"])
            row_map = {}
            for c in cells:
                dl = c.get("data-label")
                if dl:
                    row_map[dl.strip().upper()] = c.get_text(" ", strip=True)
            if ("GA" in row_map or "AVG" in row_map or "GAA" in row_map or "SV" in row_map) and len(row_map) >= 3:
                data_label_rows.append((r, row_map, cells))

        if data_label_rows:
            for r, rmap, cells in data_label_rows:
                raw_name = rmap.get("PLAYER") or rmap.get("NAME") or ""
                if not raw_name and len(cells) > 1:
                    raw_name = cells[1].get_text(" ", strip=True)
                c_name = clean_name(raw_name)
                if not is_valid_player_candidate(c_name):
                    continue

                raw_num = rmap.get("#") or rmap.get("NO") or (cells[0].get_text(strip=True) if cells else "")
                
                # Record (W-L-T)
                if "W" in rmap and "L" in rmap:
                    w_val = clean_stat_int(rmap.get("W"))
                    l_val = clean_stat_int(rmap.get("L"))
                    t_val = clean_stat_int(rmap.get("T", "0"))
                    wlt_str = f"{w_val}-{l_val}-{t_val}"
                elif "W-L-T" in rmap or "RECORD" in rmap:
                    wlt_str = clean_w_l_t(rmap.get("W-L-T") or rmap.get("RECORD"))
                else:
                    wlt_str = "0-0-0"

                ga_str = rmap.get("GA", "0")
                min_str = rmap.get("MIN") or rmap.get("MINUTES", "0:00")
                raw_gaa = rmap.get("AVG") or rmap.get("GAA") or rmap.get("GAAVG") or "0.00"
                final_gaa = _compute_gaa(raw_gaa, ga_str, min_str)

                goalies.append({
                    "number": clean_number(raw_num),
                    "name": c_name,
                    "position": "G",
                    "year": "",
                    "is_goalie": True,
                    "gp_gs": rmap.get("GP-GS") or rmap.get("GP/GS") or rmap.get("GP", "0-0"),
                    "ga": ga_str,
                    "gaa": final_gaa,
                    "sv": rmap.get("SV") or rmap.get("SAVES", "0"),
                    "sv_pct": rmap.get("SV%") or rmap.get("PCT") or ".000",
                    "sho": rmap.get("SHO") or rmap.get("SO", "0"),
                    "w_l_t": wlt_str,
                    "min": min_str,
                })
            if goalies:
                return goalies

        # 2. Secondary: Coordinate-grid grouped mapping
        mapping, body_rows, _ = _grouped_mapping(table, map_goalie_header)
        if not ("gp" in mapping and ("gaa" in mapping or "sv_pct" in mapping or "ga" in mapping)):
            continue

        name_idx = mapping.get("name", 1)
        num_idx = mapping.get("number", 0)

        for r in body_rows:
            cells = [c.get_text(" ", strip=True) for c in r.find_all(["td", "th"])]
            if len(cells) < 5:
                continue

            c_name = clean_name(cells[name_idx] if name_idx < len(cells) else "")
            if not is_valid_player_candidate(c_name):
                continue

            raw_num = cells[num_idx] if num_idx < len(cells) else ""

            gp = _cell(cells, mapping, "gp", "0")
            gp_gs = _cell(cells, mapping, "gp_gs", "") or f"{gp}-{_cell(cells, mapping, 'gs', '0')}"

            if "w" in mapping and "l" in mapping:
                wlt = (f"{clean_stat_int(_cell(cells, mapping, 'w', '0'))}-"
                       f"{clean_stat_int(_cell(cells, mapping, 'l', '0'))}-"
                       f"{clean_stat_int(_cell(cells, mapping, 't', '0'))}")
            else:
                wlt = clean_w_l_t(_cell(cells, mapping, "w_l_t", "0-0-0"))

            ga_str = _cell(cells, mapping, "ga", "0")
            min_str = _cell(cells, mapping, "min", "0:00")
            raw_gaa = _cell(cells, mapping, "gaa", "0.00")
            final_gaa = _compute_gaa(raw_gaa, ga_str, min_str)

            goalies.append({
                "number": clean_number(raw_num),
                "name": c_name,
                "position": "G",
                "year": "",
                "is_goalie": True,
                "gp_gs": gp_gs,
                "ga": ga_str,
                "gaa": final_gaa,
                "sv": _cell(cells, mapping, "sv", "0"),
                "sv_pct": _cell(cells, mapping, "sv_pct", ".000"),
                "sho": _cell(cells, mapping, "sho", "0"),
                "w_l_t": wlt,
                "min": min_str,
            })
    return goalies

_OLD_SECTIONS = {
    "shots": "SHOTS",
    "power plays": "POWER_PLAYS",
    "power play": "POWER_PLAYS",
    "penalties": "PENALTIES",
    "faceoffs": "FACEOFFS",
    "faceoff": "FACEOFFS",
    "goal breakdown": "GOALS",
}

def _norm(text: Any) -> str:
    return " ".join(str(text).split()).lower()

def _team_table_rows(soup: BeautifulSoup) -> List[List[str]]:
    tables = soup.find_all("table")
    ordered = [t for t in tables if "team" in _table_caption(t) and "conference" not in _table_caption(t)]
    ordered += [t for t in tables if not any(t is o for o in ordered)]
    for table in ordered:
        rows = [[" ".join(c.get_text(" ", strip=True).split()) for c in r.find_all(["td", "th"])]
                for r in table.find_all("tr")]
        flat = " | ".join(r[0].lower() for r in rows if r)
        if "goals per game" in flat or "shots per game" in flat or "conversion percentage" in flat:
            return rows
    return []

def parse_team_stats_old(soup: BeautifulSoup) -> Dict[str, str]:
    found: Dict[str, str] = {}
    section = ""
    pending_pen = False

    for cells in _team_table_rows(soup):
        if not cells:
            continue
        n0 = _norm(cells[0])
        rest_empty = not any(c.strip() for c in cells[1:])

        if n0 in _OLD_SECTIONS and rest_empty:
            section = _OLD_SECTIONS[n0]
            pending_pen = False
            continue
        if len(cells) < 2:
            continue

        if n0 == "goals-shots":
            section = "SHOTS"
        elif n0 == "goals-opportunities":
            section = "POWER_PLAYS"
        elif n0 == "won-lost":
            section = "FACEOFFS"
        elif n0 in ("hat tricks", "empty net", "short handed", "unassisted"):
            section = "GOALS"
            pending_pen = (n0 == "hat tricks")
        elif pending_pen:
            section = "PENALTIES"
            pending_pen = False

        team_val = cells[1].strip()
        opp_val = cells[2].strip() if len(cells) > 2 else ""

        if section == "SHOTS":
            if "goals per game" in n0 and "goals_per_game" not in found and team_val:
                found["goals_per_game"] = team_val
                if opp_val:
                    found["goals_against_per_game"] = opp_val
            elif ("shot percentage" in n0 or "shot pct" in n0) and "shot_pct" not in found:
                v = _pct_str(team_val)
                if v:
                    found["shot_pct"] = v
            elif "shots per game" in n0 and "shots_per_game" not in found and team_val:
                found["shots_per_game"] = team_val

        elif section == "POWER_PLAYS":
            if ("power play percentage" in n0 or "conversion percentage" in n0) and "shooting" not in n0:
                if "pp_pct" not in found:
                    v = _pct_str(team_val)
                    if v:
                        found["pp_pct"] = v
                if "pk_pct" not in found:
                    pk = _pk_str(opp_val)
                    if pk:
                        found["pk_pct"] = pk

        elif section == "PENALTIES":
            if "per game" in n0 and "minute" not in n0 and "pen_per_game" not in found and team_val:
                found["pen_per_game"] = team_val
            elif "minutes per game" in n0 and "pim_per_game" not in found and team_val:
                found["pim_per_game"] = team_val

        elif section == "FACEOFFS":
            if "percentage" in n0 and "faceoff_pct" not in found:
                v = _pct_str(team_val)
                if v:
                    found["faceoff_pct"] = v

    return {k: found.get(k, "-") for k in TEAM_STAT_KEYS}

async def _ensure_ui_tab(page: Page, panel_id: str) -> bool:
    tab = page.locator(f'li[role="tab"][aria-controls="{panel_id}"]').first
    try:
        if await tab.count() == 0:
            return False
        if (await tab.get_attribute("aria-selected")) != "true":
            link = tab.locator("a").first
            try:
                await link.click(timeout=3000)
            except Exception:
                await link.evaluate("el => el.click()")
            try:
                await page.wait_for_selector(f"#{panel_id}", state="attached", timeout=2000)
            except Exception:
                await page.wait_for_timeout(300)
        return (await tab.get_attribute("aria-selected")) == "true"
    except Exception as e:
        logger.debug(f"UI tab '{panel_id}' error: {e}")
        return False

# ── Finalize Player Dict ─────────────────────────────────────────────────────
def finalize_player(p: Dict[str, Any]) -> Dict[str, str]:
    pos = (p.get("position") or "").upper()
    is_goalie = pos == "G" or p.get("is_goalie") is True or p.get("is_goalie") == "true"

    record: Dict[str, str] = {
        "number": p.get("number", ""),
        "name": p.get("name", ""),
        "position": "G" if is_goalie else (pos or "F"),
        "year": p.get("year", ""),
        "is_goalie": "true" if is_goalie else "false",
    }

    if is_goalie:
        record["gp_gs"] = str(p.get("gp_gs") or "0-0")
        record["ga"] = clean_stat_int(p.get("ga"))
        record["gaa"] = _compute_gaa(p.get("gaa"), p.get("ga"), p.get("min"))
        record["sv"] = clean_stat_int(p.get("sv"))
        record["sv_pct"] = clean_stat_pct(p.get("sv_pct"))
        record["sho"] = clean_stat_int(p.get("sho"))
        record["w_l_t"] = clean_w_l_t(p.get("w_l_t") or "0-0-0")
        record["min"] = str(p.get("min") or "0:00")
    else:
        pn_pim = p.get("pn_pim", "")
        record["gp"] = clean_stat_int(p.get("gp"))
        record["g"] = clean_stat_int(p.get("g"))
        record["a"] = clean_stat_int(p.get("a"))
        record["pts"] = clean_stat_int(p.get("pts"))
        record["sh"] = clean_stat_int(p.get("sh"))
        record["blk"] = clean_stat_int(p.get("blk"))
        record["ppg"] = clean_stat_int(p.get("ppg"))
        record["shg"] = clean_stat_int(p.get("shg"))
        record["gwg"] = clean_stat_int(p.get("gwg"))
        record["pn_pim"] = clean_pn_pim(pn_pim)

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
                logger.warning(f"Goaltender '{name}' scraped from stats but not found on roster - dropped")
            continue

        seen.add(name.lower())
        p = dict(sp)
        if r_info:
            p["name"] = r_info.get("name") or name
            p["number"] = sp.get("number") or r_info.get("number", "")
            p["position"] = "G" if (sp.get("is_goalie") or sp.get("position") == "G") else (r_info.get("position") or sp.get("position", "F"))
            p["year"] = r_info.get("year") or sp.get("year", "")
        merged.append(finalize_player(p))

    return merged

# EDIT 2: Updated build_team_data() with apply_game_log()
def build_team_data(team_cfg: Dict[str, Any], style_label: str, team_stats: Dict[str, str],
                    merged: List[Dict[str, str]]) -> Dict[str, Any]:
    slug, label = team_cfg["slug"], team_cfg["name"]
    gender = team_cfg.get("gender", "men")
    conf = team_cfg.get("conference", "NCHC" if gender == "men" else "WCHA")
    now = now_iso()
    data = {
        "team": label,
        "slug": slug,
        "gender": gender,
        "sport": "hockey",
        "conference": conf,
        "last_scan": now,
        "last_updated": now,
        "generated_at": now,
        "source_stats_url": team_cfg["stats_url"],
        "source_roster_url": team_cfg.get("roster_url", ""),
        "site_style": style_label,
        "team_stats": team_stats,
        "players": merged,
    }
    # Game log: only St. Thomas and its next home opponent get one (see game_logs.py)
    return apply_game_log(data, slug, team_cfg.get("style", "new"), read_existing_json(slug))

# ══ NEW STYLE: Skaters -> Goaltenders SWITCH (Sidearm Nuxt/Vue) ══════════════
SELECT_SHOWS_GOALIES_JS = r"""
() => Array.from(document.querySelectorAll('button[data-test-id="s-select__box"], button.s-select-box'))
        .some(b => /goaltender|goalie/i.test(b.textContent || ''))
"""

GOALIE_HEADERS_JS = r"""
() => {
  const want = ['GAA', 'GA/AVG', 'GAAVG', 'SV%', 'SV', 'SAVES', 'GA', 'MIN'];
  return Array.from(document.querySelectorAll('th')).some(th => {
    if (!th.offsetParent) return false;
    const t = (th.textContent || '').replace(/\s+/g, ' ').trim().toUpperCase();
    return want.includes(t);
  });
}
"""

async def _find_player_select(page: Page):
    """Return the select button that currently reads Skaters/Goaltenders (not Overall/Conference/season)."""
    boxes = page.locator('button[data-test-id="s-select__box"], button.s-select-box')
    try:
        total = await boxes.count()
    except Exception:
        return None
    for i in range(total):
        box = boxes.nth(i)
        try:
            txt = (await box.inner_text()).strip()
        except Exception:
            continue
        if re.search(r"skater|goaltender|goalie", txt, re.I):
            return box
    return None

async def switch_to_goaltenders(page: Page, label: str, attempts: int = GOALIE_SWITCH_ATTEMPTS) -> bool:
    """
    Switch the New Style stats table from Skaters to Goaltenders and CONFIRM it happened.
    Retries because clicking before Vue finishes hydrating (or while the page is busy)
    silently does nothing. Returns True only when the goalie table is actually on screen.
    """
    for attempt in range(1, attempts + 1):
        try:
            box = await _find_player_select(page)
            if box is None:
                logger.warning(f"[{label}] goalie switch {attempt}/{attempts}: Skaters/Goaltenders dropdown not found yet")
                await page.wait_for_timeout(1500 * attempt)
                continue

            current = (await box.inner_text()).strip()
            if not re.search(r"goaltender|goalie", current, re.I):
                await box.scroll_into_view_if_needed()
                if attempt == 2:
                    await box.evaluate("el => el.click()")
                else:
                    await box.click()

                option = page.locator('[role="option"]').filter(
                    has_text=re.compile(r"goaltender|goalie", re.I)).first
                await option.wait_for(state="visible", timeout=4000)
                try:
                    await option.click(timeout=3000)
                except Exception:
                    await option.evaluate("el => el.click()")

                await page.wait_for_function(SELECT_SHOWS_GOALIES_JS, timeout=5000)

            await page.wait_for_function(GOALIE_HEADERS_JS, timeout=6000)
            logger.info(f"[{label}] switched to Goaltenders on attempt {attempt}/{attempts}")
            return True

        except Exception as e:
            first_line = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
            logger.warning(f"[{label}] goalie switch {attempt}/{attempts} failed: {first_line}")
            try:
                await page.keyboard.press("Escape")
            except Exception:
                pass
            await page.wait_for_timeout(1500 * attempt)

    logger.error(f"[{label}] could NOT switch to Goaltenders after {attempts} attempts")
    return False

# ── Scrape Single Team Pipeline: NEW STYLE (Vue/Nuxt dropdowns) ──────────────
async def scrape_single_team_new_style(context: BrowserContext, team_cfg: Dict[str, Any],
                                       semaphore: asyncio.Semaphore) -> Dict[str, Any]:
    async with semaphore:
        slug, label = team_cfg["slug"], team_cfg["name"]
        gender_desc = "Women's" if team_cfg.get("gender") == "women" else "Men's"
        logger.info(f"Processing {label} ({gender_desc} Hockey, new style)...")

        roster_task = asyncio.create_task(fetch_roster(context, team_cfg.get("roster_url", ""), label))

        raw_players: List[Dict[str, Any]] = []
        team_stats: Dict[str, str] = {k: "-" for k in TEAM_STAT_KEYS}
        style = "New Style (Sidearm Nuxt/Vue)"

        page: Optional[Page] = None
        try:
            page = await context.new_page()
            await page.goto(team_cfg["stats_url"], wait_until="domcontentloaded", timeout=35000)
            try:
                await page.wait_for_selector("table, button[data-test-id='s-select__box'], button[role='tab']", timeout=8000)
            except Exception:
                pass
            try:
                await page.wait_for_load_state("networkidle", timeout=6000)
            except Exception:
                pass

            # 1. Skaters table (default active view)
            html_skaters = await page.content()
            soup_skaters = BeautifulSoup(html_skaters, "html.parser")
            skaters = parse_skaters_table(soup_skaters)
            raw_players.extend(skaters)
            logger.info(f"[{label}] parsed {len(skaters)} skater row(s)")

            # 2. Switch dropdown to Goaltenders (retries + verifies the swap)
            goalies: List[Dict[str, Any]] = []
            if await switch_to_goaltenders(page, label):
                soup_goalies = BeautifulSoup(await page.content(), "html.parser")
                goalies = parse_goalies_table(soup_goalies)
                logger.info(f"[{label}] parsed {len(goalies)} goaltender row(s)")
                if not goalies:
                    await dump_debug(page, slug, "goalies_empty")
            else:
                await dump_debug(page, slug, "goalie_switch_failed")
            raw_players.extend(goalies)

            if not any(p.get("is_goalie") for p in raw_players):
                raw_players.extend(parse_goalies_table(soup_skaters))

            # 3. Team Stats tab
            try:
                team_stats_tab = page.locator('button[data-test-id="s-tab__link"], button[role="tab"]').filter(
                    has_text=re.compile(r"Team Stats", re.I)).first
                if await team_stats_tab.count() > 0:
                    await team_stats_tab.click()
                    try:
                        await page.wait_for_selector(
                            "th:has-text('SHOT'), th:has-text('POWER PLAY'), td:has-text('Goals per game'), td:has-text('Goals/Game')",
                            timeout=4000
                        )
                    except Exception:
                        await page.wait_for_timeout(800)

                    html_team = await page.content()
                    soup_team = BeautifulSoup(html_team, "html.parser")
                    parsed_ts = parse_team_stats(soup_team)
                    if any(v != "-" for v in parsed_ts.values()):
                        team_stats = parsed_ts
            except Exception as e:
                logger.debug(f"[{label}] Team Stats tab navigation: {e}")

            if all(v == "-" for v in team_stats.values()):
                team_stats = parse_team_stats(soup_skaters)

            # EDIT 3: Game-by-Game (only St. Thomas + its next home opponent)
            if slug in GAME_LOG_ROLES:
                GAME_LOG_RESULTS[slug] = await collect_game_log_new_style(page, label)

        except Exception as e:
            logger.error(f"[{label}] Error navigating stats page: {e}")
        finally:
            if page:
                await page.close()

        roster_lookup = await roster_task
        merged = merge_with_roster(raw_players, roster_lookup)
        logger.info(f"[{label}] {len(merged)} players ({sum(1 for p in merged if p.get('is_goalie') == 'true')} goalies), "
                    f"team stats found: {sum(1 for v in team_stats.values() if v != '-')}/{len(TEAM_STAT_KEYS)}")
        team_data = build_team_data(team_cfg, style, team_stats, merged)
        return write_team_json(slug, team_data)

# ── Scrape Single Team Pipeline: OLD STYLE (jQuery UI tabs) ──────────────────
async def scrape_single_team_old_style(context: BrowserContext, team_cfg: Dict[str, Any],
                                       semaphore: asyncio.Semaphore) -> Dict[str, Any]:
    async with semaphore:
        slug, label = team_cfg["slug"], team_cfg["name"]
        gender_desc = "Women's" if team_cfg.get("gender") == "women" else "Men's"
        logger.info(f"Processing {label} ({gender_desc} Hockey, old style)...")

        roster_task = asyncio.create_task(fetch_roster(context, team_cfg.get("roster_url", ""), label))

        raw_players: List[Dict[str, Any]] = []
        team_stats: Dict[str, str] = {k: "-" for k in TEAM_STAT_KEYS}

        page: Optional[Page] = None
        try:
            page = await context.new_page()
            await page.goto(team_cfg["stats_url"], wait_until="domcontentloaded", timeout=35000)
            try:
                await page.wait_for_selector("table, li[role='tab']", timeout=8000)
            except Exception:
                pass

            # 1. Team tab
            if not await _ensure_ui_tab(page, "team"):
                logger.warning(f"[{label}] Could not confirm Team tab is selected; parsing DOM anyway.")
            soup_team = BeautifulSoup(await page.content(), "html.parser")
            team_stats = parse_team_stats_old(soup_team)

            # 2. Individual -> Overall -> Skaters
            await _ensure_ui_tab(page, "individual")
            await _ensure_ui_tab(page, "individual-overall")
            await _ensure_ui_tab(page, "individual-overall-skaters")
            soup_sk = BeautifulSoup(await page.content(), "html.parser")
            skaters = parse_skaters_table_grouped(soup_sk)

            # 3. Individual -> Overall -> Goaltenders
            await _ensure_ui_tab(page, "individual-overall-goaltenders")
            soup_gk = BeautifulSoup(await page.content(), "html.parser")
            goalies = parse_goalies_table_grouped(soup_gk)

            raw_players.extend(goalies)
            raw_players.extend(skaters)

            # EDIT 4: Game-By-Game (only St. Thomas + its next home opponent)
            if slug in GAME_LOG_ROLES:
                await _ensure_ui_tab(page, "game")
                GAME_LOG_RESULTS[slug] = collect_game_log_old_style(
                    BeautifulSoup(await page.content(), "html.parser"), label)

        except Exception as e:
            logger.error(f"[{label}] Error navigating stats page: {e}")
        finally:
            if page:
                await page.close()

        roster_lookup = await roster_task
        merged = merge_with_roster(raw_players, roster_lookup)
        logger.info(f"[{label}] {len(merged)} players ({sum(1 for p in merged if p.get('is_goalie') == 'true')} goalies), "
                    f"team stats found: {sum(1 for v in team_stats.values() if v != '-')}/{len(TEAM_STAT_KEYS)}")
        team_data = build_team_data(team_cfg, "Old Style (jQuery UI tabs)", team_stats, merged)
        return write_team_json(slug, team_data)

# ── Arizona State (WMT Statistics, stats inside an <iframe>) ─────────────────
def _strip_asu_name(raw: str) -> str:
    return re.sub(r"\s*,?\s*open statistics\s*$", "", " ".join(str(raw).split()), flags=re.I).strip()

async def fetch_roster_asu_list(context: BrowserContext, roster_url: str, label: str) -> Dict[str, Dict[str, str]]:
    """Card/list roster: <li><strong>#</strong> ... <h3><a>Name</a></h3> ... <strong>Class</strong> ... <strong>Position</strong>"""
    roster_lookup: Dict[str, Dict[str, str]] = {}
    if not roster_url:
        return roster_lookup
    page: Optional[Page] = None
    try:
        page = await context.new_page()
        await page.goto(roster_url, wait_until="domcontentloaded", timeout=25000)
        try:
            await page.wait_for_selector("h3", timeout=10000)
        except Exception:
            pass
        try:
            await page.wait_for_load_state("networkidle", timeout=3000)
        except Exception:
            pass
        soup = BeautifulSoup(await page.content(), "html.parser")
        for li in soup.find_all("li"):
            h3 = li.find("h3")
            if not h3:
                continue
            name_el = h3.find("a") or h3
            name = clean_name(_strip_asu_name(name_el.get_text(strip=True)))
            if not is_valid_player_candidate(name):
                continue
            num, pos, yr = "", "", ""
            for strong in li.find_all("strong"):
                txt = strong.get_text(strip=True)
                if not num and re.match(r"^\d{1,2}$", txt):
                    num = clean_number(txt)
                elif not pos and normalize_position(txt):
                    pos = normalize_position(txt)
                elif not yr and normalize_year(txt):
                    yr = normalize_year(txt)
            _add_roster(roster_lookup, name, num, pos, yr)
    except Exception as e:
        logger.warning(f"[{label}] ASU list roster fetch error: {e}")
    finally:
        if page:
            await page.close()
    return roster_lookup

async def fetch_roster_asu(context: BrowserContext, roster_url: str, label: str) -> Dict[str, Dict[str, str]]:
    lookup = await fetch_roster(context, roster_url, label)
    if len(lookup) >= MIN_ROSTER_ENTRIES:
        return lookup
    list_url = re.sub(r"view=\w+", "view=list", roster_url) if "view=" in roster_url else (
        roster_url + ("&" if "?" in roster_url else "?") + "view=list")
    for url in dict.fromkeys([roster_url, list_url]):
        alt = await fetch_roster_asu_list(context, url, label)
        if len(alt) > len(lookup):
            lookup = alt
        if len(lookup) >= MIN_ROSTER_ENTRIES:
            break
    return lookup

def parse_players_asu(soup: BeautifulSoup, kind: str) -> List[Dict[str, Any]]:
    """kind: 'skaters' or 'goalies'. Reuses the header flattening helpers (header = 1-2 rows)."""
    mapper = map_skater_header if kind == "skaters" else map_goalie_header
    out: List[Dict[str, Any]] = []
    for table in soup.find_all("table"):
        mapping, body_rows, _ = _grouped_mapping(table, mapper)
        if kind == "skaters":
            if not ("g" in mapping and "pts" in mapping and "gp" in mapping):
                continue
        else:
            if not ("gp" in mapping and ("gaa" in mapping or "sv_pct" in mapping or "ga" in mapping)):
                continue
        name_idx = mapping.get("name", 1)
        num_idx = mapping.get("number", 0)

        for r in body_rows:
            cells = [" ".join(c.get_text(" ", strip=True).split()) for c in r.find_all(["td", "th"])]
            if len(cells) < 5:
                continue
            c_name = clean_name(_strip_asu_name(cells[name_idx] if name_idx < len(cells) else ""))
            if not is_valid_player_candidate(c_name):
                continue
            raw_num = cells[num_idx] if num_idx < len(cells) else ""

            if kind == "skaters":
                p: Dict[str, Any] = {"number": clean_number(raw_num), "name": c_name,
                                     "position": "F", "year": "", "is_goalie": False}
                for key in ("gp", "g", "a", "pts", "sh", "blk", "ppg", "shg", "gwg"):
                    p[key] = _cell(cells, mapping, key, "0")
                if "pn_pim" in mapping:
                    p["pn_pim"] = _cell(cells, mapping, "pn_pim", "0-0")
                elif "pen" in mapping and "pim" in mapping:
                    p["pn_pim"] = f"{_cell(cells, mapping, 'pen', '0')}-{_cell(cells, mapping, 'pim', '0')}"
                else:
                    p["pn_pim"] = "0-0"
            else:
                gp = _cell(cells, mapping, "gp", "0")
                ga_str = _cell(cells, mapping, "ga", "0")
                min_str = _cell(cells, mapping, "min", "0:00")
                raw_gaa = _cell(cells, mapping, "gaa", "0.00")
                final_gaa = _compute_gaa(raw_gaa, ga_str, min_str)
                p = {
                    "number": clean_number(raw_num), "name": c_name, "position": "G",
                    "year": "", "is_goalie": True,
                    # ASU publishes GP but no GS column, so only games played is recorded.
                    "gp_gs": f"{gp}-{_cell(cells, mapping, 'gs', '0')}" if "gs" in mapping else gp,
                    "ga": ga_str,
                    "gaa": final_gaa,
                    "sv": _cell(cells, mapping, "sv", "0"),
                    "sv_pct": _cell(cells, mapping, "sv_pct", ".000"),
                    "sho": _cell(cells, mapping, "sho", "0"),
                    "w_l_t": (f"{clean_stat_int(_cell(cells, mapping, 'w', '0'))}-"
                              f"{clean_stat_int(_cell(cells, mapping, 'l', '0'))}-"
                              f"{clean_stat_int(_cell(cells, mapping, 't', '0'))}"),
                    "min": min_str,
                }
            out.append(p)
        if out:
            break
    return out

def parse_team_stats_asu(soup: BeautifulSoup) -> Dict[str, str]:
    """
    One table per section, each preceded by an <h2>. Rows: [label, team, opponent].
    Labels: Goals Per Game / Shot Percentage / Shots Per Game, Power Play Percentage,
    Penalties "Per Game" / "Minutes Per Game", Faceoffs "Percentage". Values are decimals (.227).
    """
    found: Dict[str, str] = {}
    section = ""
    for el in soup.find_all(["h1", "h2", "h3", "table"]):
        if el.name != "table":
            section = _OLD_SECTIONS.get(_norm(el.get_text(" ", strip=True)), section)
            continue
        for row in el.find_all("tr"):
            cells = [" ".join(c.get_text(" ", strip=True).split()) for c in row.find_all(["td", "th"])]
            if len(cells) < 2:
                continue
            n0 = _norm(cells[0]).replace(" - ", "-")
            if not n0:
                continue
            if n0 in ("arizona st.", "arizona state", "sun devils", "sort by this column"):
                continue  # header row ("Sort by this column | Arizona St. | Opponents")

            # anchor rows, in case a section heading is not an <h2>
            if n0 == "goals-shots":
                section = "SHOTS"
            elif n0 == "goals-opportunities":
                section = "POWER_PLAYS"
            elif n0 == "won-lost":
                section = "FACEOFFS"

            team_val = cells[1].strip()
            opp_val = cells[2].strip() if len(cells) > 2 else ""

            if section == "SHOTS":
                if "goals per game" in n0 and "goals_per_game" not in found and team_val:
                    found["goals_per_game"] = team_val
                    if opp_val:
                        found["goals_against_per_game"] = opp_val
                elif ("shot percentage" in n0 or "shot pct" in n0) and "shot_pct" not in found:
                    v = _pct_str(team_val)
                    if v:
                        found["shot_pct"] = v
                elif "shots per game" in n0 and "shots_per_game" not in found and team_val:
                    found["shots_per_game"] = team_val
            elif section == "POWER_PLAYS":
                if ("power play percentage" in n0 or "conversion percentage" in n0) and "shooting" not in n0:
                    if "pp_pct" not in found:
                        v = _pct_str(team_val)
                        if v:
                            found["pp_pct"] = v
                    if "pk_pct" not in found:
                        pk = _pk_str(opp_val)
                        if pk:
                            found["pk_pct"] = pk
            elif section == "PENALTIES":
                if "per game" in n0 and "minute" not in n0 and "pen_per_game" not in found and team_val:
                    found["pen_per_game"] = team_val
                elif "minutes per game" in n0 and "pim_per_game" not in found and team_val:
                    found["pim_per_game"] = team_val
            elif section == "FACEOFFS":
                if "percentage" in n0 and "faceoff_pct" not in found:
                    v = _pct_str(team_val)
                    if v:
                        found["faceoff_pct"] = v
    return {k: found.get(k, "-") for k in TEAM_STAT_KEYS}

def tables_debug_dump(soup: BeautifulSoup, max_rows: int = 40) -> str:
    lines = [f"tables on page: {len(soup.find_all('table'))}"]
    for i, t in enumerate(soup.find_all("table")[:10]):
        lines.append(f"  table[{i}] rows={len(t.find_all('tr'))}")
        for r in t.find_all("tr")[:max_rows // 4]:
            lines.append("    " + repr([" ".join(c.get_text(' ', strip=True).split()) for c in r.find_all(['td', 'th'])]))
    return "\n".join(lines)

async def _find_asu_stats_frame(page: Page, timeout_s: float = 25.0) -> Optional[Any]:
    """The stats app lives in an iframe; find the frame that has the Team/Individual tabs."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        for fr in page.frames:
            try:
                if await fr.get_by_role("tab", name=re.compile(r"^\s*Individual\s*$", re.I)).count() > 0:
                    return fr
            except Exception:
                continue
        await page.wait_for_timeout(500)
    return None

async def _click_frame_tab(frame: Any, name: str) -> bool:
    """Select a role=tab inside the stats frame and confirm aria-selected."""
    tab = frame.get_by_role("tab", name=re.compile(rf"^\s*{re.escape(name)}\s*$", re.I)).first
    try:
        if await tab.count() == 0:
            return False
        if (await tab.get_attribute("aria-selected")) != "true":
            try:
                await tab.click(timeout=4000)
            except Exception:
                await tab.evaluate("el => el.click()")
            await frame.page.wait_for_timeout(900)
        return (await tab.get_attribute("aria-selected")) == "true"
    except Exception as e:
        logger.debug(f"ASU tab '{name}' error: {e}")
        return False

async def scrape_single_team_asu(context: BrowserContext, team_cfg: Dict[str, Any],
                                 semaphore: asyncio.Semaphore) -> Dict[str, Any]:
    async with semaphore:
        slug, label = team_cfg["slug"], team_cfg["name"]
        logger.info(f"Processing {label} (Men's Hockey, ASU WMT iframe)...")

        roster_task = asyncio.create_task(fetch_roster_asu(context, team_cfg.get("roster_url", ""), label))

        raw_players: List[Dict[str, Any]] = []
        team_stats: Dict[str, str] = {k: "-" for k in TEAM_STAT_KEYS}

        page: Optional[Page] = None
        try:
            page = await context.new_page()
            await page.goto(team_cfg["stats_url"], wait_until="domcontentloaded", timeout=35000)
            frame = await _find_asu_stats_frame(page)
            if frame is None:
                raise RuntimeError("stats iframe (Team/Individual tabs) not found")

            async def snap() -> BeautifulSoup:
                try:
                    await frame.locator("table").first.wait_for(timeout=8000)
                except Exception:
                    pass
                return BeautifulSoup(await frame.content(), "html.parser")

            # 1. Team tab
            if not await _click_frame_tab(frame, "Team"):
                logger.warning(f"[{label}] Could not confirm Team tab is selected; parsing anyway.")
            soup_team = await snap()
            team_stats = parse_team_stats_asu(soup_team)
            if all(v == "-" for v in team_stats.values()):
                logger.warning(f"[{label}] No team stats parsed. Dump:\n{tables_debug_dump(soup_team)}")

            # 2. Individual -> Overall -> Skaters
            await _click_frame_tab(frame, "Individual")
            await _click_frame_tab(frame, "Overall")
            await _click_frame_tab(frame, "Skaters")
            soup_sk = await snap()
            skaters = parse_players_asu(soup_sk, "skaters")
            if not skaters:
                logger.warning(f"[{label}] No skaters parsed. Dump:\n{tables_debug_dump(soup_sk)}")

            # 3. Goaltenders
            await _click_frame_tab(frame, "Goaltenders")
            soup_gk = await snap()
            goalies = parse_players_asu(soup_gk, "goalies")
            if not goalies:
                logger.warning(f"[{label}] No goalies parsed. Dump:\n{tables_debug_dump(soup_gk)}")

            # Goalies first: they also appear (zero-filled) in the Skaters table.
            raw_players.extend(goalies)
            raw_players.extend(skaters)

        except Exception as e:
            logger.error(f"[{label}] Error navigating stats page: {e}")
        finally:
            if page:
                await page.close()

        roster_lookup = await roster_task
        merged = merge_with_roster(raw_players, roster_lookup)
        logger.info(f"[{label}] {len(merged)} players ({sum(1 for p in merged if p.get('is_goalie') == 'true')} goalies), "
                    f"team stats found: {sum(1 for v in team_stats.values() if v != '-')}/{len(TEAM_STAT_KEYS)}")
        team_data = build_team_data(team_cfg, "ASU (WMT Statistics iframe)", team_stats, merged)
        return write_team_json(slug, team_data)

# ── Per-Team Isolated Browser Context + Router Dispatcher ────────────────────
async def make_context(browser: Browser) -> BrowserContext:
    """Each team gets its own context so concurrent pages never share focus/state."""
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
    style = team_cfg.get("style", "new")
    context = await make_context(browser)
    try:
        if style == "old":
            return await scrape_single_team_old_style(context, team_cfg, semaphore)
        elif style == "asu":
            return await scrape_single_team_asu(context, team_cfg, semaphore)
        return await scrape_single_team_new_style(context, team_cfg, semaphore)
    finally:
        await context.close()

# ── Main Runner ──────────────────────────────────────────────────────────────
async def run_scraper(gender_filter: str, only: Optional[List[str]], debug: bool) -> None:
    global DEBUG_MODE
    DEBUG_MODE = debug

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    before_snapshot = snapshot_updated_times()
    semaphore = asyncio.Semaphore(CONCURRENCY_LIMIT)

    # EDIT 5: Resolve game log roles before dispatching team scrapes
    non_conf_teams = load_non_conf_config()
    teams = list(TEAMS_CONFIG) + non_conf_teams
    resolve_game_log_roles(
        {g: [t for t in TEAMS_CONFIG if t.get("gender") == g] for g in ("men", "women")},
        {t["gender"]: t for t in non_conf_teams},
    )
    all_teams = list(teams)

    if gender_filter != "all":
        teams = [t for t in teams if t.get("gender") == gender_filter]

    if only:
        wanted = [o.strip().lower() for o in only if o.strip()]
        teams = [t for t in teams if any(w in t["name"].lower() or w in t["slug"].lower() for w in wanted)]

    logger.info(f"=== Starting Scraping for {len(teams)} Hockey Team(s) (Gender: {gender_filter}) -> {OUT_DIR} ===")
    start = time.time()
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"]
        )

        results = await asyncio.gather(
            *[scrape_team(browser, t, semaphore) for t in teams],
            return_exceptions=True,
        )
        await browser.close()

    for t, res in zip(teams, results):
        if isinstance(res, Exception):
            logger.error(f"[{t['name']} ({t.get('gender')})] scrape failed: {res!r}")

    # Write overall status file for hockey
    write_run_status("hockey", before_snapshot)

    # Build St. Thomas roster Excel workbooks (Men's & Women's)
    export_st_thomas_workbooks(all_teams, gender_filter)

    logger.info(f"Finished in {time.time() - start:.1f}s")

def main() -> None:
    ap = argparse.ArgumentParser(description="NCHC Men's and WCHA Women's Hockey Stats Scraper")
    ap.add_argument("--gender", choices=["all", "men", "women"], default="all",
                    help="Filter by gender (default: all)")
    ap.add_argument("--only", help='Comma-separated team names/slugs, e.g. "St. Thomas,Minnesota,St. Cloud State"')
    ap.add_argument("--debug", action="store_true",
                    help="Save HTML + screenshot to debug/ when a goalie step fails")
    args = ap.parse_args()

    asyncio.run(run_scraper(
        gender_filter=args.gender,
        only=args.only.split(",") if args.only else None,
        debug=args.debug
    ))

if __name__ == "__main__":
    main()
