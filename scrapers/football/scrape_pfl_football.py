#!/usr/bin/env python3
"""
scrapers/football/scrape_pfl_football.py
Pioneer Football League TEAM stats scraper (no player stats) + optional non-conference team.

Reads the "Team Stats" table on each school's Sidearm football stats page.
Old Style (server-rendered <th scope="row"> labels) and New Style (Nuxt, <td> labels)
share the same layout: a section row (<th scope="colgroup">) followed by label rows with
[Team, Opponents] values, so ONE parser handles both. Fetch path mirrors the standings
scraper: plain HTTP first (fast), Playwright only if the table is not in the static HTML.

Non-conference team (same pattern as basketball/hockey/volleyball/diamondsports):
  scrapers/football/non_conf_config.json
    {
      "football": {
        "name": "North Dakota",
        "style": "new",
        "stats_url": "https://example.com/sports/football/stats/2026"
      }
    }
  -> docs/football/non_conf_football.json   (slug = "non_conf_<key>", conference "Non-Conference")
  Missing file, or an entry with a blank name/stats_url, is skipped (nothing is written).
  Extra entries (any key) are supported; each key becomes its own non_conf_<key>.json.

Output (repo-relative, one file per team so Datalinq graphics can use one path pattern):
  docs/football/<slug>.json          e.g. docs/football/st_thomas.json
  docs/football/last_scan.json       run telemetry (same shape as basketball/schedulers)

JSON layout:
{
  "team": "St. Thomas", "slug": "st_thomas", "acronym": "UST",
  "sport": "football", "conference": "PFL", "style": "new",
  "source_stats_url": "...",
  "last_scan": "...", "last_updated": "...", "generated_at": "...",
  "team_stats_status": "ok" | "partial" | "kept_previous" | "not_found",
  "team_stats_missing": [],
  "team_stats": {
    "ppg", "opp_ppg",
    "rush_avg_att", "rush_avg_game", "rush_td",
    "pass_avg_att", "pass_avg_game", "pass_td",
    "pen_avg_game_yds", "pen_total_yds",
    "top_avg_game",
    "third_down_pct", "fourth_down_pct",
    "fumbles_lost", "sacks_yds_lost", "rz_att_scores", "rz_td"
  }
}
Value notes: "pen_total_yds" is "penalties-yards" (e.g. "81-749"); "fumbles_lost" is "fumbles-lost";
"sacks_yds_lost" is "sacks-yards"; "rz_att_scores" is "attempts-scores"; "rz_td" is "touchdowns-attempts"
exactly as the site prints them. Missing values are "-" and listed in team_stats_missing.

Safeguards (same pattern as the other scrapers):
  - Last-good-data preservation: if a team's stats are not found, the previous values are kept
    (status "kept_previous"). Not carried over if the source_stats_url changed (e.g. new
    non-conference opponent).
  - last_scan advances every run; last_updated/generated_at only move when the stats change.
  - Atomic writes (.tmp + os.replace).

CLI:
  python scrape_pfl_football.py                    # PFL teams + non-conference team(s)
  python scrape_pfl_football.py --only dayton      # names/slugs (also matches non-conf names)
  python scrape_pfl_football.py --skip-non-conf    # PFL teams only
  python scrape_pfl_football.py --non-conf-only    # non-conference team(s) only
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup
from playwright.async_api import BrowserContext, Page, async_playwright

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("pfl_football_scraper")

# ── Dynamic Path Resolution ──────────────────────────────────────────────────
SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[1] if len(SCRIPT_DIR.parents) >= 2 else SCRIPT_DIR
OUT_DIR = REPO_ROOT / "docs" / "football"
NON_CONF_CONFIG_PATH = SCRIPT_DIR / "non_conf_config.json"
RUN_STATUS_FILE = "last_scan.json"
CONCURRENCY_LIMIT = 4
MISSING = "-"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
FETCH_HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

# ── Pioneer Football League Teams (update the season in URLs each year) ───────
PFL_TEAMS: List[Dict[str, str]] = [
    {"name": "St. Thomas", "slug": "st_thomas", "acronym": "UST", "style": "new",
     "stats_url": "https://tommiesports.com/sports/football/stats/2026"},
    {"name": "Butler", "slug": "butler", "acronym": "BUT", "style": "old",
     "stats_url": "https://butlersports.com/sports/football/stats"},
    {"name": "Dayton", "slug": "dayton", "acronym": "DAY", "style": "old",
     "stats_url": "https://daytonflyers.com/sports/football/stats/2026"},
    {"name": "San Diego", "slug": "san_diego", "acronym": "SAND", "style": "old",
     "stats_url": "https://usdtoreros.com/sports/football/stats/2026"},
    {"name": "Marist", "slug": "marist", "acronym": "MARI", "style": "old",
     "stats_url": "https://goredfoxes.com/sports/football/stats"},
    {"name": "Valparaiso", "slug": "valparaiso", "acronym": "VALPO", "style": "old",
     "stats_url": "https://valpoathletics.com/sports/football/stats/2026"},
    {"name": "Presbyterian", "slug": "presbyterian", "acronym": "PC", "style": "old",
     "stats_url": "https://gobluehose.com/sports/football/stats/2026"},
    {"name": "Drake", "slug": "drake", "acronym": "DRA", "style": "old",
     "stats_url": "https://godrakebulldogs.com/sports/football/stats/2026"},
    {"name": "Davidson", "slug": "davidson", "acronym": "DC", "style": "new",
     "stats_url": "https://davidsonwildcats.com/sports/football/stats/2026"},
    {"name": "Morehead State", "slug": "morehead_state", "acronym": "MOSU", "style": "old",
     "stats_url": "https://msueagles.com/sports/football/stats/2026"},
    {"name": "Stetson", "slug": "stetson", "acronym": "STET", "style": "old",
     "stats_url": "https://gohatters.com/sports/football/stats/2026"},
]


def load_non_conf_teams() -> List[Dict[str, str]]:
    """Read non_conf_config.json (same shape as the other sports). Returns [] if the file is
    missing/invalid or every entry is blank, so the PFL run is never blocked by it."""
    if not NON_CONF_CONFIG_PATH.exists():
        logger.info(f"No {NON_CONF_CONFIG_PATH.name} found - skipping non-conference team")
        return []
    try:
        raw = json.loads(NON_CONF_CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception as e:
        logger.error(f"Could not read {NON_CONF_CONFIG_PATH.name}: {e} - skipping non-conference team")
        return []
    if not isinstance(raw, dict):
        logger.error(f"{NON_CONF_CONFIG_PATH.name} must be a JSON object - skipping non-conference team")
        return []

    teams: List[Dict[str, str]] = []
    for key, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        url = str(entry.get("stats_url") or "").strip()
        if not name or not url:
            logger.info(f"Non-conference entry '{key}' is blank - skipping")
            continue
        key_slug = re.sub(r"[^a-z0-9]+", "_", str(key).lower()).strip("_") or "football"
        teams.append({
            "name": name,
            "slug": f"non_conf_{key_slug}",
            "acronym": str(entry.get("acronym") or "NC"),
            "style": str(entry.get("style") or "unknown"),
            "conference": "Non-Conference",
            "stats_url": url,
        })
    return teams


# ── Stat Definitions ─────────────────────────────────────────────────────────
# (output key, section, row label, value column [0 = team, 1 = opponents], kind)
# kind: "raw" = value as printed, "pct" = percentage pulled out of "63-153 (41.176%)"
STAT_SPECS: List[Tuple[str, str, str, int, str]] = [
    ("ppg",              "Scoring",            "Points Per Game",        0, "raw"),
    ("opp_ppg",          "Scoring",            "Points Per Game",        1, "raw"),
    ("rush_avg_att",     "Rushing",            "Avg. Per Attempt",       0, "raw"),
    ("rush_avg_game",    "Rushing",            "Avg. Per Game",          0, "raw"),
    ("rush_td",          "Rushing",            "Touchdowns",             0, "raw"),
    ("pass_avg_att",     "Passing",            "Avg. Per Attempt",       0, "raw"),
    ("pass_avg_game",    "Passing",            "Avg. Per Game",          0, "raw"),
    ("pass_td",          "Passing",            "Touchdowns",             0, "raw"),
    ("pen_avg_game_yds", "Penalties",          "Avg. Per Game (YDS)",    0, "raw"),
    ("pen_total_yds",    "Penalties",          "Total-Yards",            0, "raw"),
    ("top_avg_game",     "Time Of Possession", "Avg. Per Game",          0, "raw"),
    ("third_down_pct",   "Miscellaneous",      "3rd Down Conversions",   0, "pct"),
    ("fourth_down_pct",  "Miscellaneous",      "4th Down Conversions",   0, "pct"),
    ("fumbles_lost",     "Miscellaneous",      "Fumbles-Lost",           0, "raw"),
    ("sacks_yds_lost",   "Miscellaneous",      "Sacks-Yards Lost",       0, "raw"),
    ("rz_att_scores",    "Miscellaneous",      "Red Zone: Attempts-Scores", 0, "raw"),
    ("rz_td",            "Miscellaneous",      "Red Zone: Touchdowns",   0, "raw"),
]
TEAM_STAT_KEYS = [s[0] for s in STAT_SPECS]


def _norm(text: Any) -> str:
    """Lowercase, 'average'->'avg', 'third'->'3rd', 'fourth'->'4th', strip non-alphanumerics.
    (Old Style aria-labels spell out 'Third/Fourth Down Conversions'; New Style uses '3rd/4th'.)"""
    t = str(text or "").lower().replace("average", "avg")
    t = t.replace("third", "3rd").replace("fourth", "4th")
    return re.sub(r"[^a-z0-9]", "", t)


# (normalized section, normalized label, column) -> list of (key, kind)
_LOOKUP: Dict[Tuple[str, str, int], List[Tuple[str, str]]] = {}
for _key, _sec, _lbl, _col, _kind in STAT_SPECS:
    _LOOKUP.setdefault((_norm(_sec), _norm(_lbl), _col), []).append((_key, _kind))

_PCT_RE = re.compile(r"\(\s*([\d.]+)\s*%\s*\)")


def clean(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text) if text is not None else "").strip()


def format_value(kind: str, raw: str) -> Optional[str]:
    raw = clean(raw).replace("\u2013", "-").replace("\u2212", "-")
    if not raw or raw in ("-", "--", "\u2014", "null", "None", "N/A"):
        return None
    if kind == "pct":
        m = _PCT_RE.search(raw)
        if m:
            return f"{float(m.group(1)):.1f}%"
        m = re.fullmatch(r"([\d.]+)\s*%", raw)
        return f"{float(m.group(1)):.1f}%" if m else None
    return raw


# ── Team Stats Table Parser (Old Style + New Style) ──────────────────────────
def _cell_label(cell: Any) -> str:
    """Old Style: <th aria-label='Points Per Game'> with PPG abbreviation spans.
    New Style: plain <td>Points Per Game</td>."""
    aria = cell.get("aria-label")
    if aria:
        return clean(aria)
    span = cell.find("span")
    return clean((span or cell).get_text(" ", strip=True))


def _parse_table(table: Any) -> Dict[str, str]:
    found: Dict[str, str] = {}
    section = ""
    for tr in table.find_all("tr"):
        cells = tr.find_all(["th", "td"])
        if not cells:
            continue
        group = tr.find("th", attrs={"scope": re.compile(r"colgroup", re.I)})
        if group or len(cells) == 1:
            section = _norm((group or cells[0]).get_text(" ", strip=True))
            continue
        if len(cells) < 2:
            continue
        label = _norm(_cell_label(cells[0]))
        values = [clean(c.get_text(" ", strip=True)) for c in cells[1:]]
        for col, raw in enumerate(values[:2]):
            for key, kind in _LOOKUP.get((section, label, col), []):
                if key in found:
                    continue
                val = format_value(kind, raw)
                if val is not None:
                    found[key] = val
    return found


def parse_team_stats(html: str) -> Dict[str, str]:
    soup = BeautifulSoup(html, "html.parser")
    best: Dict[str, str] = {}
    for table in soup.find_all("table"):
        cap = table.find("caption")
        if cap and "conference" in cap.get_text().lower():
            continue  # Overall table only
        if "pointspergame" not in _norm(table.get_text(" ")):
            continue
        found = _parse_table(table)
        if len(found) > len(best):
            best = found
        if len(best) == len(TEAM_STAT_KEYS):
            break
    return best


def build_team_stats(found: Dict[str, str]) -> Dict[str, str]:
    return {k: found.get(k, MISSING) for k in TEAM_STAT_KEYS}


# ── Fetchers ─────────────────────────────────────────────────────────────────
def fetch_static_html(url: str) -> Optional[str]:
    try:
        req = urllib.request.Request(url, headers=FETCH_HEADERS)
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except Exception as e:
        logger.debug(f"Static HTTP fetch skipped for {url}: {e}")
        return None


async def fetch_rendered_html(context: BrowserContext, url: str) -> Optional[str]:
    page: Optional[Page] = None
    wait_js = "document.body && document.body.innerText.includes('Points Per Game')"
    try:
        page = await context.new_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        try:
            await page.wait_for_function(wait_js, timeout=8000)
        except Exception:
            # New Style: try opening the "Team Stats" tab, then wait again.
            try:
                await page.get_by_role("tab", name=re.compile(r"team stats", re.I)).first.click(timeout=3000)
                await page.wait_for_function(wait_js, timeout=5000)
            except Exception:
                pass
        return await page.content()
    except Exception as e:
        logger.debug(f"Rendered fetch failed for {url}: {e}")
        return None
    finally:
        if page:
            await page.close()


# ── Output Helpers ───────────────────────────────────────────────────────────
def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_existing_json(slug: str) -> Dict[str, Any]:
    try:
        with open(OUT_DIR / f"{slug}.json", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


VOLATILE = ("generated_at", "updated_at", "last_scan", "last_updated")


def _strip_volatile(d: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in d.items() if k not in VOLATILE}


def _parse_ts(s: Any) -> Optional[datetime]:
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _atomic_write(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def write_team_json(slug: str, team_data: Dict[str, Any]) -> None:
    out_path = OUT_DIR / f"{slug}.json"
    existing = read_existing_json(slug)
    now = now_iso()
    team_data["last_scan"] = now
    if existing and _strip_volatile(existing) == _strip_volatile(team_data):
        # Stats did NOT change: keep previous last_updated, advance last_scan only.
        team_data["last_updated"] = existing.get("last_updated") or existing.get("generated_at") or now
        team_data["generated_at"] = team_data["last_updated"]
        _atomic_write(out_path, team_data)
        logger.info(f"[{team_data['team']}] Stats unchanged \u2014 updated last_scan ({now[:16]})")
        return
    team_data["last_updated"] = now
    team_data["generated_at"] = now
    _atomic_write(out_path, team_data)
    logger.info(f"[{team_data['team']}] Fresh stats found! Updated last_updated ({now[:16]})")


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


def write_run_status(before: Dict[str, str]) -> None:
    after = snapshot_updated_times()
    teams_updated = sorted(slug for slug, ts in after.items() if before.get(slug) != ts)
    stamps = [d for d in (_parse_ts(ts) for ts in after.values()) if d]
    payload = {
        "sport": "football",
        "last_scan": now_iso(),
        "last_updated": max(stamps).isoformat() if stamps else None,
        "teams_updated": teams_updated,
    }
    _atomic_write(OUT_DIR / RUN_STATUS_FILE, payload)
    logger.info(f"Run status written to {RUN_STATUS_FILE}: {len(teams_updated)} team(s) updated this run")


# ── Per-Team Scrape ──────────────────────────────────────────────────────────
async def scrape_team(context: BrowserContext, cfg: Dict[str, str], semaphore: asyncio.Semaphore) -> str:
    """Returns the final status string for the team."""
    async with semaphore:
        name, slug, url = cfg["name"], cfg["slug"], cfg["stats_url"]
        logger.info(f"Processing {name} ({cfg['style']} style)...")

        found: Dict[str, str] = {}
        # 1. Static HTTP fast path (Old Style is server-rendered)
        html = await asyncio.to_thread(fetch_static_html, url)
        if html:
            found = parse_team_stats(html)
            if found:
                logger.info(f"[{name}] Parsed {len(found)}/{len(TEAM_STAT_KEYS)} stats via static HTTP")
        # 2. Playwright fallback (New Style / JS-rendered)
        if not found:
            html = await fetch_rendered_html(context, url)
            if html:
                found = parse_team_stats(html)
                if found:
                    logger.info(f"[{name}] Parsed {len(found)}/{len(TEAM_STAT_KEYS)} stats via browser")

        team_stats = build_team_stats(found)
        missing = [k for k in TEAM_STAT_KEYS if k not in found]
        if not found:
            status = "not_found"
        elif missing:
            status = "partial"
        else:
            status = "ok"

        existing = read_existing_json(slug)
        if (status == "not_found" and existing.get("team_stats")
                and existing.get("source_stats_url") == url
                and existing.get("team_name", existing.get("team")) == name
                and existing.get("team_stats_status") in ("ok", "partial", "kept_previous")):
            old = existing["team_stats"]
            team_stats = {k: old.get(k, MISSING) for k in TEAM_STAT_KEYS}
            missing = existing.get("team_stats_missing", [])
            status = "kept_previous"
            logger.warning(f"[{name}] Team stats not found - keeping previous team_stats")
        elif status == "partial":
            logger.warning(f"[{name}] Missing stats: {', '.join(missing)}")

        now = now_iso()
        write_team_json(slug, {
            "team": name,
            "slug": slug,
            "acronym": cfg["acronym"],
            "sport": "football",
            "conference": cfg.get("conference", "PFL"),
            "style": cfg["style"],
            "source_stats_url": url,
            "last_scan": now,
            "last_updated": now,
            "generated_at": now,
            "team_stats_status": status,
            "team_stats_missing": missing,
            "team_stats": team_stats,
        })
        return status


async def run_scraper(only: Optional[List[str]] = None, skip_non_conf: bool = False,
                      non_conf_only: bool = False) -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    before = snapshot_updated_times()
    semaphore = asyncio.Semaphore(CONCURRENCY_LIMIT)
    start = time.time()

    teams: List[Dict[str, str]] = []
    if not non_conf_only:
        teams.extend(PFL_TEAMS)
    if not skip_non_conf:
        teams.extend(load_non_conf_teams())
    if only:
        wanted = [o.strip().lower() for o in only if o.strip()]
        teams = [t for t in teams
                 if any(w in t["name"].lower() or w in t["slug"] for w in wanted)]
    if not teams:
        logger.error("No teams to scrape (check --only / --non-conf-only and non_conf_config.json)")
        return 1
    logger.info(f"=== Starting Scraping for {len(teams)} Football Team(s) -> {OUT_DIR} ===")

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True, args=["--disable-blink-features=AutomationControlled"])
        context = await browser.new_context(
            user_agent=UA, viewport={"width": 1280, "height": 800}, locale="en-US")
        await context.route(
            "**/*",
            lambda route: route.abort()
            if route.request.resource_type in {"image", "media", "font"}
            else route.continue_(),
        )
        results = await asyncio.gather(
            *[scrape_team(context, t, semaphore) for t in teams], return_exceptions=True)
        await browser.close()

    good = 0
    for t, res in zip(teams, results):
        if isinstance(res, Exception):
            logger.error(f"[{t['name']}] Unexpected error: {res}")
        elif res in ("ok", "partial", "kept_previous"):
            good += 1

    write_run_status(before)
    logger.info(f"Finished in {time.time() - start:.1f}s ({good}/{len(teams)} teams with data)")
    return 0 if good else 1


def main() -> None:
    ap = argparse.ArgumentParser(description="Pioneer Football League team stats scraper")
    ap.add_argument("--only", nargs="*", help="Only scrape teams matching these names/slugs, e.g. --only dayton drake")
    ap.add_argument("--skip-non-conf", action="store_true", help="Skip the non-conference team in non_conf_config.json")
    ap.add_argument("--non-conf-only", action="store_true", help="Scrape only the non-conference team(s)")
    args = ap.parse_args()
    sys.exit(asyncio.run(run_scraper(args.only, args.skip_non_conf, args.non_conf_only)))


if __name__ == "__main__":
    main()
