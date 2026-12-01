# Agent Handoff

Checked against the tree on 2026-12-01. Main was `28636b7` (batch 310). If you are about to build something, trust this file, `CLAUDE.md`, and the top of `docs/PROJECT_STATUS.md`. Trust `docs/DECISIONS.md` and the rest of `PROJECT_STATUS.md` for why an old change happened. Do not treat early "Phase 2 / do not build search" lines as the current task list; they are preserved lower in `PROJECT_STATUS.md` and marked superseded.

## What ships

Tickerlens is a single shared-passcode research app for US public companies (US-GAAP facts from SEC EDGAR).

A visitor can search, open a company overview (quote, description, KPIs, valuation signal, rules-based Invest / Swing / Watch / Avoid briefing, collapsible DCF sensitivity), slice quarters and years, compare two periods or two companies, download CSV and ZIP files, pin a watchlist with notes and tags, open an earnings calendar, and read per-company headlines. The phone layout is a PWA with a Home / Search / Calendar tab bar.

There is no per-user account system, no payment code, and no LLM SDK. `services/ai_analysis.py` is deterministic Python. `services/valuation.py` is a separate rules model (`peg`, `sales`, `book`, `ffo`, or `unavailable`). `services/dcf.py` is the 5-year FCF sensitivity grid.

## Stack

Python 3.12, FastAPI, Jinja2, HTMX, Alpine.js, Tailwind and Plotly from CDNs, SQLite, SQLAlchemy 2, Alembic, httpx, yfinance, Pydantic v2. Local installs use uv. The Railway image uses `requirements.txt` and `entrypoint.sh`.

Not in `pyproject.toml` or `requirements.txt`: a Postgres driver, APScheduler, the Anthropic SDK, WeasyPrint, a Finnhub client. Calendar dates come from yfinance (`data/calendar.py`). Headlines come from the Google News RSS feed (`services/news.py`). Sector labels come from SIC ranges (`data/sic.py`).

## Run and test

```bash
cp .env.example .env   # set EDGAR_USER_AGENT; leave TICKERLENS_PASSCODE unset for an open local site
uv sync
uv run uvicorn tickerlens.main:app --reload   # port 8000
uv run pytest
```

The committed `tickerlens.db` is the local database (303 companies and 2,559 quarterly rows on 2026-12-01). Its `alembic_version` is `8b2d4f6a1c93`, while the columns from head revision `04ce7a6b3d14` are already present. `alembic upgrade head` on that file fails with a duplicate column. App startup calls `create_tables()` and `ensure_schema()` (`models/database.py`), which ALTER in any missing nullable model columns. Use `alembic upgrade head` only on an empty database, then start the app so `ensure_schema()` can add columns that have no revision. `alembic stamp head` is the alignment for this seed, because those four guidance columns already exist.

`tests/` has 2,651 `def test_` functions and no parametrize marks. This docs pass did not run the suite.

## Deploy and passcode

`Dockerfile` is the Railway image (Python 3.12, baked-in `tickerlens.db`, port 8123). No `railway.toml` is in the repo.

`entrypoint.sh` copies `/app/tickerlens.db` to `/data/tickerlens.db` only when the volume file is missing, then sets `DATABASE_URL=sqlite:////data/tickerlens.db`. A redeploy does not replace an existing volume database.

`TICKERLENS_PASSCODE` turns on `auth.py`. Exempt paths: `/login`, `/logout`, `/healthz`, `/static/*`, `/favicon.ico`. Success sets cookie `tickerlens_auth` for 30 days, or the client sends `Authorization: Bearer` and the passcode. Unset, the gate is off and startup logs a warning. No brute-force throttle and no login CSRF token, on purpose.

Env var names: `EDGAR_USER_AGENT` (required), `EDGAR_CACHE_DIR`, `DATABASE_URL`, `TICKERLENS_PASSCODE`, `PORT`. Never write the values into the repo.

## Routes

Registered in `main.py` from `routes/company.py` and `auth.py`.

- `GET /` home
- `GET|POST /login`, `GET /logout`, `GET /healthz` (JSON)
- `GET /calendar` (`filter=all|watchlist`)
- `GET /api/search?q=` (JSON, max 8 suggestions)
- `GET /company/{ticker}` overview
- `POST /company/{ticker}/refresh`
- `GET /company/{ticker}/detail` and `GET /company/{ticker}/detail/data` (HTMX partial)
- `GET /company/{ticker}/detail/download` CSV
- `GET /company/{ticker}/compare` and `GET /company/{ticker}/compare/download`
- `GET /company/{ticker}/vs/{other}`
- `GET /company/{ticker}/tearsheet` (prints `As of` the current UTC timestamp)
- `GET /company/{ticker}/news` (HTML fragment; the overview page loads it with HTMX)
- `GET /company/{ticker}/download/history.zip|range.zip|year.zip`
- `POST /company/{ticker}/watch|watch/remove|watch/note|watch/tags`
- `POST /watchlist/refresh`

`main.py` also 301-redirects retired tickers (`MMC` → `MRSH`) on GET/HEAD, and renders `404.html` for unknown URLs. `/static` is mounted. The mobile tab bar in `templates/base.html` links Home, Search, and Calendar.

## Where the code lives

| Path | Role |
|---|---|
| `data/edgar.py` | SEC JSON client. User-Agent required. Disk cache keyed by URL hash under `.edgar_cache/`. Default gap between uncached calls is 0.1s. |
| `data/xbrl.py` | Concept mapping and quarterly extraction, including finance-SIC revenue handling and FCF suppression for SIC 6000–6999. |
| `data/filing_xbrl.py` | Inline-XBRL facts for filings missing from the companyfacts feed, merged back into the same extractor. |
| `data/filings.py` | Risk factors, press-release highlights, management guidance, transcript excerpts. |
| `data/sic.py` | SIC code to a short sector label. |
| `data/wikipedia.py` | Company description. |
| `data/yahoo.py` | Price and market cap via yfinance. |
| `data/calendar.py` | Earnings dates via yfinance. |
| `data/proxy_env.py` | Strips bracketed IPv6 literals out of proxy env vars at import. |
| `services/financials.py` | Fetch, upsert, enrich, overview, detail, compare, watchlist, ZIP inputs. |
| `services/search.py` | Ranked suggestions from SEC `company_tickers.json`, plus same-CIK sibling tickers. |
| `services/peers.py` | Curated peer lists, with a SIC fallback. |
| `services/ir_download.py` | Earnings-filing and exhibit discovery for the download CLI and for highlights. |
| `models/` | `companies`, `quarterly_financials`, `watchlist`, `valuation_history`. CIK is the company primary key. |
| `alembic/versions/` | Nine revisions. Head: `04ce7a6b3d14` (guidance and transcript columns). |

XBRL periods are joined on the fact's period end, not on `fy`/`fp` alone. Cash-flow YTD figures are un-cumulated in `data/xbrl.py`, and Q4 dollar amounts can be derived from FY minus 9M. The long ticker-by-ticker record of extractor fixes is the batch log, not this file.

## What's next

Nothing after batch 310 (2026-11-24) names a new feature. The open items that are still visible in the code:

1. The Railway volume database is seed-once (`entrypoint.sh`).
2. PRD §4.5 alerts have no sender. The revenue-breakdown card (PRD §4.1 #5) was deferred on 2026-07-10 and still has no segment parser. An Anthropic call (PRD §5.3) is not implemented.
3. Capacitor is a manifest plus `package.json` only. The shipped phone UI is the PWA.

Commercialization, a marketing tagline, a domain, and a trademark filing are unrecorded in the code. Hosting is Railway.

## Guardrails

- Follow `docs/PRD_Tickerlens.md`. If a request conflicts with it, say so before coding.
- CIK stays the join key.
- Do not commit `.env`, `.edgar_cache/`, `.venv/`, or notebook checkpoints.
- A new XBRL edge case belongs in a focused test under `tests/data/` and, when the behavior is surprising, a `docs/DECISIONS.md` entry.
- `services/news.py` performs HTTP. New outbound calls belong in `data/` unless you are extending that existing news fetch.
