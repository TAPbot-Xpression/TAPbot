#!/usr/bin/env python3
"""
scrapers/basketball/scrape_basketball.py
Unified Summit League Basketball player season stats and roster scraper (Men's & Women's)
plus flexible "Non-Conf" slots for any Sidearm opponent.

JSON layout (identical for every team file, so Datalinq graphics can use one path):
    {
      "team": "St. Thomas",
      "slug": "st_thomas_men",
      "gender": "men",
      "last_scan": "2026-11-27T03:30:00+00:00",
      "last_updated": "2026-11-26T21:15:00+00:00",
      "generated_at": "2026-11-26T21:15:00+00:00",
      "team_stats_status": "ok" | "partial" | "kept_previous" | "not_found" | "empty",
      "team_stats_missing": [],
      "team_stats": { ... 17 keys ... },               <- OVERALL team stats (including opp_ppg)
      "conference_team_stats_status": "ok" | "partial" | "no_games" | "kept_previous" |
                                      "not_available_old_style" | "selector_not_found" |
                                      "not_confirmed" | "unverified_same_as_overall" |
                                      "error" | "not_found" | "empty",
      "conference_team_stats_missing": [],
      "conference_team_stats": { ... same 17 keys ... }, <- CONFERENCE-ONLY team stats
      "players": [                                      <- PLAYER group
          { "number": "13", "name": "...", ... },       (every row starts with number)
      ]
    }

Also writes `docs/basketball/last_scan.json` tracking run status and latest data update across all teams:
    {
      "sport": "basketball",
      "last_scan": "2026-11-28T09:32:10+00:00",
      "last_updated": "2026-11-27T03:20:41+00:00",
      "teams_updated": ["st_thomas_men", "omaha_women"]
    }

Optimizations & safeguards applied:
  1. Full async concurrency across teams via asyncio.Semaphore(5) + asyncio.gather.
  2. Concurrent stats and roster page fetching per team via asyncio.gather.
  3. Playwright resource routing (aborts image, media, and font downloads).
  4. Explicit selector-based waits replacing sluggish networkidle timeouts.
  5. Dual timestamps (last_scan advances every run; last_updated only changes when stats change).
  6. Global run status file (last_scan.json) with last_updated key matching elsewhere.
  7. Empty-scrape & partial-failure safeguards: keeps existing player and team stats.
  8. Dedicated multi-tab interaction for Old Style teams:
     - Overall tab (#individual-overall) -> Season Totals (PTS, OFF REB, DEF REB, TOT REB, AST, TO, STL, BLK, MIN, etc.)
     - Averages tab (#individual-averages) -> Per-Game Averages (AVG, MIN/G, REB/G, AST/G, TO/G, STL/G, BLK/G)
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
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from playwright.async_api import BrowserContext, Page, async_playwright

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)
logger = logging.getLogger("basketball_scraper")
sys.setrecursionlimit(20000)

# ── Dynamic Path Resolution ──────────────────────────────────────────────────
SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[1] if len(SCRIPT_DIR.parents) >= 2 else SCRIPT_DIR
OUT_DIR = REPO_ROOT / "docs" / "basketball"
NON_CONF_CONFIG_PATH = SCRIPT_DIR / "non_conf_config.json"
RUN_STATUS_FILE = "last_scan.json"

CONCURRENCY_LIMIT = 5
MIN_ROSTER_ENTRIES = 8
MAX_CACHE_HOURS = 18
NON_CONF_SLUGS = {"men": "non_conf_men", "women": "non_conf_women"}

CONF_OPTION_RE = re.compile(r"^\s*conference(\s+only)?\s*$", re.I)

CONF_KEEP_PREVIOUS_ON = {
    "no_games", "selector_not_found", "not_confirmed",
    "unverified_same_as_overall", "error", "not_found",
}

# ── Summit League Men's Basketball Configuration (_men slugs) ─────────────────
MENS_TEAMS_CONFIG: List[Dict[str, Any]] = [
    {
        "name": "Kansas City",
        "slug": "kansas_city_men",
        "style": "new",
        "stats_url": "https://kcroos.com/sports/mens-basketball/stats/2026-27",
        "roster_url": "https://kcroos.com/sports/mens-basketball/roster/print/2026-27",
    },
    {
        "name": "North Dakota",
        "slug": "north_dakota_men",
        "style": "old",
        "stats_url": "https://fightinghawks.com/sports/mens-basketball/stats/2026-27",
        "roster_url": "https://fightinghawks.com/sports/mens-basketball/roster?print=true",
    },
    {
        "name": "North Dakota State",
        "slug": "north_dakota_state_men",
        "style": "new",
        "stats_url": "https://gobison.com/sports/mens-basketball/stats/2026-27",
        "roster_url": "https://gobison.com/sports/mens-basketball/roster/print",
    },
    {
        "name": "Omaha",
        "slug": "omaha_men",
        "style": "new",
        "stats_url": "https://omahamavs.com/sports/mens-basketball/stats/2026-27",
        "roster_url": "https://omahamavs.com/sports/mens-basketball/roster/print",
    },
    {
        "name": "Oral Roberts",
        "slug": "oral_roberts_men",
        "style": "old",
        "stats_url": "https://oruathletics.com/sports/mens-basketball/stats/2026-27",
        "roster_url": "https://oruathletics.com/sports/mens-basketball/roster?print=true",
    },
    {
        "name": "South Dakota",
        "slug": "south_dakota_men",
        "style": "old",
        "stats_url": "https://goyotes.com/sports/mens-basketball/stats/2026-27",
        "roster_url": "https://goyotes.com/sports/mens-basketball/roster?print=true",
    },
    {
        "name": "South Dakota State",
        "slug": "south_dakota_state_men",
        "style": "new",
        "stats_url": "https://gojacks.com/sports/mens-basketball/stats/2026-27",
        "roster_url": "https://gojacks.com/sports/mens-basketball/roster/print",
    },
    {
        "name": "St. Thomas",
        "slug": "st_thomas_men",
        "style": "new",
        "stats_url": "https://tommiesports.com/sports/mbball/stats/2026-27",
        "roster_url": "https://tommiesports.com/sports/mbball/roster/print",
    },
]

# ── Summit League Women's Basketball Configuration ────────────────────────────
WOMENS_TEAMS_CONFIG: List[Dict[str, Any]] = [
    {
        "name": "Kansas City",
        "slug": "kansas_city_women",
        "style": "new",
        "stats_url": "https://kcroos.com/sports/womens-basketball/stats/2026-27",
        "roster_url": "https://kcroos.com/sports/womens-basketball/roster/print/2026-27",
    },
    {
        "name": "North Dakota",
        "slug": "north_dakota_women",
        "style": "old",
        "stats_url": "https://fightinghawks.com/sports/womens-basketball/stats/2026-27",
        "roster_url": "https://fightinghawks.com/sports/womens-basketball/roster?print=true",
    },
    {
        "name": "North Dakota State",
        "slug": "north_dakota_state_women",
        "style": "new",
        "stats_url": "https://gobison.com/sports/womens-basketball/stats/2026-27",
        "roster_url": "https://gobison.com/sports/womens-basketball/roster/print",
    },
    {
        "name": "Omaha",
        "slug": "omaha_women",
        "style": "new",
        "stats_url": "https://omahamavs.com/sports/womens-basketball/stats/2026-27",
        "roster_url": "https://omahamavs.com/sports/womens-basketball/roster/print/2026-27",
    },
    {
        "name": "Oral Roberts",
        "slug": "oral_roberts_women",
        "style": "old",
        "stats_url": "https://oruathletics.com/sports/womens-basketball/stats/2026-27",
        "roster_url": "https://oruathletics.com/sports/womens-basketball/roster/2026-27?print=true",
    },
    {
        "name": "South Dakota",
        "slug": "south_dakota_women",
        "style": "old",
        "stats_url": "https://goyotes.com/sports/womens-basketball/stats/2026-27",
        "roster_url": "https://goyotes.com/sports/womens-basketball/roster?print=true",
    },
    {
        "name": "South Dakota State",
        "slug": "south_dakota_state_women",
        "style": "new",
        "stats_url": "https://gojacks.com/sports/womens-basketball/stats/2026-27",
        "roster_url": "https://gojacks.com/sports/womens-basketball/roster/print",
    },
    {
        "name": "St. Thomas",
        "slug": "st_thomas_women",
        "style": "new",
        "stats_url": "https://tommiesports.com/sports/wbball/stats/2026-27",
        "roster_url": "https://tommiesports.com/sports/wbball/roster/print/2026-27",
    },
]

DISCARD_EXACT_TOKENS = {
    "ft%", "blk", "ast", "tot", "avg", "pts", "off", "def", "min", "stl",
    "fg%", "3pt%", "3p%", "gp", "gs", "pct", "reb", "player", "no.",
    "total", "totals", "team", "opponent", "opponents", "view bio", "bio",
    "team tm team", "teamtmteam", "tm", "#tm", "tm team", "#tm team", "overall",
    "conference", "image", "full name", "name", "scoring", "averages", "minutes",
    "fg", "3pt", "ft", "rebounds", "player name", "title", "yr.", "bio link",
    "statistic", "high", "opponent(s)", "opp", "technical fouls", "deadball rebounds",
    "//", "date", "score", "mar", "unassigned", "pos.", "ht.", "wt.", "cl.",
    "hometown", "high school", "previous school", "major"
}

STAFF_KEYWORDS = [
    "coach", "trainer", "director", "coordinator", "manager", "athletic",
    "operations", "strength", "conditioning", "physician", "assistant",
    "communications", "compliance", "academic", "marketing"
]

_SUFFIX_SET = {"jr", "jr.", "sr", "sr.", "ii", "iii", "iv", "v"}

# ── Team Stats Definition ────────────────────────────────────────────────────
TEAM_STAT_SPECS: List[Tuple[str, str, List[str]]] = [
    ("ppg", "avg", [
        "Points Per Game", "Pts Per Game", "Points/Game", "PPG", "Scoring Offense", "Points per game"]),
    ("opp_ppg", "avg", [
        "Opponent Points Per Game", "Opp Points Per Game", "Opponent PPG", "Opp PPG", "Scoring Defense",
        "Opponent Scoring", "Opp Points/Game", "OPP PPG", "Opponent PTS/G"]),
    ("scoring_margin", "margin", [
        "Scoring Margin", "Score Margin", "Scoring Mgn"]),
    ("fg_pct", "pct", [
        "FG%", "FG Pct", "FG Percentage", "Field Goal Percentage", "Field Goal Pct", "Field Goal %", "FG: Percentage"]),
    ("fg_per_game", "avg", [
        "FG Per Game", "FG/Game", "FG Made Per Game", "FGM Per Game", "Field Goals Per Game", "FG per game", "FG: Per Game", "FGM/G"]),
    ("three_pt_pct", "pct", [
        "3PT: Percentage", "3PT%", "3-PT%", "3FG%", "3P%", "3PT FG%", "3-PT FG%", "3 PT FG%", "3-Point FG%",
        "3-Point Percentage", "Three Point Percentage", "3PT Pct", "3FG Pct"]),
    ("three_pt_per_game", "avg", [
        "3PT: Per Game", "3FG Per Game", "3PT Per Game", "3-PT Per Game", "3PT FG Per Game", "3-PT FG Per Game",
        "3-Point FG Per Game", "3 PT FG Per Game", "3FG/Game", "Three Pointers Per Game", "3PT/Game", "3PT/G"]),
    ("ft_pct", "pct", [
        "FT: Percentage", "FT%", "FT Pct", "FT Percentage", "Free Throw Percentage", "Free Throw Pct", "Free Throw %"]),
    ("ft_per_game", "avg", [
        "FT: Per Game", "FT Per Game", "FT/Game", "FT Made Per Game", "FTM Per Game", "Free Throws Per Game", "FT/G"]),
    ("reb_per_game", "avg", [
        "Rebounds Per Game", "Rebounds/Game", "Reb Per Game", "RPG", "Rebounding", "REB/G"]),
    ("reb_margin", "margin", [
        "Rebound Margin", "Rebounding Margin", "Reb Margin", "Rebound Mgn"]),
    ("ast_per_game", "avg", [
        "Assists Per Game", "Assists/Game", "Ast Per Game", "APG", "AST/G"]),
    ("to_per_game", "avg", [
        "Turnovers Per Game", "Turnovers/Game", "TO Per Game", "TOPG", "TO/G"]),
    ("ast_to_ratio", "ratio", [
        "AST/TO", "Assist/Turnover Ratio", "Assist Turnover Ratio", "AST/TO Ratio",
        "Assists/Turnover", "Assist to Turnover Ratio", "A/TO"]),
    ("pts_off_to", "int", [
        "Points Off TO", "Points Off Turnovers", "Pts Off TO", "Pts Off Turnovers",
        "Points Off of Turnovers", "Points off TOs", "Pts. Off TO", "PTS OFF TO"]),
    ("stl_per_game", "avg", [
        "Steals Per Game", "Steals/Game", "STL Per Game", "SPG", "STL/G"]),
    ("blk_per_game", "avg", [
        "Blocks Per Game", "Blocks/Game", "BLK Per Game", "BPG", "BLK/G"]),
]

TEAM_STAT_KEYS = [spec[0] for spec in TEAM_STAT_SPECS]
TEAM_STAT_KIND = {spec[0]: spec[1] for spec in TEAM_STAT_SPECS}

def _label_key(text: str) -> str:
    return re.sub(r"[^a-z0-9%/:]", "", (text or "").lower())

_LABEL_LOOKUP: Dict[str, str] = {}
for _key, _kind, _aliases in TEAM_STAT_SPECS:
    for _alias in _aliases:
        _LABEL_LOOKUP[_label_key(_alias)] = _key

_NUM_RE = re.compile(r"^[+\-]?\d*\.?\d+%?$")

def _num_text(s: str) -> Optional[str]:
    if s is None:
        return None
    t = str(s).strip().replace("\u2212", "-").replace("\u2013", "-").replace(",", "")
    return t if t and _NUM_RE.match(t) else None

# ── Non-Conf Config Helpers ───────────────────────────────────────────────────
def load_non_conf_config() -> Dict[str, Dict[str, str]]:
    cfg = {g: {"name": "", "stats_url": "", "roster_url": ""} for g in ("men", "women")}
    try:
        with open(NON_CONF_CONFIG_PATH, encoding="utf-8") as f:
            raw = json.load(f)
        for g in ("men", "women"):
            entry = raw.get(g) if isinstance(raw, dict) else None
            if isinstance(entry, dict):
                for k in ("name", "stats_url", "roster_url"):
                    cfg[g][k] = str(entry.get(k, "") or "").strip()
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.error(f"Could not read {NON_CONF_CONFIG_PATH}: {e}")
    return cfg

def derive_roster_candidates(stats_url: str) -> List[str]:
    base = stats_url.strip().split("#")[0].split("?")[0].rstrip("/")
    m = re.match(r"^(.*?)/stats(?:/(\d{4}-\d{2}))?$", base)
    if not m:
        return []
    root, season = m.group(1), m.group(2)

    cands: List[str] = []
    if season:
        cands += [f"{root}/roster/print/{season}", f"{root}/roster/{season}?print=true"]
    cands += [f"{root}/roster/print", f"{root}/roster?print=true"]
    if season:
        cands.append(f"{root}/roster/{season}")
    cands.append(f"{root}/roster")

    seen, unique = set(), []
    for c in cands:
        if c not in seen:
            seen.add(c)
            unique.append(c)
    return unique

def detect_team_name(html: Optional[str], url: str) -> str:
    host = urlparse(url).netloc.lower().replace("www.", "")

    def tidy(text: str) -> str:
        text = re.sub(r"\s+", " ", text).strip()
        cleaned = re.sub(r"\s*(Official\s+)?(Athletics?|Athletic\s+Site|Website|Site)\b.*$", "", text, flags=re.I).strip()
        return cleaned or text

    if html:
        try:
            soup = BeautifulSoup(html, "html.parser")
            og = soup.find("meta", attrs={"property": "og:site_name"})
            if og and og.get("content", "").strip():
                return tidy(og["content"])
            if soup.title and soup.title.string:
                parts = re.split(r"\s+[|\-–—]\s+", soup.title.string.strip())
                good = [p for p in parts
                        if p.strip() and not re.search(r"stat|basketball|roster|schedule|\d{4}", p, re.I)]
                if good:
                    return tidy(good[-1])
        except Exception:
            pass
    return host or "Non-Conf Opponent"

# ── Async Playwright Fetchers ─────────────────────────────────────────────────
async def fetch_page_html(context: BrowserContext, url: str) -> Optional[str]:
    page: Optional[Page] = None
    try:
        page = await context.new_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=25000)
        try:
            await page.wait_for_selector("table, script#__NUXT_DATA__, .sidearm-roster-player", state="attached", timeout=6000)
        except Exception:
            await page.wait_for_timeout(500)
        return await page.content()
    except Exception as e:
        logger.debug(f"Failed to fetch {url}: {e}")
        return None
    finally:
        if page:
            await page.close()

async def fetch_old_style_dual_html(context: BrowserContext, url: str) -> Tuple[Optional[str], Optional[str]]:
    """
    For Sidearm Old Style jQuery UI tabs:
      1. Clicks 'Overall' tab (#individual-overall) and grabs HTML for Season Totals.
      2. Clicks 'Averages' tab (#individual-averages) and grabs HTML for Per-Game Averages.
    """
    page: Optional[Page] = None
    overall_html: Optional[str] = None
    averages_html: Optional[str] = None
    try:
        page = await context.new_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=25000)
        try:
            await page.wait_for_selector("table, ul.ui-tabs-nav", state="attached", timeout=6000)
        except Exception:
            pass

        # 1. Activate Overall Tab
        try:
            overall_tab = page.locator("a[href='#individual-overall'], li[aria-controls='individual-overall'] a").first
            if await overall_tab.count() > 0:
                await overall_tab.click(timeout=3000)
                await page.wait_for_timeout(400)
        except Exception:
            pass
        overall_html = await page.content()

        # 2. Activate Averages Tab
        try:
            avg_tab = page.locator("a[href='#individual-averages'], li[aria-controls='individual-averages'] a").first
            if await avg_tab.count() > 0:
                await avg_tab.click(timeout=3000)
                await page.wait_for_timeout(400)
                averages_html = await page.content()
        except Exception:
            pass

        return overall_html, averages_html
    except Exception as e:
        logger.debug(f"Failed to fetch old style tabs from {url}: {e}")
        return overall_html, averages_html
    finally:
        if page:
            await page.close()

async def _combo_text(box: Any) -> str:
    try:
        sel = box.locator(".s-select__selected-option__text")
        if await sel.count() > 0:
            return (await sel.first.inner_text()).strip()
        return (await box.inner_text()).strip()
    except Exception:
        return ""

async def fetch_conference_html(context: BrowserContext, url: str) -> Tuple[Optional[str], str]:
    page: Optional[Page] = None
    try:
        page = await context.new_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=25000)
        try:
            await page.wait_for_selector('button[role="combobox"][data-test-id="s-select__box"], table', timeout=6000)
        except Exception:
            pass

        combos = page.locator('button[role="combobox"][data-test-id="s-select__box"]')
        total = await combos.count()
        if total == 0:
            return None, "selector_not_found"

        order: List[Tuple[int, int]] = []
        for i in range(total):
            label = (await combos.nth(i).get_attribute("aria-label")) or ""
            order.append((0 if "first" in label.lower() else 1, i))
        order.sort()

        tried_click = False
        for _, i in order:
            box = combos.nth(i)
            try:
                if CONF_OPTION_RE.match(await _combo_text(box)):
                    return await page.content(), "selected"

                await box.scroll_into_view_if_needed(timeout=3000)
                await box.click(timeout=3000)

                opts = page.locator('[role="option"]')
                target = None
                for j in range(await opts.count()):
                    txt = (await opts.nth(j).inner_text()).strip()
                    if CONF_OPTION_RE.match(txt):
                        target = opts.nth(j)
                        break

                if target is None:
                    await page.keyboard.press("Escape")
                    continue

                await target.click(timeout=3000)
                tried_click = True
                try:
                    await page.wait_for_selector("table", timeout=4000)
                except Exception:
                    await page.wait_for_timeout(800)

                if CONF_OPTION_RE.match(await _combo_text(box)):
                    return await page.content(), "selected"
            except Exception:
                continue

        return None, ("not_confirmed" if tried_click else "selector_not_found")
    except Exception as e:
        logger.debug(f"Failed to load Conference view: {e}")
        return None, "error"
    finally:
        if page:
            await page.close()

# ── Normalization & Cleaning Helpers ──────────────────────────────────────────
def clean_stat_int(val: Any) -> str:
    if val is None:
        return "0"
    s = str(val).strip()
    if not s or s in ("-", "--", "—", "null", "None", "N/A", "na"):
        return "0"
    try:
        num = float(s)
        return str(int(round(num)))
    except Exception:
        m = re.match(r"^(\d+)", s)
        return m.group(1) if m else "0"

def clean_stat_float(val: Any) -> str:
    if val is None:
        return "0.0"
    s = str(val).strip()
    if not s or s in ("-", "--", "—", "null", "None", "N/A", "na"):
        return "0.0"
    try:
        return f"{float(s):.1f}"
    except Exception:
        return "0.0"

def clean_stat_pct(val: Any) -> str:
    if val is None:
        return ".000"
    s = str(val).strip().replace("%", "")
    if not s or s in ("-", "--", "—", "null", "None", "N/A", "na"):
        return ".000"
    try:
        num = float(s)
        if num == 0.0:
            return ".000"
        if num > 1.0:
            num = num / 100.0
        if num >= 1.0:
            return "1.000"
        formatted = f"{num:.3f}"
        return formatted.lstrip("0") if formatted.startswith("0.") else formatted
    except Exception:
        return ".000"

def clean_stat_margin(val: Any) -> str:
    t = _num_text(val) if val is not None else None
    if t is None:
        return "0.0"
    try:
        num = round(float(t.replace("%", "")), 1)
        return "0.0" if num == 0 else f"{num:.1f}"
    except Exception:
        return "0.0"

def clean_stat_ratio(val: Any) -> str:
    t = _num_text(val) if val is not None else None
    if t is None:
        return "0.00"
    try:
        return f"{float(t):.2f}"
    except Exception:
        return "0.00"

def format_team_stat(key: str, raw: Optional[str]) -> str:
    kind = TEAM_STAT_KIND[key]
    if kind == "pct":
        return clean_stat_pct(raw)
    if kind == "margin":
        return clean_stat_margin(raw)
    if kind == "ratio":
        return clean_stat_ratio(raw)
    if kind == "int":
        return clean_stat_int(raw)
    return clean_stat_float(raw)

def clean_name(raw_name: str) -> str:
    if not raw_name:
        return ""

    text = raw_name.replace("View Bio", "").replace("Image", "").strip()
    text = re.sub(r"['\"]+", "", text).strip()
    if "@" in text or not text:
        return ""

    text = re.sub(r"#\d{1,2}\b", " ", text)
    text = re.sub(r"#?tm\b", " ", text, flags=re.I)

    dup_m = re.search(r"^(.*?)(?:\d{1,2})?\1$", text)
    if dup_m and len(dup_m.group(1)) > 3:
        text = dup_m.group(1)

    text = text.strip().rstrip(",").strip()

    if "," in text:
        raw_parts = [re.sub(r"\b\d{1,2}\b", "", p).strip() for p in text.split(",") if p.strip()]
        last_name = raw_parts[0]
        first_name = ""
        suffix = ""

        remaining = raw_parts[1:]
        non_suffix = []
        for p in remaining:
            if p.lower() in _SUFFIX_SET or re.sub(r"[^a-z]", "", p.lower()) in {"jr", "sr", "ii", "iii", "iv", "v"}:
                suffix = p
            else:
                non_suffix.append(p)

        first_name = " ".join(non_suffix).strip()

        if first_name and last_name:
            if suffix:
                clean_suf = suffix if suffix.endswith(".") or suffix.upper() in {"II", "III", "IV", "V"} else f"{suffix}."
                text = f"{first_name} {last_name}, {clean_suf.title() if clean_suf.lower().startswith('j') or clean_suf.lower().startswith('s') else clean_suf.upper()}"
            else:
                text = f"{first_name} {last_name}"
        else:
            text = first_name or last_name

    text = re.sub(r"\b\d{1,2}\b", "", text)
    text = " ".join(text.split()).strip()

    words = text.split()
    half = len(words) // 2
    if len(words) >= 4 and half * 2 == len(words) and words[:half] == words[half:]:
        text = " ".join(words[:half])

    return text

def clean_number(raw_num: Any) -> str:
    if raw_num is None:
        return ""
    text = str(raw_num).strip().replace("#", "")
    if text.upper() in ("TM", "TEAM", "TOT", "TOTAL"):
        return ""
    m = re.match(r"^(\d{1,2})$", text)
    if not m:
        return ""
    return str(int(m.group(1)))

def normalize_position(pos_str: str) -> str:
    if not pos_str:
        return ""
    p = pos_str.upper().strip().rstrip(".")
    if re.fullmatch(r"(W|WING|WINGER)(\s*/\s*\w+)?", p):
        return "W"
    if re.fullmatch(r"(G|PG|SG|GUARD)(\s*/\s*\w+)?", p):
        return "G"
    if re.fullmatch(r"(F|C|SF|PF|FORWARD|CENTER)(\s*/\s*\w+)?", p):
        return "F"
    return ""

_CLASS_MAP = {
    "FR": "FR", "FRESHMAN": "FR", "FY": "FR", "FIRST": "FR", "FIRSTYEAR": "FR",
    "1ST": "FR", "1STYEAR": "FR", "1": "FR",
    "SO": "SO", "SOPHOMORE": "SO", "SECOND": "SO", "SECONDYEAR": "SO",
    "2ND": "SO", "2NDYEAR": "SO", "2": "SO",
    "JR": "JR", "JUNIOR": "JR", "THIRD": "JR", "THIRDYEAR": "JR",
    "3RD": "JR", "3RDYEAR": "JR", "3": "JR",
    "SR": "SR", "SENIOR": "SR", "FOURTH": "SR", "FOURTHYEAR": "SR",
    "4TH": "SR", "4THYEAR": "SR", "4": "SR",
    "GR": "GR", "GRAD": "GR", "GRADUATE": "GR", "GRADSTUDENT": "GR",
    "GRADUATESTUDENT": "GR", "GS": "GR", "FIFTH": "GR", "FIFTHYEAR": "GR",
    "5TH": "GR", "5THYEAR": "GR", "5": "GR",
}

def normalize_year(yr_str: str) -> str:
    if not yr_str:
        return ""

    y = re.sub(r"[^A-Z0-9]", "", str(yr_str).upper())
    if not y:
        return ""

    if y in _CLASS_MAP:
        return _CLASS_MAP[y]

    for prefix in ("REDSHIRT", "RS", "R"):
        if y.startswith(prefix):
            remainder = y[len(prefix):]
            if remainder in _CLASS_MAP:
                base = _CLASS_MAP[remainder]
                return f"R-{base}" if base != "GR" else "GR"

    return ""

def is_valid_player_name(name: str) -> bool:
    if not name or len(name.strip()) < 2:
        return False

    raw_low = name.strip().lower()
    condensed = re.sub(r"[\s\-_#]+", "", raw_low)

    if raw_low in DISCARD_EXACT_TOKENS or condensed in DISCARD_EXACT_TOKENS:
        return False
    if any(tok in condensed for tok in ["teamtm", "teamteam", "tmteam", "total", "opponent", "opponents", "gamebygame", "comparison"]):
        return False
    if condensed in ("team", "tm", "totals", "total"):
        return False
    if raw_low.startswith("#tm") or raw_low.startswith("tm "):
        return False
    if re.match(r"^(\.\d+|\d+(\.\d+)?|\d{1,2}/\d{1,2}/\d{2,4})$", raw_low):
        return False
    if re.search(r"\b(vs|at|\d+-\d+)\b", raw_low):
        return False
    if any(staff in raw_low for staff in STAFF_KEYWORDS):
        return False
    if "/" in raw_low and any(st in raw_low for st in ["minn", "wis", "iowa", "neb", "calif", "tex"]):
        return False
    if raw_low.startswith("//") or raw_low == "/" or raw_low == "null":
        return False

    return True

def strip_suffixes(name: str) -> str:
    cleaned = re.sub(r"\b(jr\.?|sr\.?|iii|iv|ii)\b", "", name.lower()).strip()
    return re.sub(r"\s+", " ", cleaned)

def find_roster_entry(
    name: str,
    number: str,
    roster_lookup: Dict[str, Dict[str, str]]
) -> Optional[Dict[str, str]]:
    if not roster_lookup:
        return None

    raw_low = name.lower().strip()

    # Tier 1: Exact name match
    if raw_low in roster_lookup:
        return roster_lookup[raw_low]

    # Tier 2: Exact jersey number match
    if number and f"#{number}" in roster_lookup:
        return roster_lookup[f"#{number}"]

    # Tier 3: Suffix-agnostic match
    base_name = strip_suffixes(raw_low)
    for r_key, r_info in roster_lookup.items():
        if r_key.startswith("#"):
            continue
        if strip_suffixes(r_key) == base_name:
            return r_info

    # Tier 4: Last name + Number correlation
    name_parts = raw_low.split()
    if name_parts:
        last_name = name_parts[-1]
        for r_key, r_info in roster_lookup.items():
            if r_key.startswith("#"):
                continue
            r_parts = r_key.split()
            if r_parts and r_parts[-1] == last_name:
                if not number or r_info.get("number") == number:
                    return r_info

    # Tier 5: Fuzzy name matching
    roster_player_names = [k for k in roster_lookup.keys() if not k.startswith("#")]
    close_matches = difflib.get_close_matches(raw_low, roster_player_names, n=1, cutoff=0.72)
    if close_matches:
        return roster_lookup[close_matches[0]]

    return None

# ── Section / Colgroup Aware Team Stats Parser ───────────────────────────────
def parse_team_stats(html: str) -> Dict[str, str]:
    found: Dict[str, str] = {}
    soup = BeautifulSoup(html, "html.parser")

    def normalize_section_name(text: str) -> str:
        s = (text or "").lower().strip()
        if "rebound" in s:
            return "rebounding"
        if "assist" in s:
            return "assists"
        if "turnover" in s:
            return "turnovers"
        if "steal" in s:
            return "steals"
        if "block" in s:
            return "blocks"
        if "shoot" in s:
            return "shooting"
        if "score" in s or "scoring" in s:
            return "scoring"
        return ""

    for table in soup.find_all("table"):
        current_section = ""
        overall_idx: Optional[int] = None
        opp_idx: Optional[int] = None

        for tr in table.find_all("tr"):
            th_cells = tr.find_all(["th", "td"])
            if th_cells:
                headers = [_label_key(c.get_text(" ", strip=True)) for c in th_cells]
                for idx, h in enumerate(headers):
                    if "overall" in h or "team" in h:
                        overall_idx = idx
                    elif "opponent" in h or "opp" in h:
                        opp_idx = idx
                if overall_idx is not None:
                    break

        for tr in table.find_all("tr"):
            section_cell = tr.find(["th", "td"], attrs={"scope": re.compile(r"colgroup", re.I)}) or \
                           tr.find(["th", "td"], attrs={"id": re.compile(r"^team-(scoring|shooting|rebounding|assists|turnovers|steals|blocks)", re.I)})

            if section_cell:
                sec_text = section_cell.get_text(" ", strip=True)
                norm_sec = normalize_section_name(sec_text)
                if not norm_sec and section_cell.get("id"):
                    norm_sec = normalize_section_name(section_cell.get("id", ""))
                if norm_sec:
                    current_section = norm_sec
                    continue

            cells = tr.find_all(["td", "th"])
            if not (2 <= len(cells) <= 8):
                continue

            cell_texts = [c.get_text(" ", strip=True) for c in cells]
            first_cell_text = cell_texts[0].strip()
            label_norm = _label_key(first_cell_text)

            val: Optional[str] = None
            if overall_idx is not None and overall_idx < len(cell_texts):
                val = _num_text(cell_texts[overall_idx])
            if val is None:
                for t in cell_texts[1:]:
                    val = _num_text(t)
                    if val is not None:
                        break

            if val is None:
                continue

            opp_val: Optional[str] = None
            if opp_idx is not None and opp_idx < len(cell_texts):
                opp_val = _num_text(cell_texts[opp_idx])
            elif len(cell_texts) >= 3:
                opp_val = _num_text(cell_texts[2])

            matched_key: Optional[str] = None

            if current_section == "scoring":
                if "pointspergame" in label_norm or "ppg" in label_norm or label_norm == "pergame":
                    matched_key = "ppg"
                    if opp_val and "opp_ppg" not in found:
                        found["opp_ppg"] = opp_val
                elif "margin" in label_norm:
                    matched_key = "scoring_margin"

            elif current_section == "rebounding":
                if label_norm in ("pergame", "rpg", "pergame:rpg", "pergame/rpg") or "pergame" in label_norm or "rpg" in label_norm:
                    matched_key = "reb_per_game"
                elif label_norm in ("margin", "reboundingmargin", "reboundmargin") or "margin" in label_norm:
                    matched_key = "reb_margin"

            elif current_section == "assists":
                if label_norm in ("pergame", "apg", "pergame:apg", "pergame/apg") or "pergame" in label_norm or "apg" in label_norm:
                    matched_key = "ast_per_game"

            elif current_section == "turnovers":
                if label_norm in ("pergame", "to/g", "topg", "pergame:to/g", "pergame/to/g") or "pergame" in label_norm:
                    matched_key = "to_per_game"
                elif "ratio" in label_norm or "ast/to" in label_norm or "a/to" in label_norm:
                    matched_key = "ast_to_ratio"
                elif "pointsoff" in label_norm or "ptsoff" in label_norm:
                    matched_key = "pts_off_to"

            elif current_section == "steals":
                if label_norm in ("pergame", "stl/g", "spg", "pergame:stl/g", "pergame/stl/g") or "pergame" in label_norm or "stl/g" in label_norm:
                    matched_key = "stl_per_game"

            elif current_section == "blocks":
                if label_norm in ("pergame", "blk/g", "bpg", "pergame:blk/g", "pergame/blk/g") or "pergame" in label_norm or "blk/g" in label_norm:
                    matched_key = "blk_per_game"

            elif current_section == "shooting":
                if "3pt" in label_norm or "3fg" in label_norm:
                    if "percentage" in label_norm or "pct" in label_norm or "%" in label_norm:
                        matched_key = "three_pt_pct"
                    elif "pergame" in label_norm or "/g" in label_norm:
                        matched_key = "three_pt_per_game"
                elif "fg" in label_norm and "3" not in label_norm:
                    if "percentage" in label_norm or "pct" in label_norm or "%" in label_norm:
                        matched_key = "fg_pct"
                    elif "pergame" in label_norm or "/g" in label_norm:
                        matched_key = "fg_per_game"
                elif "ft" in label_norm:
                    if "percentage" in label_norm or "pct" in label_norm or "%" in label_norm:
                        matched_key = "ft_pct"
                    elif "pergame" in label_norm or "/g" in label_norm:
                        matched_key = "ft_per_game"

            if not matched_key:
                matched_key = _LABEL_LOOKUP.get(label_norm)

            if matched_key and matched_key not in found:
                found[matched_key] = val

    return found

def build_team_stats(found: Dict[str, str]) -> Dict[str, str]:
    return {key: format_team_stat(key, found.get(key)) for key in TEAM_STAT_KEYS}

def empty_team_stats() -> Dict[str, str]:
    return build_team_stats({})

def classify_conference_stats(conf: Dict[str, str], overall: Dict[str, str]) -> str:
    if not conf:
        return "no_games"

    nums: List[float] = []
    for v in conf.values():
        try:
            nums.append(float(str(v).replace("%", "")))
        except Exception:
            pass
    if not nums or all(n == 0 for n in nums):
        return "no_games"

    comparable = [k for k in conf if k in overall]
    if len(comparable) >= 8 and all(conf[k] == overall[k] for k in comparable):
        return "unverified_same_as_overall"

    return "ok" if len(conf) == len(TEAM_STAT_KEYS) else "partial"

# ── Roster & Stats Parsers ────────────────────────────────────────────────────
def parse_nuxt_roster_data(html: str) -> Dict[str, Dict[str, str]]:
    roster_lookup: Dict[str, Dict[str, str]] = {}
    patterns = [
        r'<script[^>]+id=["\']__NUXT_DATA__["\'][^>]*>(.*?)</script>',
        r"__NUXT_DATA__\s*=\s*(\[.*?\]);",
        r"window\.__NUXT__\s*=\s*(.*?);\s*</script>",
    ]

    for pat in patterns:
        m = re.search(pat, html, re.DOTALL)
        if not m:
            continue
        try:
            data = json.loads(m.group(1))
            if not isinstance(data, list):
                continue

            def resolve(val: Any) -> str:
                if isinstance(val, int) and 0 <= val < len(data):
                    target = data[val]
                    if isinstance(target, (str, int, float)):
                        return str(target)
                return str(val) if val is not None else ""

            for item in data:
                if not isinstance(item, dict):
                    continue

                raw_name = (item.get("name") or item.get("playerName") or item.get("fullName") or
                            item.get("displayName") or item.get("nameFromStats"))
                if not raw_name:
                    continue

                c_name = clean_name(resolve(raw_name))
                if not is_valid_player_name(c_name):
                    continue

                raw_num = (item.get("uniform") or item.get("jersey") or item.get("playerUniform") or
                           item.get("number") or item.get("jerseyNumber"))
                c_num = clean_number(resolve(raw_num))

                raw_pos = (item.get("position") or item.get("positionShort") or item.get("pos") or
                           item.get("positionName") or item.get("player_position"))
                c_pos = normalize_position(resolve(raw_pos))

                raw_yr = (item.get("academicYear") or item.get("year") or item.get("class") or
                          item.get("academicClass") or item.get("classYear") or item.get("cl") or
                          item.get("yearShort") or item.get("academicYearShort") or item.get("academicStanding"))
                c_yr = normalize_year(resolve(raw_yr))

                if c_name:
                    info = {"name": c_name, "number": c_num, "position": c_pos, "year": c_yr}
                    roster_lookup[c_name.lower()] = info
                    if c_num != "":
                        roster_lookup[f"#{c_num}"] = info
        except Exception:
            continue

        if len(roster_lookup) >= 5:
            break

    return roster_lookup

def parse_print_roster(html: str) -> Dict[str, Dict[str, str]]:
    roster_lookup = parse_nuxt_roster_data(html)
    if len(roster_lookup) >= 5:
        return roster_lookup

    soup = BeautifulSoup(html, "html.parser")

    for staff in soup.find_all(class_=re.compile(r"staff|coaches|coach", re.I)):
        staff.decompose()
    for hdr in soup.find_all(["h2", "h3", "h4"], string=re.compile(r"coaching staff|coaches", re.I)):
        parent = hdr.find_parent(["section", "div", "table"])
        if parent:
            parent.decompose()

    for row in soup.find_all("tr"):
        cells = [c.get_text(strip=True) for c in row.find_all(["td", "th"])]
        if len(cells) < 3:
            continue

        num, pos, yr, name_cand = "", "", "", ""
        for col in cells:
            if not num and re.match(r"^\d{1,2}$", col):
                num = clean_number(col)
                continue
            if not pos and normalize_position(col):
                pos = normalize_position(col)
                continue
            if not yr and normalize_year(col):
                yr = normalize_year(col)
                continue

            c_clean = clean_name(col)
            if not name_cand and is_valid_player_name(c_clean):
                name_cand = c_clean

        if name_cand and is_valid_player_name(name_cand):
            info = {"name": name_cand, "number": num, "position": pos, "year": yr}
            roster_lookup[name_cand.lower()] = info
            if num != "":
                roster_lookup[f"#{num}"] = info

    if not roster_lookup:
        body_text = soup.get_text(separator="\n", strip=True)
        lines = [line.strip() for line in body_text.split("\n") if line.strip()]

        i = 0
        while i < len(lines):
            line = lines[i]
            if re.match(r"^\d{1,2}$", line):
                p_num = clean_number(line)
                p_name, p_pos, p_yr = "", "", ""

                j = i + 1
                limit = min(len(lines), i + 8)
                while j < limit:
                    nxt = lines[j]
                    if re.match(r"^\d{1,2}$", nxt) and j > i + 1:
                        break

                    if not p_pos and normalize_position(nxt):
                        p_pos = normalize_position(nxt)
                    elif not p_yr and normalize_year(nxt):
                        p_yr = normalize_year(nxt)
                    elif not p_name and is_valid_player_name(clean_name(nxt)):
                        p_name = clean_name(nxt)

                    j += 1

                if p_name and is_valid_player_name(p_name):
                    info = {"name": p_name, "number": p_num, "position": p_pos, "year": p_yr}
                    roster_lookup[p_name.lower()] = info
                    if p_num != "":
                        roster_lookup[f"#{p_num}"] = info
                i = j - 1
            i += 1

    return roster_lookup

def parse_nuxt_data_stats(html: str) -> List[Dict[str, Any]]:
    players = []
    patterns = [
        r'<script[^>]+id=["\']__NUXT_DATA__["\'][^>]*>(.*?)</script>',
        r"__NUXT_DATA__\s*=\s*(\[.*?\]);",
        r"window\.__NUXT__\s*=\s*(.*?);\s*",
    ]

    for pat in patterns:
        m = re.search(pat, html, re.DOTALL)
        if not m:
            continue
        try:
            data = json.loads(m.group(1))
            if not isinstance(data, list):
                continue

            def resolve(val: Any) -> str:
                if isinstance(val, int) and 0 <= val < len(data):
                    target = data[val]
                    if isinstance(target, (str, int, float)):
                        return str(target)
                return str(val) if val is not None else ""

            def find_stat(item: dict, keys: List[str]) -> str:
                for k in keys:
                    v = item.get(k)
                    if v is not None:
                        res = resolve(v).strip()
                        if res and res != "None" and res.lower() not in DISCARD_EXACT_TOKENS:
                            return res
                return ""

            for item in data:
                if not isinstance(item, dict):
                    continue
                if "opponent" in item or "winOrLoss" in item or "boxscoreUrl" in item:
                    continue
                if item.get("isAFooterStat") is True:
                    continue

                raw_name = (item.get("playerName") or item.get("nameFromStats") or
                            item.get("name") or item.get("fullName") or item.get("displayName"))
                if raw_name is None:
                    continue

                c_name = clean_name(resolve(raw_name))
                if not is_valid_player_name(c_name):
                    continue

                c_num = clean_number(resolve(
                    item.get("playerUniform") or item.get("jersey") or item.get("number") or item.get("uniform")))
                c_pos = normalize_position(resolve(item.get("position") or item.get("pos") or item.get("positionShort")))
                c_yr = normalize_year(resolve(
                    item.get("academicYear") or item.get("year") or item.get("class") or
                    item.get("academicClass") or item.get("classYear") or item.get("yearShort")
                ))

                gp = find_stat(item, ["gamesPlayed", "gp", "games", "gp_gs"])
                gs = find_stat(item, ["gamesStarted", "gs", "starts"])
                min_tot = find_stat(item, ["minutesPlayed", "minutes", "min", "totalMinutes", "mins"])
                min_avg = find_stat(item, ["minutesPerGame", "min_avg", "mpg", "minutes_per_game", "minPerGame", "avgMinutes"])

                pts = find_stat(item, ["points", "totalPoints", "pts"])
                ppg = find_stat(item, [
                    "pointsPerGame", "pts_avg", "ppg", "scoringAvg", "scoring_avg",
                    "ptsPerGame", "points_per_game", "ptsAvg", "pointsAverage"
                ])

                fg_pct = find_stat(item, ["fieldGoalsPercentage", "fg_pct", "fgPct", "fieldGoalPct", "field_goal_percentage", "fgPercentage"])
                three_pct = find_stat(item, ["threePointFieldGoalsPercentage", "three_pt_pct", "threePtPct", "threePointPercentage", "three_point_percentage", "threePct"])
                ft_pct = find_stat(item, ["freeThrowsPercentage", "ft_pct", "ftPct", "freeThrowPct", "free_throw_percentage", "ftPercentage"])

                off_reb = find_stat(item, [
                    "reboundsOffensive", "offensiveRebounds", "offReb", "rebOff", "offRebounds",
                    "oReb", "oreb", "offensive", "offenseRebounds", "offensiveReboundsTotal",
                    "off_reb", "rebounds_offensive", "off_rebounds", "offensive_rebounds"
                ])
                def_reb = find_stat(item, [
                    "reboundsDefensive", "defensiveRebounds", "defReb", "rebDef", "defRebounds",
                    "dReb", "dreb", "defensive", "defenseRebounds", "defensiveReboundsTotal",
                    "def_reb", "rebounds_defensive", "def_rebounds", "defensive_rebounds"
                ])
                tot_reb = find_stat(item, ["rebounds", "totalRebounds", "tot_reb", "reboundsTotal", "totRebounds"])
                reb_avg = find_stat(item, [
                    "reboundsPerGame", "reb_avg", "rpg", "rebPerGame", "rebounds_per_game",
                    "reboundsAvg", "rebAvg", "reboundsAverage"
                ])

                ast = find_stat(item, ["assists", "ast", "totalAssists", "assistsTotal"])
                ast_avg = find_stat(item, ["assistsPerGame", "ast_avg", "apg", "astPerGame", "assists_per_game", "assistsAvg"])

                to = find_stat(item, ["turnovers", "to", "totalTurnovers", "turnoversTotal"])
                to_avg = find_stat(item, ["turnoversPerGame", "to_avg", "topg", "toPerGame", "turnovers_per_game", "turnoversAvg"])

                stl = find_stat(item, ["steals", "stl", "totalSteals", "stealsTotal"])
                stl_avg = find_stat(item, ["stealsPerGame", "stl_avg", "spg", "stlPerGame", "steals_per_game", "stealsAvg"])

                blk = find_stat(item, ["blocks", "blk", "totalBlocks", "blocksTotal"])
                blk_avg = find_stat(item, ["blocksPerGame", "blk_avg", "bpg", "blkPerGame", "blocks_per_game", "blocksAvg"])

                try:
                    gp_val = float(gp) if gp else 0.0
                    if gp_val > 0:
                        pts_val = float(pts) if pts else 0.0
                        tot_reb_val = float(tot_reb) if tot_reb else 0.0

                        if not ppg and pts_val > 0:
                            ppg = f"{pts_val / gp_val:.1f}"
                        if not min_avg and min_tot:
                            min_avg = f"{float(min_tot) / gp_val:.1f}"
                        if not reb_avg and tot_reb_val > 0:
                            reb_avg = f"{tot_reb_val / gp_val:.1f}"
                        if not ast_avg and ast:
                            ast_avg = f"{float(ast) / gp_val:.1f}"
                        if not to_avg and to:
                            to_avg = f"{float(to) / gp_val:.1f}"
                        if not stl_avg and stl:
                            stl_avg = f"{float(stl) / gp_val:.1f}"
                        if not blk_avg and blk:
                            blk_avg = f"{float(blk) / gp_val:.1f}"
                except Exception:
                    pass

                if not any([ppg, pts, fg_pct, ft_pct, tot_reb, ast]):
                    continue

                players.append({
                    "number": c_num,
                    "name": c_name,
                    "position": c_pos,
                    "year": c_yr,
                    "gp": clean_stat_int(gp),
                    "gs": clean_stat_int(gs),
                    "min": clean_stat_int(min_tot),
                    "min_avg": clean_stat_float(min_avg),
                    "pts": clean_stat_int(pts),
                    "avg": clean_stat_float(ppg),
                    "fg_pct": clean_stat_pct(fg_pct),
                    "three_pt_pct": clean_stat_pct(three_pct),
                    "ft_pct": clean_stat_pct(ft_pct),
                    "off_reb": clean_stat_int(off_reb),
                    "def_reb": clean_stat_int(def_reb),
                    "tot_reb": clean_stat_int(tot_reb),
                    "reb_avg": clean_stat_float(reb_avg),
                    "ast": clean_stat_int(ast),
                    "ast_avg": clean_stat_float(ast_avg),
                    "to": clean_stat_int(to),
                    "to_avg": clean_stat_float(to_avg),
                    "stl": clean_stat_int(stl),
                    "stl_avg": clean_stat_float(stl_avg),
                    "blk": clean_stat_int(blk),
                    "blk_avg": clean_stat_float(blk_avg),
                })
        except Exception:
            continue

        if len(players) >= 5:
            break

    return players

def build_table_header_grid(thead: BeautifulSoup) -> Dict[int, str]:
    rows = thead.find_all("tr")
    if not rows:
        return {}

    grid: List[List[str]] = []
    for r_idx, row in enumerate(rows):
        c_idx = 0
        ths = row.find_all(["th", "td"])
        for th in ths:
            while len(grid) > r_idx and c_idx < len(grid[r_idx]) and grid[r_idx][c_idx] != "":
                c_idx += 1

            text = th.get_text(strip=True).upper()
            try:
                rowspan = int(th.get("rowspan", 1))
            except Exception:
                rowspan = 1
            try:
                colspan = int(th.get("colspan", 1))
            except Exception:
                colspan = 1

            for r in range(r_idx, r_idx + rowspan):
                while len(grid) <= r:
                    grid.append([])
                for c in range(c_idx, c_idx + colspan):
                    while len(grid[r]) <= c:
                        grid[r].append("")
                    grid[r][c] = text
            c_idx += colspan

    col_headers: Dict[int, str] = {}
    if grid:
        num_cols = max(len(r) for r in grid)
        for c in range(num_cols):
            parts = []
            for r in range(len(grid)):
                if c < len(grid[r]) and grid[r][c]:
                    val = grid[r][c]
                    if val not in parts:
                        parts.append(val)
            col_headers[c] = " ".join(parts).strip()

    return col_headers

def parse_old_style_html_table(soup: BeautifulSoup, averages_soup: Optional[BeautifulSoup] = None) -> List[Dict[str, Any]]:
    """
    Parses Sidearm Old Style jQuery UI tables:
      - Primary pass: Overall Totals tab (#individual-overall)
      - Secondary pass: Averages tab (#individual-averages) to cleanly overlay per-game rates.
    """
    players_by_key: Dict[str, Dict[str, Any]] = {}
    player_order: List[str] = []

    def _extract_from_soup(target_soup: BeautifulSoup, is_averages_pass: bool = False):
        candidate_tables = []
        target_id = "individual-averages" if is_averages_pass else "individual-overall"
        primary_section = target_soup.find(["section", "div"], id=target_id)
        if primary_section:
            candidate_tables = primary_section.find_all("table")
        if not candidate_tables:
            candidate_tables = target_soup.find_all("table")

        for table in candidate_tables:
            parent_tags = [p for p in table.parents if p.name in ["div", "section"]]
            parent_ids = " ".join(p.get("id", "") for p in parent_tags).lower()
            parent_classes = " ".join(" ".join(p.get("class", [])) for p in parent_tags).lower()

            if any(bad in parent_ids for bad in ["game-comparison", "game-by-game", "game-highs"]):
                continue
            if any(bad in parent_classes for bad in ["game-comparison", "game-by-game"]):
                continue

            caption = table.find("caption")
            if caption and any(bad in caption.get_text().lower() for bad in ["comparison", "game by game", "highs"]):
                continue

            thead = table.find("thead")
            if thead:
                th_texts = [th.get_text().strip().upper() for th in thead.find_all(["th", "td"])]
                if any(bad in th_texts for bad in ["OPPONENT", "DATE", "RESULT", "SCORE", "MAR"]):
                    continue

            tbody = table.find("tbody")
            rows = tbody.find_all("tr") if tbody else table.find_all("tr")
            if not rows:
                continue

            header_map: Dict[int, str] = {}
            if thead:
                header_map = build_table_header_grid(thead)

            for row in rows:
                if row.find("th") and not row.find("td"):
                    continue
                if "footer_row" in row.get("class", []):
                    continue

                cells = row.find_all(["td", "th"])
                if len(cells) < 4:
                    continue

                cell_texts = [c.get_text(strip=True) for c in cells]

                label_map: Dict[str, str] = {}
                for idx, cell in enumerate(cells):
                    raw_lbl = cell.get("data-label", "").strip()
                    if not raw_lbl and idx in header_map:
                        raw_lbl = header_map[idx]
                    if raw_lbl:
                        lbl_clean = re.sub(r"\s+", " ", raw_lbl).strip().upper()
                        if lbl_clean not in label_map:
                            label_map[lbl_clean] = cell.get_text(strip=True)

                raw_name = ""
                name_a = row.find("a", href=re.compile(r"roster", re.I)) or row.find("a", attrs={"data-player-id": True})
                if name_a:
                    raw_name = name_a.get_text(separator=" ", strip=True)
                else:
                    for k in ("PLAYER", "NAME", "FULL NAME", "PLAYER NAME"):
                        if k in label_map:
                            raw_name = label_map[k]
                            break
                if not raw_name and len(cell_texts) > 1:
                    raw_name = cell_texts[1]

                c_name = clean_name(raw_name)
                if not is_valid_player_name(c_name):
                    continue

                if c_name.lower() in ("team", "tm", "tm team", "team tm", "#tm team"):
                    continue

                raw_num = ""
                jersey_el = row.find(class_=re.compile(r"jersey|number", re.I)) or row.find("td", class_=re.compile(r"hide-on-medium-down", re.I))
                if jersey_el and re.match(r"^\d{1,2}$", jersey_el.get_text(strip=True)):
                    raw_num = jersey_el.get_text(strip=True)
                elif cell_texts[0].isdigit() or cell_texts[0] in ("00", "0"):
                    raw_num = cell_texts[0]
                c_num = clean_number(raw_num)

                def _clean_val(v: str) -> str:
                    if not v:
                        return ""
                    v_clean = v.strip().replace(",", "")
                    if "view bio" in v_clean.lower() or v_clean.lower() == "null":
                        return ""
                    return v_clean

                def lookup(keys: List[str]) -> str:
                    for key in keys:
                        k_upper = key.upper()
                        if k_upper in label_map:
                            val = _clean_val(label_map[k_upper])
                            if val:
                                return val
                    for key in keys:
                        k_upper = key.upper()
                        pattern = rf"\b{re.escape(k_upper)}\b"
                        for l_key, l_val in label_map.items():
                            if re.search(pattern, l_key):
                                val = _clean_val(l_val)
                                if val:
                                    return val
                    return ""

                s_gp      = lookup(["GP", "GAMES", "GP-GS", "GP/GS"])
                s_gs      = lookup(["GS", "STARTS"])
                s_min     = lookup(["TOTAL MIN", "MINUTES TOTAL", "MINUTES", "MIN"])
                s_min_avg = lookup(["MIN/G", "MIN/GAME", "MPG", "AVG MIN", "MINUTES AVG", "MIN AVG"])

                s_pts     = lookup(["TOTAL POINTS", "POINTS TOTAL", "PTS", "POINTS", "TP"])
                s_avg     = lookup(["PTS/G", "PPG", "PTS_AVG", "POINTS/G", "SCORING AVG", "AVG", "PTS/SET", "PTS/GAME"])

                s_fg      = lookup(["FG%", "FG PCT", "FIELD GOAL PCT"])
                s_3pt     = lookup(["3PT%", "3FG PCT", "3P%", "3FG%", "3PT PCT", "3P PCT"])
                s_ft      = lookup(["FT%", "FT PCT", "FTPCT", "FREE THROW PCT"])

                s_off_reb = lookup(["OFF REB", "REBOUNDS OFF", "OREB", "O-REB", "OFF", "OFFENSIVE", "OFFENSE"])
                s_def_reb = lookup(["DEF REB", "REBOUNDS DEF", "DREB", "D-REB", "DEF", "DEFENSIVE", "DEFENSE"])
                s_tot_reb = lookup(["REBOUNDS TOT", "TOTAL REBOUNDS", "TOT REB", "REBOUNDS TOTAL", "TOTAL", "TOT", "TREB", "T-REB", "REB"])
                s_reb_avg = lookup(["REB/G", "REBOUNDS AVG", "RPG", "REB_AVG", "REBOUNDS/G", "REBOUNDS PER GAME", "REB AVG", "REB/GAME"])

                s_ast     = lookup(["TOTAL AST", "ASSISTS TOTAL", "AST", "ASSISTS", "ASST", "A"])
                s_ast_avg = lookup(["AST/G", "APG", "AST_AVG", "ASSISTS/G", "AST/GAME"])

                s_to      = lookup(["TOTAL TO", "TURNOVERS TOTAL", "TO", "TURNOVERS", "T/O"])
                s_to_avg  = lookup(["TO/G", "TOPG", "TO_AVG", "TURNOVERS/G", "TO/GAME"])

                s_stl     = lookup(["TOTAL STL", "STEALS TOTAL", "STL", "STEALS", "ST"])
                s_stl_avg = lookup(["STL/G", "SPG", "STL_AVG", "STEALS/G", "STL/GAME"])

                s_blk     = lookup(["TOTAL BLK", "BLOCKS TOTAL", "BLK", "BLOCKS", "BK"])
                s_blk_avg = lookup(["BLK/G", "BPG", "BLK_AVG", "BLOCKS/G", "BLK/GAME"])

                key = c_name.lower()
                if key not in players_by_key:
                    player_order.append(key)
                    players_by_key[key] = {
                        "number": c_num,
                        "name": c_name,
                        "position": "",
                        "year": "",
                        "gp": s_gp,
                        "gs": s_gs,
                        "min": s_min,
                        "min_avg": s_min_avg,
                        "pts": s_pts,
                        "avg": s_avg,
                        "fg_pct": s_fg,
                        "three_pt_pct": s_3pt,
                        "ft_pct": s_ft,
                        "off_reb": s_off_reb,
                        "def_reb": s_def_reb,
                        "tot_reb": s_tot_reb,
                        "reb_avg": s_reb_avg,
                        "ast": s_ast,
                        "ast_avg": s_ast_avg,
                        "to": s_to,
                        "to_avg": s_to_avg,
                        "stl": s_stl,
                        "stl_avg": s_stl_avg,
                        "blk": s_blk,
                        "blk_avg": s_blk_avg,
                    }
                else:
                    p = players_by_key[key]
                    fields_to_update = [
                        ("number", c_num), ("gp", s_gp), ("gs", s_gs), ("min", s_min), ("min_avg", s_min_avg),
                        ("pts", s_pts), ("avg", s_avg), ("fg_pct", s_fg), ("three_pt_pct", s_3pt), ("ft_pct", s_ft),
                        ("off_reb", s_off_reb), ("def_reb", s_def_reb), ("tot_reb", s_tot_reb), ("reb_avg", s_reb_avg),
                        ("ast", s_ast), ("ast_avg", s_ast_avg), ("to", s_to), ("to_avg", s_to_avg),
                        ("stl", s_stl), ("stl_avg", s_stl_avg), ("blk", s_blk), ("blk_avg", s_blk_avg)
                    ]
                    for field, val in fields_to_update:
                        if is_averages_pass:
                            # Averages tab always updates per-game rates
                            if "avg" in field and val:
                                p[field] = val
                        else:
                            if (not p.get(field) or p.get(field) == "0") and val and val != "0":
                                p[field] = val

    # 1. Primary pass (Overall / Totals)
    _extract_from_soup(soup, is_averages_pass=False)

    # 2. Secondary pass (Averages Tab if provided)
    if averages_soup:
        _extract_from_soup(averages_soup, is_averages_pass=True)

    result_list = [players_by_key[k] for k in player_order if any(players_by_key[k][f] for f in ["avg", "pts", "tot_reb", "ast", "fg_pct", "gp"])]

    for p in result_list:
        try:
            gp_val = float(p.get("gp", "0"))
            if gp_val > 0:
                if not p.get("min_avg") and p.get("min"):
                    p["min_avg"] = f"{float(p['min']) / gp_val:.1f}"
                if not p.get("avg") and p.get("pts"):
                    p["avg"] = f"{float(p['pts']) / gp_val:.1f}"
                if not p.get("reb_avg") and p.get("tot_reb"):
                    p["reb_avg"] = f"{float(p['tot_reb']) / gp_val:.1f}"
                if not p.get("ast_avg") and p.get("ast"):
                    p["ast_avg"] = f"{float(p['ast']) / gp_val:.1f}"
                if not p.get("to_avg") and p.get("to"):
                    p["to_avg"] = f"{float(p['to']) / gp_val:.1f}"
                if not p.get("stl_avg") and p.get("stl"):
                    p["stl_avg"] = f"{float(p['stl']) / gp_val:.1f}"
                if not p.get("blk_avg") and p.get("blk"):
                    p["blk_avg"] = f"{float(p['blk']) / gp_val:.1f}"
        except Exception:
            pass

        try:
            off_val = int(clean_stat_int(p.get("off_reb")))
            def_val = int(clean_stat_int(p.get("def_reb")))
            tot_val = int(clean_stat_int(p.get("tot_reb")))
            gp_val = float(p.get("gp") or 0)
            avg_val = float(p.get("reb_avg") or 0)

            if tot_val == 0:
                if off_val + def_val > 0:
                    p["tot_reb"] = str(off_val + def_val)
                elif avg_val > 0 and gp_val > 0:
                    p["tot_reb"] = str(int(round(avg_val * gp_val)))
        except Exception:
            pass

        p["gp"]           = clean_stat_int(p.get("gp"))
        p["gs"]           = clean_stat_int(p.get("gs"))
        p["min"]          = clean_stat_int(p.get("min"))
        p["min_avg"]      = clean_stat_float(p.get("min_avg"))
        p["pts"]          = clean_stat_int(p.get("pts"))
        p["avg"]          = clean_stat_float(p.get("avg"))
        p["fg_pct"]       = clean_stat_pct(p.get("fg_pct"))
        p["three_pt_pct"] = clean_stat_pct(p.get("three_pt_pct"))
        p["ft_pct"]       = clean_stat_pct(p.get("ft_pct"))
        p["off_reb"]      = clean_stat_int(p.get("off_reb"))
        p["def_reb"]      = clean_stat_int(p.get("def_reb"))
        p["tot_reb"]      = clean_stat_int(p.get("tot_reb"))
        p["reb_avg"]      = clean_stat_float(p.get("reb_avg"))
        p["ast"]          = clean_stat_int(p.get("ast"))
        p["ast_avg"]      = clean_stat_float(p.get("ast_avg"))
        p["to"]           = clean_stat_int(p.get("to"))
        p["to_avg"]       = clean_stat_float(p.get("to_avg"))
        p["stl"]          = clean_stat_int(p.get("stl"))
        p["stl_avg"]      = clean_stat_float(p.get("stl_avg"))
        p["blk"]          = clean_stat_int(p.get("blk"))
        p["blk_avg"]      = clean_stat_float(p.get("blk_avg"))

    return result_list

# ── Output Helpers ────────────────────────────────────────────────────────────
def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

def read_existing_json(slug: str) -> Dict[str, Any]:
    try:
        with open(OUT_DIR / f"{slug}.json", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def _strip_volatile(d: Dict[str, Any]) -> Dict[str, Any]:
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
    }
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / RUN_STATUS_FILE).write_text(json.dumps(payload, indent=2), encoding="utf-8")
    logger.info(f"Run status written to {RUN_STATUS_FILE}: {len(teams_updated)} team(s) updated this run")

def write_team_json(slug: str, team_data: Dict[str, Any]) -> bool:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out_path = OUT_DIR / f"{slug}.json"
    existing = read_existing_json(slug)
    same_source = existing.get("source_stats_url") == team_data.get("source_stats_url")

    now = now_iso()
    team_data["last_scan"] = now

    # Compare stripped content
    if existing and same_source:
        old_clean = _strip_volatile(existing)
        new_clean = _strip_volatile(team_data)

        if old_clean == new_clean:
            # Stats did NOT change: Keep previous last_updated, update last_scan only
            team_data["last_updated"] = existing.get("last_updated") or existing.get("generated_at") or now
            team_data["generated_at"] = team_data["last_updated"]  # backwards compatibility

            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(team_data, f, indent=2)
            logger.info(f"[{team_data.get('team', slug)}] Stats unchanged — updated last_scan ({now[:16]})")
            return True

    # Stats CHANGED: Update both timestamps
    team_data["last_updated"] = now
    team_data["generated_at"] = now

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(team_data, f, indent=2)
    logger.info(f"[{team_data.get('team', slug)}] Fresh stats found! Updated last_updated ({now[:16]})")
    return True

def write_empty_non_conf(gender: str) -> None:
    slug = NON_CONF_SLUGS[gender]
    out_path = OUT_DIR / f"{slug}.json"
    existing = read_existing_json(slug)
    if existing.get("status") == "empty" and not existing.get("source_stats_url"):
        return

    now = now_iso()
    payload = {
        "team": "Non-Conf",
        "display_name": "Non-Conf",
        "slug": slug,
        "gender": gender,
        "is_non_conf": True,
        "status": "empty",
        "message": "No Non-Conf opponent loaded. Add a stats link in GitHub Actions > Run workflow.",
        "source_stats_url": "",
        "source_roster_url": "",
        "last_scan": now,
        "last_updated": now,
        "generated_at": now,
        "team_stats_status": "empty",
        "team_stats_missing": list(TEAM_STAT_KEYS),
        "team_stats": empty_team_stats(),
        "conference_team_stats_status": "empty",
        "conference_team_stats_missing": list(TEAM_STAT_KEYS),
        "conference_team_stats": empty_team_stats(),
        "players": [],
    }
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    logger.info(f"Non-Conf ({gender}) slot is empty - wrote placeholder {slug}.json")

# ── Execution Logic ───────────────────────────────────────────────────────────
async def fetch_roster(
    context: BrowserContext,
    candidates: List[str],
    label: str
) -> Tuple[Dict[str, Dict[str, str]], str]:
    best_lookup: Dict[str, Dict[str, str]] = {}
    best_url = ""

    for url in candidates:
        html = await fetch_page_html(context, url)
        if not html:
            continue
        lookup = parse_print_roster(html)
        if len(lookup) > len(best_lookup):
            best_lookup, best_url = lookup, url
        if len(lookup) >= MIN_ROSTER_ENTRIES:
            return lookup, url

    return best_lookup, best_url

async def scrape_single_team(
    context: BrowserContext,
    team_cfg: Dict[str, Any],
    gender: str,
    semaphore: asyncio.Semaphore
) -> Dict[str, Any]:
    async with semaphore:
        slug = team_cfg["slug"]
        is_non_conf = bool(team_cfg.get("is_non_conf"))
        label = f"{'Non-Conf ' if is_non_conf else ''}{team_cfg['name'] or team_cfg['stats_url']}"
        gender_label = "Women's" if gender == "women" else "Men's"
        style_desc = team_cfg.get("style", "new")
        logger.info(f"Processing {label} ({gender_label} Basketball, {style_desc} style)...")

        stats_html: Optional[str] = None
        averages_html: Optional[str] = None

        if style_desc == "old":
            (stats_html, averages_html), (roster_lookup, roster_used) = await asyncio.gather(
                fetch_old_style_dual_html(context, team_cfg["stats_url"]),
                fetch_roster(context, team_cfg["roster_candidates"], label),
            )
        else:
            stats_html, (roster_lookup, roster_used) = await asyncio.gather(
                fetch_page_html(context, team_cfg["stats_url"]),
                fetch_roster(context, team_cfg["roster_candidates"], label),
            )

        team_name = team_cfg["name"] or detect_team_name(stats_html, team_cfg["stats_url"])

        stats_players: List[Dict[str, Any]] = []
        style = "none"
        if stats_html:
            stats_players = parse_nuxt_data_stats(stats_html)
            if stats_players:
                style = "New Style (Nuxt data)"
            else:
                soup = BeautifulSoup(stats_html, "html.parser")
                avg_soup = BeautifulSoup(averages_html, "html.parser") if averages_html else None
                stats_players = parse_old_style_html_table(soup, avg_soup)
                if stats_players:
                    style = "Old Style (HTML tables)"

        found_team = parse_team_stats(stats_html) if stats_html else {}
        team_stats = build_team_stats(found_team)

        missing = [k for k in TEAM_STAT_KEYS if k not in found_team]
        if not found_team:
            ts_status = "not_found"
        elif missing:
            ts_status = "partial"
        else:
            ts_status = "ok"

        conf_found: Dict[str, str] = {}
        if style.startswith("New Style"):
            conf_html, sel_status = await fetch_conference_html(context, team_cfg["stats_url"])
            if sel_status == "selected" and conf_html:
                conf_found = parse_team_stats(conf_html)
                conf_status = classify_conference_stats(conf_found, found_team)
            else:
                conf_status = sel_status
        elif style.startswith("Old Style"):
            conf_status = "not_available_old_style"
        else:
            conf_status = "not_found"

        merged_players = []
        seen_names: set = set()

        for sp in stats_players:
            name = sp.get("name", "")
            if not name or name.lower() in seen_names or not is_valid_player_name(name):
                continue
            seen_names.add(name.lower())

            r_info = find_roster_entry(name, sp.get("number", ""), roster_lookup)

            final_name   = r_info["name"] if (r_info and r_info.get("name")) else name
            final_number = sp.get("number") or (r_info.get("number") if r_info else "")
            final_pos    = (r_info.get("position") if r_info and r_info.get("position") else sp.get("position", ""))
            final_year   = (r_info.get("year") if r_info and r_info.get("year") else sp.get("year", ""))

            merged_players.append({
                "number": final_number,
                "name": final_name,
                "position": final_pos,
                "year": final_year,
                "gp": clean_stat_int(sp.get("gp")),
                "gs": clean_stat_int(sp.get("gs")),
                "min": clean_stat_int(sp.get("min")),
                "min_avg": clean_stat_float(sp.get("min_avg")),
                "pts": clean_stat_int(sp.get("pts")),
                "avg": clean_stat_float(sp.get("avg")),
                "fg_pct": clean_stat_pct(sp.get("fg_pct")),
                "three_pt_pct": clean_stat_pct(sp.get("three_pt_pct")),
                "ft_pct": clean_stat_pct(sp.get("ft_pct")),
                "off_reb": clean_stat_int(sp.get("off_reb")),
                "def_reb": clean_stat_int(sp.get("def_reb")),
                "tot_reb": clean_stat_int(sp.get("tot_reb")),
                "reb_avg": clean_stat_float(sp.get("reb_avg")),
                "ast": clean_stat_int(sp.get("ast")),
                "ast_avg": clean_stat_float(sp.get("ast_avg")),
                "to": clean_stat_int(sp.get("to")),
                "to_avg": clean_stat_float(sp.get("to_avg")),
                "stl": clean_stat_int(sp.get("stl")),
                "stl_avg": clean_stat_float(sp.get("stl_avg")),
                "blk": clean_stat_int(sp.get("blk")),
                "blk_avg": clean_stat_float(sp.get("blk_avg")),
            })

        existing = read_existing_json(slug)
        same_source = (not is_non_conf) or existing.get("source_stats_url") == team_cfg["stats_url"]

        if ts_status == "not_found" and same_source and existing.get("team_stats") \
                and existing.get("team_stats_status") in ("ok", "partial", "kept_previous"):
            old_ts = existing["team_stats"]
            team_stats = {k: format_team_stat(k, old_ts.get(k)) for k in TEAM_STAT_KEYS}
            missing = existing.get("team_stats_missing", [])
            ts_status = "kept_previous"
            logger.warning(f"[{label}] Team stats not found - keeping previous team_stats")

        if conf_status in ("ok", "partial", "no_games"):
            conf_stats = build_team_stats(conf_found)
        else:
            conf_stats = empty_team_stats()
        conf_missing = [k for k in TEAM_STAT_KEYS if k not in conf_found]

        prev_conf = existing.get("conference_team_stats")
        if conf_status in CONF_KEEP_PREVIOUS_ON and same_source and prev_conf \
                and existing.get("conference_team_stats_status") in ("ok", "partial", "kept_previous"):
            conf_stats = {k: format_team_stat(k, prev_conf.get(k)) for k in TEAM_STAT_KEYS}
            conf_missing = existing.get("conference_team_stats_missing", [])
            logger.warning(f"[{label}] Conference stats came back '{conf_status}' - keeping previous conference_team_stats")
            conf_status = "kept_previous"

        logger.info(
            f"[{label}] {len(merged_players)} players, team stats found: "
            f"{sum(1 for v in team_stats.values() if v != '-')}/{len(TEAM_STAT_KEYS)}"
        )

        now = now_iso()
        team_data: Dict[str, Any] = {
            "team": team_name,
            "slug": slug,
            "gender": gender,
            "last_scan": now,
            "last_updated": now,
            "generated_at": now,
        }
        if is_non_conf:
            team_data.update({
                "display_name": "Non-Conf",
                "is_non_conf": True,
                "status": "ok" if merged_players else "no_data",
                "source_stats_url": team_cfg["stats_url"],
                "source_roster_url": roster_used,
                "site_style": style,
            })
            if not merged_players:
                team_data["message"] = (
                    "Could not read player stats from this link. Make sure it is the team's "
                    "basketball stats page (a Sidearm site)."
                )
        team_data["team_stats_status"] = ts_status
        team_data["team_stats_missing"] = missing
        team_data["team_stats"] = team_stats
        team_data["conference_team_stats_status"] = conf_status
        team_data["conference_team_stats_missing"] = conf_missing
        team_data["conference_team_stats"] = conf_stats
        team_data["players"] = merged_players

        if not merged_players:
            if existing.get("players") and same_source:
                logger.warning(f"[{label}] No players parsed - keeping existing {slug}.json")
                return existing
            logger.warning(f"[{label}] No players parsed for {slug}.json")

        write_team_json(slug, team_data)
        return team_data

def build_non_conf_tasks(
    context: BrowserContext,
    semaphore: asyncio.Semaphore
) -> List[Any]:
    config = load_non_conf_config()
    tasks = []

    for gender in ("men", "women"):
        slot = config[gender]
        stats_url = slot["stats_url"]

        if not stats_url:
            write_empty_non_conf(gender)
            continue

        candidates: List[str] = []
        if slot["roster_url"]:
            candidates.append(slot["roster_url"])
        candidates += [c for c in derive_roster_candidates(stats_url) if c not in candidates]

        team_cfg = {
            "name": slot["name"],
            "slug": NON_CONF_SLUGS[gender],
            "stats_url": stats_url,
            "roster_candidates": candidates,
            "is_non_conf": True,
        }
        tasks.append(scrape_single_team(context, team_cfg, gender, semaphore))

    return tasks

async def make_context(browser: BrowserContext) -> BrowserContext:
    context = await browser.new_context(
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        viewport={"width": 1280, "height": 800},
        locale="en-US"
    )
    await context.route(
        "**/*",
        lambda route: route.abort()
        if route.request.resource_type in {"image", "media", "font"}
        else route.continue_()
    )
    return context

async def run_scraper(gender_filter: str = "all", only: Optional[List[str]] = None) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    before_snapshot = snapshot_updated_times()
    semaphore = asyncio.Semaphore(CONCURRENCY_LIMIT)

    start_time = time.time()
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"]
        )
        context = await make_context(browser)

        team_groups = []
        if gender_filter in ("all", "men"):
            team_groups.append(("men", MENS_TEAMS_CONFIG))
        if gender_filter in ("all", "women"):
            team_groups.append(("women", WOMENS_TEAMS_CONFIG))

        tasks = []
        total_teams = 0
        for gender, teams in team_groups:
            for team_cfg in teams:
                if only:
                    wanted = [o.strip().lower() for o in only if o.strip()]
                    if not any(w in team_cfg["name"].lower() or w in team_cfg["slug"].lower() for w in wanted):
                        continue
                cfg = dict(team_cfg)
                cfg["roster_candidates"] = [team_cfg["roster_url"]]
                cfg["is_non_conf"] = False
                tasks.append(scrape_single_team(context, cfg, gender, semaphore))
                total_teams += 1

        if not only:
            non_conf_tasks = build_non_conf_tasks(context, semaphore)
            tasks.extend(non_conf_tasks)
            total_teams += len(non_conf_tasks)

        logger.info(f"=== Starting Scraping for {total_teams} Basketball Team(s) (Gender: {gender_filter}) -> {OUT_DIR} ===")

        results = await asyncio.gather(*tasks, return_exceptions=True)
        for t, res in zip(tasks, results):
            if isinstance(res, Exception):
                logger.error(f"A team scrape failed: {res!r}")

        await context.close()
        await browser.close()

    # Write overall status file for basketball
    write_run_status("basketball", before_snapshot)

    logger.info(f"Finished in {time.time() - start_time:.1f}s")

def main() -> None:
    parser = argparse.ArgumentParser(description="Summit League Basketball Player & Team Stats Scraper")
    parser.add_argument("--gender", choices=["all", "men", "women"], default="all", help="Filter by gender")
    parser.add_argument("--only", help="Comma-separated team names/slugs to scrape")
    args = parser.parse_args()

    asyncio.run(run_scraper(
        gender_filter=args.gender,
        only=args.only.split(",") if args.only else None
    ))

if __name__ == "__main__":
    main()
