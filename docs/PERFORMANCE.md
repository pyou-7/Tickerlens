# Tickerlens — where time goes

Read-only check on 2026-12-02. No production host was contacted. Numbers below are from this workspace, against a copy of the committed `tickerlens.db` (303 companies, 2,559 quarterly rows, 12MB, empty watchlist), with `TICKERLENS_PASSCODE` unset. They are not Railway timings.

The short version: the pages are not a live feed of filings. Quarterly numbers come from SQLite. Several pages still call Yahoo or SEC EDGAR on the way to answering, and for most companies that call repeats even when nothing new was filed.

Slices 1, 2, and 3, and the configurable-directory part of slice 10, are in the code now. The timings in this file are the before picture (a cold Apple overview still downloaded companyfacts when submissions already matched the stored marker, each CIK lookup re-read `company_tickers.json`, and a blank disclosure crawl ran again on the next view). What the filings check does now:

- It still reads the small submissions feed, at most once per 6 hours per company per process. It downloads companyfacts only when that feed shows a 10-Q/10-K newer than `xbrl_filings_processed`, or an in-window quarter that was never stored. `POST /company/{ticker}/refresh` still requests companyfacts with `fresh=True`, including when the marker is already current.
- The "filed but not in the feed yet" sentence can lag until the next real refresh. That refresh is what reads companyfacts and decides whether the quarter is actually missing from the feed.
- `cik_for_ticker` uses the parsed company list `/api/search` already keeps, one copy per process. A ticker the SEC adds after startup is invisible until restart, which was already true for search.
- The EDGAR disk cache is `.edgar_cache` unless `EDGAR_CACHE_DIR` or `TICKERLENS_EDGAR_CACHE_DIR` is set. If both are set, `EDGAR_CACHE_DIR` wins. The entrypoint does not set either variable and does not point the cache at `/data`.

## Is it pulling real-time data?

No streaming feed, no scheduler, and no startup download of quotes or filings. `entrypoint.sh` starts one uvicorn process (`--host 0.0.0.0 --port ${PORT:-8123}`, no `--workers`, so one worker). The lifespan hook only runs `create_tables()`, `ensure_schema()`, and the passcode warning.

What a visitor can still trigger:

| Page | What it reads | What it may call before the HTML returns |
|---|---|---|
| `GET /` | SQLite: watchlist, six benchmark tickers, all companies for the earnings strip | Does not wait on the network. Starts background Yahoo refreshes for benchmark and watchlist quotes, the ten popular-bar day-changes, and an earnings date for every tracked company. Until those finish, the popular bar uses a hardcoded percent and the home strip has no dates. |
| `GET /calendar` | SQLite company list, then the earnings-date memory cache | Does not wait. Same reader and cache as the home strip (`get_cached_upcoming_earnings` / `warm_earnings_cache`). Cached dates are in the first response. Misses warm in the background, six at a time, each with a 10 second timeout. Until that finishes, those companies are listed without a date and a small "updating dates…" note is shown. The note polls the events fragment every 4 seconds; a reload shows the same updates. |
| `GET /api/search` | SEC `company_tickers.json` | One read of that file per process, then a memory cache. No per-keystroke EDGAR call after that. |
| `GET /company/{ticker}` | SQLite quarters, then a rules briefing | Waits on a Yahoo quote when the 5-minute quote cache is cold. At most once per 6 hours per process (and again after every restart): EDGAR submissions, then companyfacts only when that feed shows a 10-Q/10-K newer than the stored marker or an in-window gap. The cold measurement below is from before that skip: it downloaded the full companyfacts JSON even when nothing new needed storing. If any stored quarter is missing highlights, guidance, or a transcript excerpt, it also downloads filing indexes and exhibits, up to 30 seconds. An unknown ticker runs `fetch_and_persist` plus `enrich_company` (EDGAR, Yahoo, Wikipedia, risk factors, exhibits). |
| `GET /company/{ticker}/news` | Google News RSS | Separate request. The overview shell loads it with HTMX after paint. 10 second timeout, 30 minute cache. |
| `GET /company/{ticker}/detail` and `GET /company/{ticker}/detail/data` | Same SQLite rows as the overview | Same quote refresh and filings check as the overview. `get_detail` runs the exhibit crawl again whenever a disclosure field is still blank, including HTMX slicer changes. |
| `GET /company/{ticker}/compare` and the CSV/ZIP downloads | SQLite | No quote refresh and no filings check. An unknown ticker still seeds from EDGAR. |
| `GET /company/{ticker}/vs/{other}` | SQLite, after a quote refresh and a filings check on both sides | Two cold companies means two companyfacts downloads. Either missing ticker is seeded from EDGAR. |
| `GET /company/{ticker}/tearsheet` | Same as the overview, twice | Calls `get_detail` directly and again inside `get_ai_analysis`, so a blank disclosure is crawled twice. |
| `POST /company/{ticker}/refresh` | — | Deliberate full pull: live EDGAR (`fresh=True`), Yahoo, Wikipedia, risk factors, exhibits. |
| `POST /watchlist/refresh` | SQLite pins | Blocking Yahoo quote for each pin. The seed watchlist is empty, so this was not timed. |
| `GET /healthz`, `GET /static/*`, login/logout | No financial data | Health and static files do not touch SQLite or EDGAR. |

Caches and limits already in the code:

- EDGAR disk cache, 6 hour TTL, under `.edgar_cache` unless `EDGAR_CACHE_DIR` or `TICKERLENS_EDGAR_CACHE_DIR` is set (`EDGAR_CACHE_DIR` wins when both are). httpx timeout 30 seconds. At least 0.1 seconds between uncached calls. On failure, serve a stale file and skip that URL for 5 minutes. The Docker image does not point this directory at `/data`, so a new container starts with an empty cache unless the host sets one of those variables. The 6 hour "already checked" flag is in process memory and also resets on restart.
- Yahoo quotes, 5 minute memory TTL, 15 second timeout. A failed fetch keeps the last good value. Company pages call the blocking getter. The home page only peeks and warms in the background.
- Earnings dates, 1 hour memory TTL, 10 second timeout.
- News, 30 minute memory TTL, 10 second timeout.
- No `GZipMiddleware`. Measured responses had no `Content-Encoding`. `/static/js/search.js` had no `Cache-Control`.

## What was slow when measured

Conditions for the table: FastAPI `TestClient`, copy of the seed, passcode off. "Warm, no crawl" means the in-memory filings check was pre-marked fresh and a quote was already in the 5-minute cache, so those routes did not call EDGAR. The home page's background Yahoo warmer still started (the test replaced the names on the yahoo module after `financials.py` had already imported them). Treat the warm times as this machine, not as a pure CPU sample.

| Request | Wall time | Body | Notes |
|---|---|---|---|
| `GET /healthz` | 16 ms first, then 1.6–1.9 ms | 15 B | No database. |
| `GET /` | 91 ms, then 59 ms, then 52 ms | 45,523 B | Six parses of `company_tickers.json`, 11 SQL statements. Did not wait for Yahoo. |
| `GET /api/search?q=aa` | 16 ms, then 4.6 ms | 584 B | Second call used the process cache and made no EDGAR read. |
| `GET /company/NVDA` | 270 ms, then 167 ms | 85,942 B | Warm, no crawl. NVDA has no blank disclosure fields. About 14 CIK lookups. This measurement re-read the tickers file on each one; they now share the process-wide parsed list. |
| `GET /company/AMZN` | 114 ms | 66,229 B | Warm, no crawl. AMZN disclosures are filled. |
| `GET /company/NVDA/detail` | 80 ms | 131,840 B | Warm. |
| `GET /company/NVDA/compare` | 37 ms | 45,456 B | Warm. |
| `GET /company/NVDA/tearsheet` | 95 ms | 21,272 B | Warm. |
| `GET /company/NVDA/vs/AMZN` | 75 ms | 39,991 B | Warm. A cold pair was not measured. |
| `GET /company/AAPL` cold | **4.34 s** | 84,332 B | Live EDGAR. See the breakdown below. Guidance was still blank afterward. |
| `GET /company/AAPL` again | 318 ms | 84,332 B | Same process, disk cache hot. Still re-read 9 indexes and 9 exhibits and re-parsed them. |
| `GET /company/AAPL` after clearing only the in-memory filings flag | 370 ms | 84,332 B | Companyfacts came from disk (30 ms) instead of the network. The exhibit crawl still ran. |
| `GET /company/AAPL/detail` | 165 ms | 120,128 B | Disk cache hot. One crawl. |
| `GET /company/AAPL/news` | 321 ms, then 6.5 ms | 7,898 B | First call was Google News (313 ms). Second was the 30 minute cache. |
| `GET /company/AAPL/tearsheet` | 328 ms | 20,544 B | Disk cache hot. The crawl ran twice (49 cache reads). |
| `GET /calendar` with Yahoo stubbed to return immediately | 24 ms | **790,642 B** | 303 stub fetches, 2 SQL statements. This is the local render cost only. |
| `GET /static/js/search.js` | 6.7 ms, then 2.8 ms | 7,913 B | No `Cache-Control`, no compression. |

Startup on this copy: importing the app took 0.82 seconds (that includes importing yfinance). `create_tables()` and `ensure_schema()` were about 1 ms each. Entering the app lifespan took 12 ms. The entrypoint's one-time copy of the seed onto `/data` was not timed. It runs only when `/data/tickerlens.db` is missing.

Passcode work is not the delay. Two hundred HMAC sign-and-compare loops on a stand-in secret peaked at 0.05 ms. `get_settings()` is cached for the process. This run left the gate off, which is what local use does.

SQLite is not the delay at this size. `EXPLAIN QUERY PLAN` for "quarters for one CIK, newest first" uses the unique index on `(cik, period_end)`. There are also separate indexes on `quarterly_financials.cik`, `period_end`, `companies.ticker`, and `valuation_history.cik` / `as_of`. A new engine plus that AAPL query had a median of 1.8 ms (one sample spiked to 44 ms). `valuation_history` has 130 rows. Creating and disposing an engine had a median of 0.13 ms.

### One cold Apple page

`GET /company/AAPL` with a fresh filings-check flag, quote already cached, tickers file already on disk:

- Submissions JSON, live: 58 ms.
- Companyfacts JSON, live: 222 ms. The cached file is 4,273,594 bytes. The stored marker was already `2026-11-03`, and the page did not need to rewrite quarters. The companyfacts download happened inside the pending-filing note update, which runs even when no refresh is needed.
- Nine filing-index HTML files: 2.17 s combined (individual calls 87–318 ms, each about 13 KB).
- Nine earnings-release exhibits: 1.52 s combined, 1,528,270 bytes.
- Those live EDGAR calls add up to 3.97 s of the 4.34 s wall time.

After that request, all 9 AAPL quarters still had blank guidance (highlights and transcripts were already filled). The crawl found nothing to store, so the next overview, detail, slicer change, and tearsheet used to do it again. In the seed measured that day, 223 of 303 companies had at least one blank highlights, guidance, or transcript field (1,185 quarters missing guidance, 933 missing a transcript excerpt, 16 missing highlights). 80 companies, including NVDA and AMZN, are filled and skip the crawl.

Slice 1 is in the code. A finished exhibit check that leaves a blank highlights, guidance, or transcript field writes `quarterly_financials.disclosure_checked_at`. Later overview, detail, slicer, and tearsheet requests skip that quarter until `DISCLOSURE_EMPTY_CHECK_TTL` (6 hours). `POST /company/{ticker}/refresh` ignores the stamp. A download or parse error does not write it. An extractor fix stays hidden until the stamp expires or someone uses Refresh.

### Yahoo samples from this run

Not a full calendar. One direct AAPL quote returned in 60 ms (`last_price` 351.19). One direct AAPL earnings date returned in 54 ms (date `2027-01-28`). Other `.info` reads that the home warmer started during the same run took 194–534 ms each. A cold `GET /calendar` against Yahoo was not run: 303 calls at the slow end of that range, six at a time, would dominate the 24 ms local render, and each call is allowed to sit for 10 seconds.

### Browser assets (not a full page load)

Headless Chrome did not finish a load-event timing, so there is no measured "time to paint." Transfer sizes, with compression, from this network on 2026-12-02:

| Asset | Where it loads | On the wire | Uncompressed |
|---|---|---|---|
| `https://cdn.tailwindcss.com` (Play CDN, redirects to 3.4.17) | Every page that extends `base.html`, plus login and the tearsheet | 126,354 B | 407,279 B |
| HTMX 1.9.12 | `base.html` | 15,669 B | 48,101 B |
| Alpine `3.x.x` (resolved to 3.17.6) | `base.html` | 19,933 B | 55,969 B |
| Plotly 2.35.2 | Detail page only | 1,333,723 B | 4,558,696 B |
| Inter + JetBrains Mono, Chrome user agent | `base.html` | CSS 1,058 B, plus two latin woff2 files (48,256 and 31,432 B) | CSS 24,770 B. The six weights share one file per family. |

The Tailwind URL is the in-browser compiler, not a prebuilt stylesheet. That compile cost was not measured. The service worker caches same-origin `/static` and navigations. It does not cache these CDN responses. The app itself does not gzip the 791 KB calendar document or the company HTML.

Parsing `company_tickers.json` (792,983 bytes, 10,358 entries) took a median of 4.6 ms. A warm overview did that about 14 times because `cik_for_ticker` read the file on every call. Search already kept a parsed list for the life of the process; `cik_for_ticker` now uses that list (slice 3).

## Fixes, one slice each

Each slice is independent. Slices 1, 2, 3, and 5, and the env-var half of slice 10, are in the code. Slice 5 was applied after this measurement. The rest of this list is still open. The numbers above were measured before those slices.

1. **Remember a disclosure crawl that stored nothing.** Done. The stamp is `disclosure_checked_at` on the quarter, added by `ensure_schema()` and by Alembic `b6e2c84a1f09` (the revision adds the column only when it is missing). The skip window is `DISCLOSURE_EMPTY_CHECK_TTL`, 6 hours. Refresh still recrawls. Risk, unchanged: an extractor improvement stays invisible until the stamp expires or Refresh is used.

2. **Do not download companyfacts when submissions shows nothing new.** Applied. `refresh_financials_if_stale` already decides whether a re-pull is needed. `_update_pending_filing_note` used to fetch companyfacts on the "no refresh" path (a 4.3 MB file and 222 ms for AAPL, before the exhibit crawl). It now reads companyfacts only when submissions shows a 10-Q/10-K newer than the stored marker or an in-window gap. Risk, accepted: the "filed but not in the feed yet" sentence can lag until the next real refresh. The refresh path still downloads companyfacts when the marker is behind, which is when that sentence matters, and `POST /company/{ticker}/refresh` still downloads it with `fresh=True` even when the marker is current.

3. **Resolve tickers from the search cache.** Applied. `get_search_entries` parses `company_tickers.json` once per process, and `cik_for_ticker` uses that list. An overview used to parse it again on every call, about 14 times and ~70 ms. Risk, accepted: a ticker that appears at the SEC after the process started misses until restart, which was already true for search.

4. **Take the exhibit crawl off the overview request.** The overview reaches it through `get_ai_analysis` → `get_detail`. The detail HTMX endpoint calls `get_detail` too, and the tearsheet calls it twice. With slices 1 and 2, a repeat AAPL view should fall toward the warm NVDA range (about 110–170 ms here) instead of 300 ms of re-parsing plus a multi-second cold crawl. Risk: the first paint can omit narrative until a later request. Medium, and smaller if slice 1 stops the empty retries first.

5. **Make `/calendar` non-blocking, the way the home strip already is.** Applied. The route now uses the home strip's cached reader and its background warmer (same `CalendarCache`, no second cache). Risk that remains: the first open can list every tracked company before their dates are cached. A small "updating dates…" note marks that, and the events fragment refreshes every 4 seconds until the cache has caught up; a reload does the same. Once a date is cached, the company set and the table layout are unchanged. A Yahoo error or timeout is cached as no date and does not fail the page. The separate idea of splitting the one large document was not done (cold render here was 818,425 bytes; with dates filled, 898,578 bytes).

   Local timing on this machine, FastAPI `TestClient`, the 314-company seed, passcode off, Yahoo stubbed, lifespan already entered via `/healthz`. Before is the blocking route. After is this change.

   | | First response | Yahoo calls during that response | Body |
   |---|---|---|---|
   | Before, stub returns immediately | 59 ms, then 88 ms | 314 | 898,542 B, dates included |
   | Before, stub sleeps 50 ms | 3.985 s | 314 | dates included |
   | After, stub returns immediately | 39 ms | 0 | 818,425 B, note shown, dates not yet |
   | After, next request once the background fill finished | 55 ms | 314 total, off the request | 898,578 B, dates included, no note |
   | After, stub sleeps 50 ms | 13 ms | 0 | note shown; the following request (15 ms) had the dates |

6. **Compress responses and set a short cache on `/static`.** Applied. `GZipMiddleware(minimum_size=500)` compresses HTML, JSON, and static text responses (shrinking `/calendar` and company HTML over the wire by ~80–93%). `/static/*` carries `Cache-Control: public, max-age=300` (5 minutes), `/static/sw.js` stays `no-cache` so service worker updates land immediately, and `/favicon.ico` carries `public, max-age=3600`. Covered by `tests/test_compression_and_cache.py`.

7. **Replace the Tailwind Play CDN with a built stylesheet.** Every page downloads the compiler (126 KB on the wire, 407 KB of script) and runs it in the browser. This repo has no CSS build step, so this slice adds one. Risk: medium, mostly visual. Not measured as a paint time.

8. **Stop shipping all of Plotly for two series.** The detail page loads Plotly 2.35.2 (1.3 MB on the wire, 4.6 MB uncompressed). Hosting that file ourselves does not make it smaller. A small chart for revenue and EPS would. Risk: medium, the detail chart's interactions change. Overview, home, and calendar do not load it.

9. **Let company pages peek at the quote cache the way home does.** `refresh_company_quote` blocks on Yahoo when the 5-minute entry is missing. Samples here were 60 ms when Yahoo was already warm in-process, and 194–534 ms for colder `.info` reads. Persist the quote after a background fetch; keep showing the stored price until then. Risk: low. The stored price is already the fallback, and the cache is already 5 minutes old at the boundary.

10. **Put the EDGAR disk cache on the volume.** Not applied. The directory is configurable: `EDGAR_CACHE_DIR`, or `TICKERLENS_EDGAR_CACHE_DIR` as an alias (`EDGAR_CACHE_DIR` wins when both are set). Unset, it stays `.edgar_cache`, including under `/app` in the image, which a new container does not keep. The entrypoint was not changed and does not point the cache at `/data`. Setting the variable on the host would keep the files across a redeploy. Risk of doing that later: low. The 6 hour TTL still refetches, and this does not stop slice 1 from mattering. One cold company cached about 6.9 MB here.

Raising the uvicorn worker count is not one of these slices. Each process would keep its own memory caches and would run its own cold EDGAR check and its own Yahoo warmer against the same SQLite file.

## What this pass did not measure

- The live Railway process, its volume database, its watchlist, or its passcode path under load.
- A full cold `GET /calendar` against Yahoo.
- A cold head-to-head page, a cold unknown-ticker seed, or `POST /company/{ticker}/refresh`.
- Browser time-to-paint, including the Tailwind compile.
- The one-time `cp` of the seed onto a Railway volume.
