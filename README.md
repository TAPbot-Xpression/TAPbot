# TAPbot
(Tommie Athletic Productions Broadcast Operations Tool)

> ### 📢 Conference Change Coming in July
> St. Thomas moves to the **Missouri Valley Conference (MVC)** in July. Starting then, **all scrapers will be updated to pull Missouri Valley Conference teams.** Until the move, the coverage listed below reflects St. Thomas' current conferences.

TAPbot is the data engine powering Tommie Athletic Productions (TAP) broadcast graphics at the University of St. Thomas. It scrapes season stats, conference standings, national polls, team schedules and final scores from official athletics sites and formats them into structured JSON feeds. A set of web dashboards publishes the data on GitHub Pages, and broadcast graphics systems (Ross XPression / Datalinq) read the JSON files directly.

> **In Development:** The **Soccer** scraper and dashboard are still in development. Neither will be used publicly until next season.

| Sport / Dashboard | Coverage | JSON Feed | Scraper Script |
|---|---|---|---|
| **Hockey** | NCHC Men (10), WCHA Women (8) + Non-Conf, with game logs | `docs/hockey/*.json` | `scrapers/hockey/scrape_hockey.py` |
| **Basketball** | Summit League M & W (8 each) + Non-Conf, with game logs | `docs/basketball/*.json` | `scrapers/basketball/scrape_basketball.py` |
| **Volleyball** | Summit League Women (8) + Non-Conf | `docs/volleyball/*.json` | `scrapers/volleyball/scrape_volleyball.py` |
| **Diamond Sports** | Summit Baseball (6) & Softball (7) + Non-Conf | `docs/diamondsports/*.json` | `scrapers/diamondsports/scrape_diamond_sports.py` |
| **Football** | Pioneer Football League (11) + Non-Conf, team stats | `docs/football/*.json` | `scrapers/football/scrape_pfl_football.py` |
| **Soccer** *(in development)* | Missouri Valley Conference Men (8) & Women (11) + Non-Conf. Not public until next season | `docs/soccer/*.json` | `scrapers/soccer/scrape_soccer.py` |
| **Standings & Polls** | Summit (all sports incl. soccer), PFL, NCHC, WCHA + USCHO Polls | `docs/standings/data.json` | `scrapers/standings/scrape_standings.py` |
| **Schedules & Scores** | Upcoming games and final scores for all 10 varsity sports, for St. Thomas **and** its next home opponent | `docs/schedulers/all_schedules.json`, `docs/schedulers/all_scores.json` | `scrapers/schedules/scrape_schedules.py` |

---

## Hub Site Tally Lights

The main dashboard uses tally lights to confirm data freshness at a glance before production:

| Light | Meaning | Status / Action |
|---|---|---|
| 🟢 **Fresh** | In season; data was scraped within the last 24 hours. | Good to go to air. |
| 🟡 **Stale** | In season, but data is more than 24 hours old. | Check scrapers or trigger a manual run. |
| ⚪ **Off-Season** | Program is currently out of season (shown even if scrapers ran recently). | No action needed. |
| 🔴 **Missing** | Feed file is missing or failed to generate. | Check GitHub Actions logs. |

Every sport folder also contains a `last_scan.json` health file (sport, `last_scan`, `last_updated`, `teams_updated`) that the Hub reads for its status cards.

---

## How It Works

```text
Athletics Websites / NCAA API → Python Scrapers (Playwright + stdlib) → docs/<sport>/*.json → GitHub Pages → XPression Datalinq & Dashboards
```

1. **Nightly Orchestration:** `.github/workflows/nightly.yml` runs every morning at **03:07 AM CST** (04:07 AM CDT / 09:07 UTC) or on-demand via manual trigger. It runs, in order: Football → Volleyball → Hockey → Basketball → Diamond Sports → Standings & Polls → Schedules & Results.
2. **Sequential & Fault-Tolerant Execution:** Each scraper step uses `continue-on-error` and its own timeout. If one opponent website has an outage or layout change, that step fails gracefully and the remaining sports finish uninterrupted. The run is marked failed at the end so you can see which scraper broke.
3. **Fail-Safe Data Preservation:** If a scraper fails or returns empty data, the previous valid JSON is kept in place (`kept_previous` status) so XPression graphics and web dashboards never experience a 404 or blank graphic.
4. **Single Atomic Commit:** If data changed, all updated JSON feeds are committed to `main` in one batch (up to 5 rebase/push retries), and `.github/workflows/deploy.yml` publishes the updated `docs/` folder to GitHub Pages.
5. **Dual Timestamps:** Every feed carries `last_scan` (the last time a scraper ran successfully) and `last_updated` (the last time the data actually changed). `generated_at` / `updated_at` remain as legacy aliases so older dashboards keep working. Unchanged data only advances `last_scan`, which avoids pointless commits and deploys.

> **Soccer is in development and is not part of the nightly run.** It has its own workflow (`soccer.yml`) for testing. Run it manually or push a change under `scrapers/soccer/`.

---

## GitHub Actions Workflows

Besides the nightly orchestrator, every sport has its own workflow so you can refresh a single feed without running everything. All of them commit only their own `docs/<sport>/` folder, retry the push with a rebase if another workflow pushed first, and then call the shared `deploy.yml`.

| Workflow | Triggers | Manual inputs |
|---|---|---|
| `nightly.yml` | Daily cron (09:07 UTC), manual | — |
| `hockey.yml` | Manual, push to `scrapers/hockey/**` | `only_teams`, `enable_debug` |
| `basketball.yml` | Manual, push to `scrapers/basketball/**` | `gender` (all/men/women), `only_teams` |
| `volleyball.yml` | Manual, push to `scrapers/volleyball/**` | — |
| `diamondsports.yml` | Manual, push to `scrapers/diamondsports/**` | `sport` (all/baseball/softball), `school`, `year` |
| `pfl_football_stats.yml` | Manual only | `teams` (space-separated names/slugs) |
| `soccer.yml` *(in development)* | Manual, push to `scrapers/soccer/**` | `only_teams`, `enable_debug` |
| `standings.yml` | Cron 14:00, 17:00 and 21:00 UTC (9 AM / 12 PM / 4 PM CDT), manual, push to `scrapers/standings/**` | — |
| `schedule_scrapers.yml` | Manual, push to `scrapers/schedules/**` | — |
| `deploy.yml` | Called by the workflows above, manual, push to `docs/**` | — |

**Tip:** committing a change to a sport's `non_conf_config.json` triggers that sport's workflow automatically, so a new non-conference opponent shows up within minutes instead of waiting for the next nightly run.

---

## Repo Layout

```text
TAPbot/
├── .github/
│   └── workflows/
│       ├── nightly.yml              # Nightly scrape orchestrator (Cron: 09:07 UTC / ~3:00 AM CT)
│       ├── deploy.yml               # Shared GitHub Pages build & deployment workflow
│       ├── hockey.yml               # Per-sport scrape + commit + deploy
│       ├── basketball.yml
│       ├── volleyball.yml
│       ├── diamondsports.yml
│       ├── pfl_football_stats.yml
│       ├── soccer.yml
│       ├── standings.yml            # Also runs 3x daily on its own cron
│       └── schedule_scrapers.yml
├── scrapers/                        # Core Python scrapers per sport
│   ├── basketball/                  # scrape_basketball.py, game_logs.py, non_conf_config.json, requirements.txt
│   ├── hockey/                      # scrape_hockey.py, game_logs.py, non_conf_config.json, requirements.txt
│   ├── volleyball/                  # scrape_volleyball.py, non_conf_config.json, requirements.txt
│   ├── diamondsports/               # scrape_diamond_sports.py, non_conf_config.json, requirements.txt
│   ├── football/                    # scrape_pfl_football.py, non_conf_config.json, requirements.txt
│   ├── soccer/                      # (In development) scrape_soccer.py, non_conf_config.json, requirements.txt
│   ├── standings/                   # scrape_standings.py, requirements.txt
│   └── schedules/                   # scrape_schedules.py (standard library only)
├── others/                          # Supporting production tools
│   └── scores/                      # fetch_scores.py, game_ids.txt (local in-game tool)
├── docs/                            # Static site root served by GitHub Pages
│   ├── index.html                   # Hub Site dashboard with tally lights
│   ├── favicon.png
│   ├── hockey/ basketball/          # index.html + summary.html + team JSON + last_scan.json
│   ├── volleyball/ soccer/ football/# index.html + team JSON + last_scan.json (soccer: in development)
│   ├── diamondsports/               # index.html + team JSON + roster .xlsx exports + last_scan.json
│   ├── standings/                   # index.html + data.json
│   └── schedulers/                  # index.html + all_schedules.json + all_scores.json + last_scan.json
└── README.md
```

---

## Game Logs (Hockey & Basketball)

To keep runs fast, game-by-game logs are only built for **two teams per gender** on each run:

1. **St. Thomas**
2. **St. Thomas' next home opponent**, read from `docs/schedulers/all_schedules.json` and re-evaluated on every run (back-to-back home series roll over automatically).

Each of those team JSON files gets `game_log_role`, `games_status` and a `games` array with team and opponent stats for every completed game. `games_status` is one of `ok`, `partial`, `not_found`, `layout_changed`, `unsupported_style` or `kept_previous`.

- The resolved targets are recorded in `last_scan.json` under `game_log_targets`.
- If the next home opponent is neither a conference team nor the Non-Conf slot, the scraper logs a warning. Update that sport's `non_conf_config.json` to fix it.
- Arizona State (`asu` style) game logs are not supported yet and report `unsupported_style`.

---

## Schedules & Scores

`scrapers/schedules/scrape_schedules.py` uses only the Python standard library and the public NCAA API. For each of the 10 varsity sports it writes:

- `docs/schedulers/all_schedules.json`: all upcoming games from today forward for St. Thomas and for its **next home opponent**.
- `docs/schedulers/all_scores.json`: completed games with final scores for both teams.
- `docs/schedulers/last_scan.json`: run telemetry.

Opponent names carry XPression rank markup (e.g. `{SUP}10{}Western Michigan`). Off-season sports are skipped automatically, finished seasons keep their last known scores, and a failed fetch never overwrites good data.

To force a specific opponent for a sport, add `sport_key=Opponent Name` lines to `scrapers/schedules/config_all.txt` (falls back to `config.txt`). Valid keys are `football`, `volleyball`, `mens_soccer`, `womens_soccer`, `mens_hockey`, `womens_hockey`, `mens_basketball`, `womens_basketball`, `baseball` and `softball`.

---

## Non-Conference Opponent Setup

When St. Thomas hosts a non-conference opponent, configure their athletic site details prior to game day. The bot will scrape their Sidearm stats and roster during the next run:

1. Locate the config in `scrapers/<sport>/non_conf_config.json`.
2. Update the target school name, URLs, and parser style:
   - **Hockey:** `new`, `old`, or `asu`
   - **Volleyball:** `new` or `old`
   - **Diamond Sports:** `new`, `old`, or `ndsu`
   - **Football:** `new` or `old` (stats URL only, no roster URL)
3. Commit the change. The matching sport workflow runs automatically (see [GitHub Actions Workflows](#github-actions-workflows)).

**Example (`scrapers/volleyball/non_conf_config.json`):**
```json
{
  "wvball": {
    "name": "Drake",
    "style": "new",
    "stats_url": "https://godrakebulldogs.com/sports/womens-volleyball/stats/2026",
    "roster_url": "https://godrakebulldogs.com/sports/womens-volleyball/roster?print=true"
  }
}
```

*Note: Leaving `stats_url` blank writes an empty placeholder feed, preventing 404 errors on production dashboards. Football skips blank entries.*

---

## Running Scrapers Locally

Each scraper installs from its own `requirements.txt` and uses Playwright (`playwright install --with-deps chromium`). The exceptions are `scrape_schedules.py` and `fetch_scores.py`, which need nothing beyond Python.

| Scraper | Useful flags |
|---|---|
| `scrape_hockey.py` | `--only "St. Thomas,Denver"`, `--debug` |
| `scrape_soccer.py` *(in development)* | `--gender all\|men\|women`, `--only "St. Thomas,Drake"`, `--debug` |
| `scrape_basketball.py` | `--gender all\|men\|women`, `--only "St. Thomas,Omaha"` |
| `scrape_diamond_sports.py` | `--sport baseball\|softball`, `--school omaha`, `--year 2026` |
| `scrape_pfl_football.py` | `--only dayton drake`, `--skip-non-conf`, `--non-conf-only` |
| `scrape_standings.py` | `--out <path>`, `--force-write` |
| `scrape_schedules.py` | `--season 2026`, `--games N`, `--no-past`, `--scan`, `--dump` |

Run `python scrapers/<sport>/<script>.py --help` for the full list.

---

## Running Locally on a Production Machine (Live Scores)

`others/scores/fetch_scores.py` is a standalone in-game utility for live scoring bugs and tickers during broadcasts. It is **not** run by GitHub Actions and runs locally on the broadcast graphics machine. It polls the public NCAA API (`ncaa-api.henrygd.me`, limit about 3 requests/sec).

### Requirements & Setup
- Python 3.10+ (Standard Library only; no external pip dependencies required).
- On Windows, run `pip install tzdata` so pre-game start times stay correct during daylight saving. Without it the script falls back to fixed Central Standard Time and prints a warning.
- Add NCAA game IDs to `others/scores/game_ids.txt` (the number at the end of the NCAA match URL: `ncaa.com/game/<ID>`), one ID per line. Lines starting with `#` are ignored.

### Running the Live Score Fetcher
```bash
# Navigate to the scores directory
cd others/scores

# Run the live score fetcher
python fetch_scores.py
```

- Fetches live scores and writes `scores.json` every 2 minutes. Stop it with `Ctrl+C`.
- Output is `{ "updated_at": ..., "games": [ { "game_id", "status" (pre/live/final), "period", "time_remaining", "teams": [ { "name", "home", "score" } ] } ] }`.
- Before a game starts, `time_remaining` shows the start time in Central (e.g. `7:00 PM`).
- Ranked teams are prefixed with XPression superscript markup (e.g. `{SUP}14{}Tennessee`). Team names are normalized through the `TEAM_NAMES` map at the top of the script, so add a line there if a name shows up wrong.
- If a game fails to load, its last good data is kept and an `error` field is added. The file is written atomically, so XPression never reads a half-written file.
- To save `scores.json` somewhere else, change `OUTPUT_FILE` near the top of the script.
- Point your Ross XPression Datalinq source at `others/scores/scores.json` for live in-game score bugs and ticker updates.

---

## Production Rules & Best Practices

1. **Verify Timestamps First:** Check the Hub Site or the `last_scan` / `last_updated` tags inside each JSON feed at least 60 minutes before broadcast call time. A recent `last_scan` with an older `last_updated` is normal and means the source site had no new data.
2. **Do Not Overwrite Live Feeds on `main` Manually:** Use GitHub Actions manual dispatch or commit through the scrapers to ensure schema validation remains intact.
3. **Opponent Site Redesigns:** If an opponent changes their athletic website layout mid-season, run that sport's scraper locally with `--debug` (hockey and soccer) to inspect the generated snapshot and update parser selectors. For the other sports, rerun with `--only` on the affected team and check the log.
4. **Check Feed Status Fields:** Football `team_stats_status` and hockey `games_status` tell you whether a feed is fresh (`ok`), incomplete (`partial`) or carried over from the last good run (`kept_previous`).
5. **Update Season URLs Each Year:** Stats URLs contain the season (e.g. `/stats/2026`). Update them in each scraper's config at the start of every season. The PFL team list is in `scrape_pfl_football.py`.

---

*Tommie Athletic Productions (TAP) • University of St. Thomas Athletics*
