# **TAPbot** 
(Tommie Athletic Productions Broadcast Operations Tool)

TAPbot is the data engine powering Tommie Athletic Productions (TAP) broadcast graphics at the University of St. Thomas. It scrapes season stats, conference standings, national polls, and team schedules from official athletics sites and formats them into structured JSON feeds. A set of web dashboards publishes the data on GitHub Pages, and broadcast graphics systems (Ross XPression / Datalinq) read the JSON files directly.

> **In Development:** Scrapers and dashboards for **Football** (Pioneer Football League) and **Soccer** (Summit League Men's & Women's) are currently in active development.

---

## Live Site & Feeds

**Hub Site:** [https://tapbot-xpression.github.io/TAPbot/](https://tapbot-xpression.github.io/TAPbot/)

| Sport / Dashboard | Coverage | JSON Feed | Scraper Script |
| :--- | :--- | :--- | :--- |
| [**Hockey**](https://tapbot-xpression.github.io/TAPbot/hockey/) | NCHC Men (10), WCHA Women (8) + Non-Conf | `docs/hockey/*.json` | `scrapers/hockey/scrape_hockey.py` |
| [**Basketball**](https://tapbot-xpression.github.io/TAPbot/basketball/) | Summit League M & W (8 each) + Non-Conf | `docs/basketball/*.json` | `scrapers/basketball/scrape_basketball.py` |
| [**Volleyball**](https://tapbot-xpression.github.io/TAPbot/volleyball/) | Summit League Women (8) + Non-Conf | `docs/volleyball/*.json` | `scrapers/volleyball/scrape_volleyball.py` |
| [**Diamond Sports**](https://tapbot-xpression.github.io/TAPbot/diamondsports/) | Summit Baseball (6) & Softball (7) + Non-Conf | `docs/diamondsports/*.json` | `scrapers/diamondsports/scrape_diamond_sports.py` |
| [**Standings & Polls**](https://tapbot-xpression.github.io/TAPbot/standings/) | Summit, PFL, NCHC, WCHA + USCHO Polls | `docs/standings/data.json` | `scrapers/standings/scrape_standings.py` |
| [**Schedules**](https://tapbot-xpression.github.io/TAPbot/schedulers/) | Upcoming 8 games for all varsity sports | `docs/schedulers/all_schedules.json` | `scrapers/schedules/scrape_schedules.py` |

---

### Hub Site Tally Lights

The main dashboard uses tally lights to confirm data freshness at a glance before production:

| Light | Meaning | Status / Action |
| :---: | :--- | :--- |
| 🟢 | **Fresh** | In season; data was scraped within the last 24 hours. Good to go to air. |
| 🟡 | **Stale** | In season, but data is more than 24 hours old. Check scrapers or trigger a manual run. |
| ⚪ | **Off-Season** | Program is currently out of season (shown even if scrapers ran recently). |
| 🔴 | **Missing** | Feed file is missing or failed to generate. Check GitHub Actions logs. |

---

## How It Works

```text
Athletics Websites → Playwright Scrapers (Python) → docs/<sport>/*.json → GitHub Pages → XPression Datalinq & Dashboards
```

1. **Nightly Orchestration:** `.github/workflows/nightly.yml` runs every morning at **03:07 AM CST** (04:07 AM CDT / 09:07 UTC) or on-demand via manual trigger.
2. **Sequential & Fault-Tolerant Execution:** Scrapers run in sequence under an isolated environment. If one opponent website has an outage or layout change, that step fails gracefully and the remaining sports finish uninterrupted.
3. **Fail-Safe Data Preservation:** If a scraper fails or returns empty data, the previous valid JSON is kept in place so XPression graphics and web dashboards never experience a 404 or blank graphic.
4. **Single Atomic Commit:** If data changed, all updated JSON feeds are committed to `main` in one batch, and `.github/workflows/deploy.yml` publishes the updated `docs/` folder to GitHub Pages.

---

## Repo Layout

```text
TAPbot/
├── .github/
│   └── workflows/
│       ├── nightly.yml       # Nightly scrape orchestrator (Cron: 09:07 UTC / ~3:00 AM CT)
│       └── deploy.yml        # Shared GitHub Pages build & deployment workflow
├── scrapers/                 # Core Python scrapers per sport
│   ├── basketball/           # scrape_basketball.py, non_conf_config.json
│   ├── hockey/               # scrape_hockey.py, non_conf_config.json
│   ├── volleyball/           # scrape_volleyball.py, non_conf_config.json
│   ├── diamondsports/        # scrape_diamond_sports.py, non_conf_config.json
│   ├── standings/            # scrape_standings.py
│   ├── schedules/            # scrape_schedules.py
│   ├── football/             # (In development)
│   └── soccer/               # (In development)
├── others/                   # Supporting production tools
│   ├── schedulers/           # Schedule utilities and campus config files
│   └── scores/               # fetch_scores.py, game_ids.txt (local in-game tool)
├── docs/                     # Static site root served by GitHub Pages
│   ├── index.html            # Hub Site dashboard with tally lights
│   └── <sport>/              # Dashboard HTML + generated JSON data feeds
└── README.md
```

---

## Non-Conference Opponent Setup

When St. Thomas hosts a non-conference opponent, configure their athletic site details prior to game day. The bot will scrape their Sidearm stats and roster during the next run:

1. Locate the config in `scrapers/<sport>/non_conf_config.json`.
2. Update the target school name, URLs, and parser style:
   - **Hockey:** `new`, `old`, or `asu`
   - **Volleyball:** `new` or `old`
   - **Diamond Sports:** `new`, `old`, or `ndsu`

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

*Note: Leaving `stats_url` blank writes an empty placeholder feed, preventing 404 errors on production dashboards.*

---

## Running Locally on a Production Machine (Live Scores)

`others/scores/fetch_scores.py` is a standalone in-game utility for live scoring bugs and tickers during broadcasts. It is **not** run by GitHub Actions and runs locally on the broadcast graphics machine.

### Requirements & Setup
- Python 3.10+ (Standard Library only — no external pip dependencies required).
- Add NCAA game IDs to `others/scores/game_ids.txt` (the number at the end of the NCAA match URL: `ncaa.com/game/<ID>`), one ID per line.

### Running the Live Score Fetcher
```bash
# Navigate to the scores directory
cd others/scores

# Run the live score fetcher
python fetch_scores.py
```

- Fetches live scores and writes `scores.json` every 2 minutes.
- Point your Ross XPression Datalinq source at `others/scores/scores.json` for live in-game score bugs and ticker updates.

---

## Production Rules & Best Practices

1. **Verify Timestamps First:** Check the Hub Site or the `generated_at` tag inside each JSON feed at least 60 minutes before broadcast call time.
2. **Do Not Overwrite Live Feeds on `main` Manually:** Use GitHub Actions manual dispatch or commit through the scrapers to ensure schema validation remains intact.
3. **Opponent Site Redesigns:** If an opponent changes their athletic website layout mid-season, run that sport's scraper locally with `--debug` to inspect the generated snapshot and update parser selectors.

---

*Tommie Athletic Productions (TAP) • University of St. Thomas Athletics*
