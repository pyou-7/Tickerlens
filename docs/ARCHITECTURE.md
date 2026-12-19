# Tickerlens — Architecture

How the system runs today. The reason for a specific change is in `docs/DECISIONS.md`. The batch-by-batch log is in `docs/PROJECT_STATUS.md` under "Recent decisions" and is historical.

Checked against the tree on 2026-12-01.

---

## Overview

Tickerlens is a research app for US public companies. It extracts quarterly financials and selected narrative sections from SEC EDGAR, stores them in SQLite, and renders HTML with FastAPI and Jinja2. A rules-based briefing labels a company Invest, Swing, Watch, or Avoid. A separate rules model produces a valuation signal and target. A 5-year FCF grid is computed in Python and adjusted in the browser.

The hosted site is a Docker image on Railway with one shared passcode. Locally the passcode is optional.

Stack in use: Python 3.12, FastAPI, Jinja2, HTMX, Alpine.js, Tailwind (CDN), Plotly (CDN, detail page), SQLite, SQLAlchemy 2, Alembic, httpx, Pydantic v2, yfinance, pandas. uv installs the local environment. The image installs `requirements.txt`.

Absent from `pyproject.toml` and `requirements.txt`: a Postgres driver, APScheduler, the Anthropic SDK, WeasyPrint, and a Finnhub client. Quote and earnings-calendar refreshes are in-process background warmers inside the web process, not a separate scheduler. News is fetched when the overview page asks for it. The tearsheet is an HTML page with an "As of" timestamp, not a WeasyPrint PDF.

---

## Process lifecycle

`src/tickerlens/main.py` builds the FastAPI app.

On startup the lifespan handler:

1. `create_tables()` — SQLAlchemy `create_all` for models that have been imported.
2. `ensure_schema()` — for every model column missing on an existing table, `ALTER TABLE ... ADD COLUMN`. Columns are nullable, which is what SQLite allows here. Failures are logged and swallowed.
3. `auth.warn_if_gate_off()` — a warning when `TICKERLENS_PASSCODE` is unset.

User middleware, outer first (Starlette runs the last `add_middleware` call first; the renamed-ticker decorator sits below `add_middleware` in `main.py`, so it is added second and runs first):

- `renamed_ticker_redirect` 301s `GET`/`HEAD` `/company/{old}/...` for tickers in `TICKER_RENAMES` (`MMC` → `MRSH`), preserving the rest of the path and the query string. That redirect happens before the gate, so a retired URL does not require the passcode. The next request, to the current ticker, does.
- `PasscodeGateMiddleware` redirects anonymous visitors to `/login` when the gate is on.

The 404 handler returns `404.html`. For `/company/{ticker}` misses it asks `services/search.py` for up to five suggestions. A search failure still renders the page with an empty list.

Routers: `routes/company.py` and `auth.py`. `/static` is `StaticFiles`.

---

## Request path

```text
Browser
  │  HTML, or JSON for /api/search, /company/{ticker}/price-history, and /healthz
  ▼
auth.PasscodeGateMiddleware     no-op when TICKERLENS_PASSCODE is unset
  ▼
routes/  (company.py, auth.py)
  ▼
services/     financials, valuation, ai_analysis, dcf, search, peers, ir_download
  │           news.py fetches Google News RSS itself
  ├─► data/   edgar, xbrl, filing_xbrl, filings, sic, wikipedia, yahoo, calendar
  └─► models/ SQLite via SQLAlchemy
```

`routes/company.py` is the only page module. It constructs one `FinancialsService` at import. Routes return HTML templates or, for downloads, a `StreamingResponse`. `GET /company/{ticker}/news` returns the `partials/news.html` fragment; the overview page loads it with HTMX after first paint. `GET /api/search` returns a dict. `GET /company/{ticker}/price-history` returns JSON. `GET /healthz` returns `{"status":"ok"}`. `_stored_company_name` in that route module opens a SQLAlchemy session to read the company name for the news query.

`services/financials.py` is the orchestration point: EDGAR fetch, XBRL extract, upsert, Wikipedia and Yahoo enrichment, filing-text enrichment, overview / detail / compare assembly, watchlist, and the inputs for CSV and ZIP downloads. Valuation, the briefing, DCF, peers, and search are separate modules the overview path calls.

---

## Routes

| Method | Path |
|---|---|
| GET | `/` |
| GET, POST | `/login` |
| GET | `/logout` |
| GET, HEAD | `/healthz` |
| GET, HEAD | `/favicon.ico` |
| GET | `/rankings` |
| POST | `/rankings/refresh` |
| GET | `/compare` |
| GET | `/portfolio` |
| GET | `/calendar` |
| GET | `/api/search` |
| GET | `/company/{ticker}` |
| GET | `/company/{ticker}/price-history` |
| POST | `/company/{ticker}/refresh` |
| GET | `/company/{ticker}/detail` |
| GET | `/company/{ticker}/detail/data` |
| GET | `/company/{ticker}/detail/download` |
| GET | `/company/{ticker}/compare` |
| GET | `/company/{ticker}/compare/download` |
| GET | `/company/{ticker}/vs/{other}` |
| GET | `/company/{ticker}/tearsheet` |
| GET | `/company/{ticker}/news` |
| GET | `/company/{ticker}/download/history.zip` |
| GET | `/company/{ticker}/download/range.zip` |
| GET | `/company/{ticker}/download/year.zip` |
| POST | `/company/{ticker}/watch` |
| POST | `/company/{ticker}/watch/remove` |
| POST | `/company/{ticker}/watch/note` |
| POST | `/company/{ticker}/watch/tags` |
| POST | `/company/{ticker}/watch/target` |
| POST | `/watchlist/refresh` |

---

## Persistence

Tables: `companies` (PK `cik`), `quarterly_financials` (unique on `cik, period_end`), `watchlist` (PK `cik`), `valuation_history` (unique on `cik, as_of`).

Alembic revisions, in order:

| Revision | What it adds |
|---|---|
| `89c6a34083be` | `companies`, `quarterly_financials` |
| `44892912880c` | description, last price, market cap |
| `017aee7df1c1` | balance-sheet columns |
| `d1f5704c5e60` | risk-factor columns |
| `3049fff86581` | press-release highlight columns |
| `7a3e9c1f4b22` | `watchlist` |
| `5f1c9a2b7d34` | watchlist note |
| `8b2d4f6a1c93` | watchlist tags |
| `04ce7a6b3d14` | management guidance and transcript columns |
| `b6e2c84a1f09` | `disclosure_checked_at` on quarterly rows (head) |

The committed seed `tickerlens.db` is stamped at head (`b6e2c84a1f09`) and also contains later model columns that have no revision (`ffo`, `redeemable_nci`, `temporary_equity`, `xbrl_filings_processed`, `xbrl_skipped_quarters`, `pending_filing_note`, and others). `ensure_schema()` adds those later columns on a database that has only been migrated. `alembic upgrade head` on this seed does not rewrite rows. `b6e2c84a1f09` adds `disclosure_checked_at` only when the column is missing.

Upserts of quarterly rows use SQLite `INSERT ... ON CONFLICT DO UPDATE`. Company enrichment fields (description, price, market cap, risk factors, press-release text) follow a never-wipe rule in the service: a failed fetch does not blank a stored value.

---

## External data

| Source | Module | What it supplies |
|---|---|---|
| `data.sec.gov` companyfacts, submissions, ticker list | `data/edgar.py` | Structured facts, filing index, CIK lookup. User-Agent required. Uncached calls spaced ≥0.1s. JSON cached under `.edgar_cache/` for 6 hours by default. |
| SEC filing HTML | `data/filings.py`, `data/filing_xbrl.py` | Risk factors, exhibits, inline XBRL when companyfacts has not ingested a filing. |
| Wikipedia REST summary | `data/wikipedia.py` | Company description. |
| Yahoo Finance via yfinance | `data/yahoo.py`, `data/calendar.py` | Last price, market cap, earnings dates. |
| Google News RSS | `services/news.py` | Up to six headlines per company. 30-minute cache. Failures return an empty list and do not raise. |

SIC codes map to a short sector label in `data/sic.py`. There is no NAICS client and no Finnhub client in the tree.

---

## Frontend

`templates/base.html` loads Tailwind, HTMX, and Alpine from CDNs, registers `static/sw.js`, and links `static/manifest.json` (`display: standalone`). Theme is `light` / `dark` / `system`, stored in `localStorage` under `tickerlens_theme`, applied before first paint.

`static/js/search.js` talks to `GET /api/search`. The detail template loads Plotly from `cdn.plot.ly`. Company sub-navigation lives in `templates/partials/company_subnav.html`. The mobile tab bar is a `sm:hidden` nav in `base.html` (Home, Rankings, Compare, Portfolio, Calendar) with `safe-area-inset` padding.

`package.json` and `capacitor.config.json` name a Capacitor 6 iOS shell (`appId` `com.tickerlens.app`, `webDir` `src/tickerlens/static`). No `ios/` or `android/` directory is checked in. The interface that ships is the PWA.

---

## Deploy

```text
Dockerfile
  python:3.12-slim
  pip install -r requirements.txt
  copy src, alembic, alembic.ini, tickerlens.db, entrypoint.sh
  EXPOSE 8123

entrypoint.sh
  if /data exists and /data/tickerlens.db is missing:
      copy the image DB into the volume
  if /data exists:
      DATABASE_URL=sqlite:////data/tickerlens.db
  exec uvicorn tickerlens.main:app --host 0.0.0.0 --port ${PORT:-8123}
```

The volume copy runs once per empty volume. Code deploys do not overwrite `/data/tickerlens.db`.

Settings (`config.py`), all optional except the user agent:

| Env name | Default |
|---|---|
| `EDGAR_USER_AGENT` | required, no default |
| `EDGAR_CACHE_DIR` | `.edgar_cache` (`TICKERLENS_EDGAR_CACHE_DIR` is an alias; `EDGAR_CACHE_DIR` wins if both are set) |
| `DATABASE_URL` | `sqlite:///tickerlens.db` |
| `TICKERLENS_PASSCODE` | unset (gate off) |

`PORT` is read only by the shell entrypoint.

---

## Design decisions that still hold

### CIK is the company key

`companies.cik` is a zero-padded 10-digit string primary key. Ticker is an indexed label. Watchlist rows and quarterly rows reference that CIK. Renames and same-CIK share classes are handled beside the key (`TICKER_RENAMES`, `sibling_tickers()`), not by using the ticker as an id.

### One concept-mapping layer

Revenue and the other line items are chosen in `data/xbrl.py` (several US-GAAP tags per concept, freshness rules, finance-SIC revenue composites). `data/filing_xbrl.py` normalizes inline facts into that same shape before extraction. Services do not switch on raw tag names.

### Period end is the join key

Quarterly facts are aligned on the period end date. `fy` / `fp` labels from comparative columns are not trusted on their own. Q2/Q3 cash-flow facts are often year-to-date and are un-cumulated in `xbrl.py`. Q4 dollar amounts can be derived as full-year minus nine-month. FCF is stored null for finance SICs 6000–6999.

### HTML first

Pages are Jinja templates. HTMX swaps `partials/detail_data.html` and the watchlist fragments. JSON is limited to search suggestions, company price history, and the health check.

### Passcode, not accounts

One shared secret, a signed cookie or a bearer header, a public health check. Documented limits: no guess throttling, no CSRF token on the login form.

---

## Original phase list

The PRD's phase sequence (data, single-company UI, search and watchlist, calendar, AI, news) is complete through the rules-based briefing and the per-company news page. Later batches through 310 are polish, extractor repairs, the DCF panel, and the PWA. The current open gaps are at the top of `docs/PROJECT_STATUS.md`.
