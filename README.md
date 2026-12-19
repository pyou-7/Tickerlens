# Tickerlens

Personal research tool for US public companies. It pulls filings from SEC EDGAR, stores quarterly financials in SQLite, and serves a FastAPI site for overview, time slicing, compare, rankings, portfolio, watchlist, search, an earnings calendar, per-company news, a rules-based Invest / Swing / Watch / Avoid briefing, a valuation signal, and a 5-year DCF sensitivity panel.

The public site runs on Railway behind a shared passcode. Locally, with `TICKERLENS_PASSCODE` unset, the site is open. There are no per-user accounts, payments, or marketing pages.

Facts below were checked against the tree on 2026-12-01 (main at batch 310). History of how the app got here is in `docs/PROJECT_STATUS.md` and `docs/DECISIONS.md`.

## Source of truth

- `docs/PRD_Tickerlens.md` — product requirements
- `docs/PROJECT_STATUS.md` — current phase, open gaps, then the append-only batch log
- `docs/ARCHITECTURE.md` — how the running system is put together
- `docs/DECISIONS.md` — why individual changes were made
- `docs/AGENT_HANDOFF.md` — short map for an agent starting a session
- `CLAUDE.md` — conventions and rules that still apply

Read the top of `docs/PROJECT_STATUS.md` and `docs/AGENT_HANDOFF.md` before changing behavior. The batch log is history, not a task list.

## Stack

| Layer | What the repo uses |
|---|---|
| Language | Python 3.12 (`requires-python >=3.12`; Docker image `python:3.12-slim`) |
| Web | FastAPI, Jinja2, HTMX 1.9.12, Alpine.js 3, Tailwind CSS (CDN, no CSS build) |
| Charts | Plotly 2.35.2 from the Plotly CDN, on the detail page |
| Database | SQLite, SQLAlchemy 2, Alembic |
| HTTP | httpx (EDGAR, Wikipedia) and yfinance (quotes, earnings dates) |
| Validation | Pydantic v2 and pydantic-settings |
| App deps | uv locally; `requirements.txt` inside the Docker image |
| Phone | PWA (manifest, service worker, mobile tab bar). Capacitor 6 is declared in `package.json` and `capacitor.config.json`; this repo has no `ios/` or `android/` project |

`pyproject.toml` and `requirements.txt` install: alembic, fastapi, httpx, jinja2, pandas, pydantic, pydantic-settings, python-dotenv, python-multipart, sqlalchemy, uvicorn, yfinance. Dev extra: pytest.

These names appear in older docs and are absent from both dependency files: a Postgres driver, APScheduler, the Anthropic SDK, WeasyPrint, and a Finnhub client. The analysis briefing is deterministic Python in `services/ai_analysis.py`. Downloads are CSV and ZIP. The printable tearsheet is HTML and includes an "As of" date.

## Run locally

```bash
cp .env.example .env
# Set EDGAR_USER_AGENT. Leave TICKERLENS_PASSCODE unset unless you want the gate on.
uv sync
uv run uvicorn tickerlens.main:app --reload
uv run pytest
```

`EDGAR_USER_AGENT` is required. The process reads `.env` through pydantic-settings. Uvicorn's default port is 8000.

The repo ships a seeded SQLite file, `tickerlens.db` (force-tracked; the name is also in `.gitignore`). Checked 2026-12-02: 314 companies, 2,856 quarterly rows, Alembic version stamped `b6e2c84a1f09` (head). Later model columns that never received a revision are already in the file. `uv run alembic upgrade head` against this file is a no-op. Startup still calls `create_tables()` and `ensure_schema()`, which adds any missing nullable columns.

On a brand-new empty file:

```bash
DATABASE_URL=sqlite:///./fresh.db uv run alembic upgrade head
DATABASE_URL=sqlite:///./fresh.db uv run uvicorn tickerlens.main:app --reload
```

`ensure_schema()` still has to run (it runs at startup) because several columns exist only on the models: freshness markers, FFO, redeemable NCI, temporary equity, and others.

Optional, for this seed only, so the version table matches the migration head without re-adding columns:

```bash
uv run alembic stamp head
```

Create a new revision after model changes with `uv run alembic revision --autogenerate -m "..."`. Startup `ensure_schema()` is what has been covering columns that never got a revision; prefer a real revision for anything you need Alembic to replay onto an empty database.

Earnings PDFs, when you want the CLI:

```bash
uv run python scripts/download_earnings.py AAPL --periods 4
```

A pre-commit hook can run a Claude review of staged code. It exits successfully when the `claude` CLI is missing.

```bash
git config core.hooksPath .githooks
```

Skip it with `SKIP_CLAUDE_REVIEW=1 git commit` or `git commit --no-verify`.

## Tests

`tests/` contains 2,651 `def test_` functions and no `@pytest.mark.parametrize` marks (counted 2026-12-01). `uv run pytest` is the suite.

Pull requests and pushes to `main` run that suite in GitHub Actions
(`.github/workflows/tests.yml`) on Python 3.12 via `uv sync --locked`.
The workflow sets a dummy `EDGAR_USER_AGENT` (`Tickerlens CI ci@example.com`)
and uses the committed `tickerlens.db`. It does not deploy and does not use
secrets. `.edgar_cache/` is gitignored; CI does not need it.

## Environment variables

Names only. Values live in `.env` (gitignored) or in the host's environment. Never commit them.

| Name | Role |
|---|---|
| `EDGAR_USER_AGENT` | Required. Sent on every SEC request. |
| `EDGAR_CACHE_DIR` | Optional. Raw SEC JSON cache. Default `.edgar_cache/`. `TICKERLENS_EDGAR_CACHE_DIR` is an alias; if both are set, `EDGAR_CACHE_DIR` wins. |
| `DATABASE_URL` | Optional. Default `sqlite:///tickerlens.db`. The container entrypoint overwrites this when `/data` exists. |
| `TICKERLENS_PASSCODE` | Optional. Shared gate secret. Unset means the gate is off. |
| `PORT` | Optional. Read by `entrypoint.sh`. Default `8123`. Local uvicorn does not use it unless you pass `--port`. |

## Deploy and the passcode

Operations (what a deploy does, the smoke check, rollback, and CI): [`docs/RUNBOOK.md`](docs/RUNBOOK.md).

`Dockerfile` builds the Railway image: Python 3.12, `pip install -r requirements.txt`, then `src/`, `alembic/`, `alembic.ini`, the seeded `tickerlens.db`, and `entrypoint.sh`. The image listens on 8123. There is no `railway.toml` in the repo.

`entrypoint.sh`:

- If a directory `/data` exists and `/data/tickerlens.db` does not, it copies the image database there once.
- It then sets `DATABASE_URL` to `sqlite:////data/tickerlens.db`.
- An existing volume file is left as-is. A later image does not refresh it. That gap is recorded in `docs/DECISIONS.md` (2026-11-16).
- With no `/data` directory, the process uses the database baked into the image.
- It execs `uvicorn tickerlens.main:app --host 0.0.0.0 --port ${PORT:-8123}`.

`src/tickerlens/auth.py` is the gate. When `TICKERLENS_PASSCODE` is set, every path except `/login`, `/logout`, `/healthz`, `/static/*`, and `/favicon.ico` requires the passcode. A correct POST to `/login` sets an HttpOnly cookie named `tickerlens_auth` (HMAC of a fixed label, keyed by the passcode, 30 days, `SameSite=Lax`, `Secure` on HTTPS). A client may instead send `Authorization: Bearer` plus the passcode. Wrong passcode re-renders the form with HTTP 401. `/logout` clears the cookie. When the variable is unset, the middleware allows every request and startup logs a warning. The gate does not throttle guesses and the login form has no CSRF token; both are called out in `auth.py`.

## Routes

HTML pages unless noted. `GET /api/search`, `GET /company/{ticker}/price-history`, and `GET`/`HEAD` `/healthz` return JSON. CSV and ZIP downloads stream files. Redirects are noted in the table. Checked against `routes/company.py`, `main.py`, and `auth.py` on 2026-12-19.

When `TICKERLENS_PASSCODE` is set, every path below requires the passcode except `/login`, `/logout`, `/healthz`, `/favicon.ico`, and `/static/*`.

| Method | Path | What it is |
|---|---|---|
| GET | `/` | Home: search, watchlist, popular names, ranking snapshots, a few upcoming earnings |
| GET, POST | `/login` | Passcode form. POST sets the cookie. Ungated. GET redirects home when the gate is off |
| GET | `/logout` | Clears the cookie and redirects to `/login`. Ungated |
| GET, HEAD | `/healthz` | `{"status":"ok"}`. Railway liveness. Ungated |
| GET, HEAD | `/favicon.ico` | PWA icon. Ungated |
| GET | `/rankings` | Cross-market rankings. Query `lens`, `sector`, `q`, `show_all`. HTMX returns the table fragment |
| POST | `/rankings/refresh` | Refresh universe prices. Query `lens`, `sector`. HTMX returns the table fragment; otherwise 303 to `/rankings` |
| GET | `/compare` | 302 to `/company/AAPL/vs/MSFT` |
| GET | `/portfolio` | Watchlist holdings with sector, signal, and nearby earnings. Empty watchlist shows a five-name sample |
| GET | `/calendar` | Earnings calendar. Query `filter=all` or `filter=watchlist`. HTMX returns the events fragment |
| GET | `/api/search` | Autocomplete JSON. Query `q` |
| GET | `/company/{ticker}` | Overview |
| GET | `/company/{ticker}/price-history` | JSON price series. Query `range` (`now`, `1d`, `1m`, `6m`, `ytd`, `1y`, `5y`; default `1y`) |
| POST | `/company/{ticker}/refresh` | Re-fetch filings and enrichment |
| GET | `/company/{ticker}/detail` | Time slicer |
| GET | `/company/{ticker}/detail/data` | HTMX fragment for the slicer |
| GET | `/company/{ticker}/detail/download` | One period as CSV |
| GET | `/company/{ticker}/compare` | Two periods, same company |
| GET | `/company/{ticker}/compare/download` | Compare ZIP |
| GET | `/company/{ticker}/vs/{other}` | Two companies |
| GET | `/company/{ticker}/tearsheet` | Printable tearsheet, with an "As of" date |
| GET | `/company/{ticker}/news` | Headline fragment for the overview page (`partials/news.html`) |
| GET | `/company/{ticker}/download/history.zip` | All stored quarters |
| GET | `/company/{ticker}/download/range.zip` | Chart-window quarters |
| GET | `/company/{ticker}/download/year.zip` | One fiscal year. Query `year` |
| POST | `/company/{ticker}/watch` | Pin to the watchlist |
| POST | `/company/{ticker}/watch/remove` | Unpin |
| POST | `/company/{ticker}/watch/note` | Save or clear a note |
| POST | `/company/{ticker}/watch/tags` | Save or clear tags |
| POST | `/company/{ticker}/watch/target` | Save or clear a buy-zone target |
| POST | `/watchlist/refresh` | Refresh quotes for every pin |

`GET` and `HEAD` requests to a known retired symbol redirect permanently (`MMC` → `MRSH` is the curated map in `routes/company.py`). Unknown company URLs render `404.html`, with up to five search suggestions when the lookup works. Static files are under `/static`.

On a narrow viewport, `templates/base.html` shows a bottom tab bar: Home, Rankings, Compare, Portfolio, Calendar.

## Layout

```text
src/tickerlens/
  main.py              FastAPI app, lifespan, 404 page, renamed-ticker redirect
  auth.py              Passcode gate, /login, /logout, /healthz
  config.py            Settings (the env vars above)
  data/                EDGAR, XBRL, per-filing inline XBRL, filing text,
                       SIC sectors, Wikipedia, Yahoo quotes, earnings calendar
  models/              Company, QuarterlyFinancial, WatchlistEntry, ValuationHistory
  services/            financials, valuation, ai_analysis, dcf, search, news,
                       peers, ir_download
  routes/company.py    HTML routes, /api/search, and price-history JSON
  templates/           Jinja2 pages and partials/
  static/              manifest.json, sw.js, search.js, icons

alembic/versions/      Ten revisions; head is b6e2c84a1f09
tests/                 Focused unit and route tests
scripts/download_earnings.py
Dockerfile
entrypoint.sh
tickerlens.db          Committed seed (see Run locally)
```

## Rules that still bind the code

- CIK is the company key. Ticker is a label.
- SEC requests send `EDGAR_USER_AGENT` and wait at least 0.1s between uncached calls (`data/edgar.py`).
- Raw SEC JSON is cached under `.edgar_cache/` (gitignored).
- Quarterly numbers go through `data/xbrl.py`. Per-filing fallback facts go through `data/filing_xbrl.py` and then the same extractor.
- Narrative text (risk factors, press-release highlights, guidance, transcript excerpts) goes through `data/filings.py`.
- Routes call services. The exception is `services/news.py`, which fetches the Google News RSS feed itself.
- Do not commit `.env`.
