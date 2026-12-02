# Tickerlens — Project Context for Claude Code

## What this is

Tickerlens is a personal research tool for US public companies. It extracts quarterly financials and filing narrative from SEC EDGAR, stores them in SQLite, and serves HTML pages: overview, time slicer, compare, watchlist, search, earnings calendar, per-company news, a rules-based Invest / Swing / Watch / Avoid briefing, a valuation signal, and a 5-year DCF sensitivity panel.

**Audience: the founder, and anyone they hand the shared passcode.** No customers, no payments, no per-user accounts, no marketing site. The public Railway deploy turns the passcode on with `TICKERLENS_PASSCODE`. Locally, leave that variable unset and the site stays open. If commercial scope ever returns, the productization PRD is archived for revisit.

## Source of truth

- **`docs/PRD_Tickerlens.md`** — product requirements. This is the source of truth for *what* to build.
- **`docs/PROJECT_STATUS.md`** — current phase and open gaps at the top; an append-only batch log after "Recent decisions". Read the top at the start of every session. The log is history.
- **`docs/AGENT_HANDOFF.md`** — short map of the running code for any agent.
- **`docs/ARCHITECTURE.md`** — runtime structure, routes, persistence, deploy.
- **`docs/DECISIONS.md`** — why a change was made.

If a request conflicts with the PRD, flag it before acting. If the PRD is silent, say so — don't invent. The PRD still names Finnhub, NAICS, an Anthropic model, and self-hosted hosting options. The code has moved: see the stack table below and say so when that matters.

## Stack (what is installed)

| Layer | Choice |
|---|---|
| Language | Python 3.12 (`requires-python >=3.12`; image `python:3.12-slim`) |
| Web framework | FastAPI |
| Templating | Jinja2 |
| Interactivity | HTMX + Alpine.js |
| Styling | Tailwind CSS (CDN, no build step) |
| Charts | Plotly (CDN, detail page) |
| Database | SQLite, in dev and in the Railway volume |
| ORM | SQLAlchemy 2.0 |
| Migrations | Alembic, plus startup `ensure_schema()` for columns with no revision |
| HTTP client | httpx; yfinance for quotes and earnings dates |
| Validation | Pydantic v2 |
| Deps | uv locally; `requirements.txt` in the Docker image |
| Phone | PWA (manifest, service worker, mobile tab bar) |

Not in `pyproject.toml` or `requirements.txt`: a Postgres driver, APScheduler, the Anthropic SDK, WeasyPrint, a Finnhub client. The briefing is `services/ai_analysis.py` (no network). Downloads are CSV and ZIP. The tearsheet is HTML and prints an "As of" date.

## Project layout

```text
src/tickerlens/
  main.py, auth.py, config.py
  data/      EDGAR, XBRL, inline XBRL, filing text, SIC, Wikipedia, Yahoo, calendar
  models/    Company, QuarterlyFinancial, WatchlistEntry, ValuationHistory
  services/  financials, valuation, ai_analysis, dcf, search, news, peers, ir_download
  routes/    company.py (HTML, plus GET /api/search)
  templates/ Jinja2, with partials/ for HTMX fragments
  static/    manifest, service worker, search.js, icons
```

There is no `ai/`, `pdf/`, or `jobs/` package.

## Current implementation snapshot

- The app is deployed as a Docker image (`Dockerfile`, `entrypoint.sh`) with a committed seed database (`tickerlens.db`: 314 companies, 2,856 quarterly rows when last counted on 2026-12-02).
- Startup runs `create_tables()` and `ensure_schema()`.
- Alembic head is `b6e2c84a1f09`. The seed file is stamped at head. `alembic upgrade head` on it does not rewrite rows. Details are in `docs/AGENT_HANDOFF.md`.
- Passcode gate: `src/tickerlens/auth.py`. Routes are listed in `README.md`.
- XBRL joins use the period `end` date. Concept choice stays in `data/xbrl.py`. Inline-XBRL gap-fill stays in `data/filing_xbrl.py`.
- `tests/` holds 2,685 test functions. Run `uv run pytest`. The 2026-12-01 docs refresh did not execute the suite.
- Work through batch 310 is logged in `docs/PROJECT_STATUS.md`. Open gaps are at the top of that file: the Railway volume DB is seed-once; earnings alerts, the revenue-breakdown card, and an LLM call are not in the code; Capacitor is a config scaffold.

## Conventions

- **CIK is canonical.** Ticker is a label. It can change and it can be reused. Every company join uses CIK.
- **Three-layer separation:** `routes/` → `services/` → `data/` + `models/`. Page data goes through `FinancialsService` and the other service modules. Two existing exceptions: `services/news.py` fetches Google News RSS, and `routes/company.py` `_stored_company_name` opens a session to read the company name for that news query. New outbound HTTP belongs in `data/`.
- **HTMX-first frontend.** Routes return HTML. JSON is `GET /api/search` and `GET /healthz`.
- **Type hints everywhere.** All function signatures typed. Use Pydantic for any data crossing a boundary (HTTP, files, external APIs).
- **Tests focused, not exhaustive.** The suite covers XBRL, filing extraction, financials, valuation, search, news, the calendar, the passcode gate, and the main routes. Add a focused test when you change those paths. `ai/rules/` does not exist; briefing tests are `tests/services/test_ai_analysis.py`.
- **Config via Pydantic Settings** in `config.py`. No string-typed `os.environ` lookups for app settings.
- **Errors are logged with context.** No silent except-passes. `ensure_schema()` logs and continues; that is the one deliberate swallow, so a migration check cannot take the site down.

## Critical rules — do not violate

1. **SEC User-Agent header is required.** Every EDGAR call must include the configured `EDGAR_USER_AGENT`. SEC will IP-ban requests without it.
2. **Rate-limit EDGAR to ≤10 req/sec.** `EdgarClient` defaults to 0.1s between uncached calls. Do not bypass it.
3. **Cache raw filings to disk.** Re-parsing is cheap. Re-downloading is expensive and sometimes throttled. The cache directory is `.edgar_cache/` unless `EDGAR_CACHE_DIR` is set (`TICKERLENS_EDGAR_CACHE_DIR` is an alias; `EDGAR_CACHE_DIR` wins if both are set).
4. **Never store API keys or the passcode in code.** Only `.env` (gitignored) or the host environment. Never commit `.env`. Docs name the variables and never their values.
5. **The tearsheet shows "As of [date]".** Restated financials can change historical values. The printable tearsheet header carries that timestamp. CSV downloads identify company, period, and source in comment rows. Do not add a PDF library to satisfy this rule.
6. **Don't bypass the concept-mapping layer.** XBRL line items use inconsistent tags across companies. Normalize through `data/xbrl.py`. Inline facts enter through `data/filing_xbrl.py` and then that same extractor.

## How to run

```bash
uv sync                                              # install deps
uv run uvicorn tickerlens.main:app --reload          # dev server, port 8000
uv run pytest                                        # tests
uv run alembic upgrade head                          # empty database only; see AGENT_HANDOFF
uv run alembic revision --autogenerate -m "..."      # create migration
```

Copy `.env.example` to `.env` and set `EDGAR_USER_AGENT` before the first SEC call. Leave `TICKERLENS_PASSCODE` unset for local use.

The Railway container is `./entrypoint.sh`, which listens on `$PORT` or 8123 and seeds `/data/tickerlens.db` only when that file is missing.

## When helping me

1. **Default to following the PRD.** If a request conflicts, flag it and ask before acting. Where the PRD and the code disagree (hosting, auth, Finnhub, NAICS, the LLM), the code is what ships; name the disagreement.
2. **Respect the current phase.** Read the top of `docs/PROJECT_STATUS.md`. Search, watchlist, calendar, news, and the rules-based briefing are already built. The "do not build" line in the historical front-matter is superseded.
3. **Push back on critical rule violations.** Even if I ask for it.
4. **Use subagents for specialized work:**
   - `xbrl-specialist` for SEC/EDGAR/XBRL questions
   - `prd-guardian` before starting any new feature
   - `code-reviewer` before committing significant changes
5. **Keep functions small and testable.** XBRL parsing is the most bug-prone area in this codebase.
6. **Suggest tests** for changes to XBRL, filing extraction, and `services/financials.py`. Don't insist for everything else.
7. **Ask one question at a time** when clarifying. Don't drown me in lists.
