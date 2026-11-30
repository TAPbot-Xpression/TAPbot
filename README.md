# TAPbot

TAPbot is the data engine powering Tommie Athletic Productions (TAP) broadcast graphics at the University of St. Thomas. It scrapes season stats, conference standings, national polls, and team schedules from official athletics sites and formats them into structured JSON feeds. A set of web dashboards publishes the data on GitHub Pages, and broadcast graphics systems (Ross XPression / Datalinq) read the JSON files directly.

> **Production Rule:** Always check the `generated_at` timestamp inside a JSON feed or verify the Hub Site's tally lights before going to air.

---

## Live Site & Feeds

**Hub Site:** [https://tapbot-xpression.github.io/TAPbot/](https://tapbot-xpression.github.io/TAPbot/)

| Page / Sport | Web Dashboard | JSON Feed Path | Scope | Scraper Script |
| :--- | :--- | :--- | :--- | :--- |
| **Hockey** | `/hockey/` | `docs/hockey/*.json` | NCHC Men (10 programs), WCHA Women (8 programs), Non-Conf slots | `scrapers/hockey/scrape_hockey.py` |
| **Basketball** | `/basketball/` | `docs/basketball/*.json` | Summit League Men & Women (8 programs each), Non-Conf slots | `scrapers/basketball/scrape_basketball.py` |
| **Volleyball** | `/volleyball/` | `docs/volleyball/*.json` | Summit League Women (8 programs), Non-Conf slot | `scrapers/volleyball/scrape_volleyball.py` |
| **Diamond Sports** | `/diamondsports/` | `docs/diamondsports/*.json` | Summit League Baseball (6 programs) & Softball (7 programs), Non-Conf slots | `scrapers/diamondsports/scrape_diamond_sports.py` |
| **Standings & Polls** | `/standings/` | `docs/standings/data.json` | Summit League, PFL, NCHC, WCHA standings; USCHO M/W national polls | `scrapers/standings/scrape_standings.py` |
| **Schedules** | `/schedulers/` | `docs/schedulers/all_schedules.json` | Upcoming 8 games for all St. Thomas varsity sports | `scrapers/schedules/scrape_schedules.py` |

*Live game scores are handled by a separate local in-game tool. See [Live Scores](#live-scores).*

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

```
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
│   └── schedules/            # scrape_schedules.py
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

## Live Scores (In-Game Tool)

`others/scores/fetch_scores.py` is a standalone utility for live in-game scoring bugs and tickers during broadcasts. It is **not** run by GitHub Actions.

- Runs locally on the production or graphics machine using Python's standard library (no extra pip packages required).
- Add NCAA game IDs to `game_ids.txt` (the number at the end of the NCAA match URL: `ncaa.com/game/<ID>`), one ID per line.
- Fetches live scores and writes `scores.json` every 2 minutes.
- Point a Ross XPression Datalinq source at `scores.json` for live in-game score bugs and ticker updates.

---

## Running Scrapers Manually

### From GitHub Actions (Recommended)
1. Go to the repository **Actions** tab.
2. Select **Nightly Scrape All** from the left workflow list.
3. Click **Run workflow** -> Select `main` -> Click **Run workflow**.

### Running Locally on a Production Machine

**Requirements:** Python 3.11+ and Git.

```bash
# Clone the repository
git clone https://github.com/TAPbot-Xpression/TAPbot.git
cd TAPbot

# Set up virtual environment
python -m venv .venv
source .venv/bin/activate       # On Windows: .venv\Scripts\activate

# Install dependencies and headless Chromium
pip install playwright beautifulsoup4 requests lxml openpyxl==3.1.5
playwright install chromium
```

**Run individual sport scrapers:**
```bash
# Basketball
python scrapers/basketball/scrape_basketball.py

# Hockey (with debug mode enabled to capture screenshots on parse issues)
python scrapers/hockey/scrape_hockey.py --only "St. Thomas,Denver" --debug

# Volleyball
python scrapers/volleyball/scrape_volleyball.py --only "South Dakota" --debug

# Diamond Sports
python scrapers/diamondsports/scrape_diamond_sports.py --sport softball --school omaha

# Standings & Schedules
python scrapers/standings/scrape_standings.py
python scrapers/schedules/scrape_schedules.py
```

### Debug Mode
Add `--debug` when running the hockey or volleyball scrapers locally. If a team's scrape returns empty or incomplete data, it saves the raw page HTML and a screenshot to `debug/`. This is the fastest way to inspect layout changes when an opponent website updates their markup.

### Local Dashboard Preview
To preview dashboards and JSON feeds locally before pushing to GitHub:
```bash
python -m http.server 8000 --directory docs
```
Open [http://localhost:8000](http://localhost:8000) in your browser.

---

## Production Rules & Best Practices

1. **Verify Timestamps First:** Check the Hub Site or the `generated_at` tag inside each JSON feed at least 60 minutes before broadcast call time.
2. **Do Not Overwrite Live Feeds on `main` Manually:** Use GitHub Actions manual dispatch or commit through the scrapers to ensure schema validation remains intact.
3. **Opponent Site Redesigns:** If an opponent changes their athletic website layout mid-season, run that sport's scraper locally with `--debug` to inspect the generated snapshot and update parser selectors.

---

*Tommie Athletic Productions (TAP) • University of St. Thomas Athletics*
