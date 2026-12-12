from __future__ import annotations

import io
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates

from tickerlens.data.xbrl import UnsupportedFilerError
from tickerlens.services.financials import (
    CompanyNotFoundError,
    DetailContext,
    FinancialsService,
    build_history_zip,
    build_period_csv,
    download_filename,
)
from tickerlens.services.news import get_company_news
from tickerlens.services.search import get_search_entries, search_companies

router = APIRouter()
templates = Jinja2Templates(directory=Path(__file__).parent.parent / "templates")
_svc = FinancialsService()


# Curated renamed-symbol map (batch 119): old ticker -> current ticker.
# Human-verified, never guessed (cf. the batch-58 DBA alias map and the
# batch-98 CIK succession map): MMC -> MRSH was verified in batch 118 —
# SEC company_tickers.json lists CIK 0000062709 as MRSH, and Marsh
# adopted "Marsh" as its single brand in January 2026, retiring MMC.
# main.py's renamed-ticker middleware redirects every /company/<old>...
# GET to the canonical /company/<new>... URL (subpath + query preserved).
TICKER_RENAMES: dict[str, str] = {
    "MMC": "MRSH",
}


def resolve_renamed_ticker(ticker: str) -> str | None:
    """Current ticker for a retired symbol, or None if not a known rename."""
    return TICKER_RENAMES.get(ticker.strip().upper())


@router.get("/", response_class=HTMLResponse)
def home(request: Request) -> HTMLResponse:
    from statistics import median

    _svc.warm_tracked_quotes()
    home_rankings: dict[str, list] = {}
    market_pulse: dict[str, object] | None = None
    for lens_key in ("undervalued", "overvalued", "quality", "growth", "margins"):
        try:
            ranked, _sectors, counts = _svc.get_rankings(lens=lens_key, limit=5)
            home_rankings[lens_key] = ranked
        except Exception:
            home_rankings[lens_key] = []
    try:
        all_ranked, _sectors, all_counts = _svc.get_rankings(lens="all")
        upsides = [s.upside_pct for s in all_ranked if s.upside_pct is not None]
        if upsides:
            market_pulse = {
                "total": len(all_ranked),
                "undervalued": all_counts.get("undervalued", 0),
                "overvalued": all_counts.get("overvalued", 0),
                "median_upside": round(float(median(upsides)), 1),
            }
    except Exception:
        market_pulse = None
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "watchlist": _svc.get_watchlist(),
            "benchmarks": _svc.get_benchmarks(),
            "popular_stocks": _svc.get_popular_stocks(),
            "home_rankings": home_rankings,
            "market_pulse": market_pulse,
            "upcoming_earnings": [
                e for e in _svc.get_cached_upcoming_earnings() if e.earnings_date
            ][:4],
        },
    )


@router.get("/rankings", response_class=HTMLResponse)
def rankings_page(
    request: Request,
    lens: Literal["undervalued", "overvalued", "quality", "growth", "margins", "all"] = "undervalued",
    sector: str | None = None,
    q: str | None = None,
    show_all: int = 0,
) -> HTMLResponse:
    """Cross-market Valuation & Conviction Rankings with selectable lenses."""
    _svc.warm_universe_prices_async()
    clean_sector = (sector or "").strip() or None
    clean_q = (q or "").strip()
    all_matching, sectors, counts = _svc.get_rankings(lens=lens, sector=clean_sector)
    if clean_q:
        ql = clean_q.lower()
        all_matching = [
            s
            for s in all_matching
            if ql in s.ticker.lower()
            or ql in s.name.lower()
            or ql in (s.sector or "").lower()
        ]
    total_matching = len(all_matching)
    page_limit = 50
    truncated = not show_all and not clean_q and total_matching > page_limit
    stocks = all_matching[:page_limit] if truncated else all_matching
    refreshed_utc = getattr(_svc, "_universe_refreshed_utc", None)
    template = (
        "partials/rankings_table.html"
        if request.headers.get("HX-Request")
        else "rankings.html"
    )
    sector_pulse = [] if request.headers.get("HX-Request") else _svc.get_sector_pulse()
    return templates.TemplateResponse(
        request=request,
        name=template,
        context={
            "stocks": stocks,
            "lens": lens,
            "sector": clean_sector or "",
            "q": clean_q,
            "total_matching": total_matching,
            "truncated": truncated,
            "sectors": sectors,
            "counts": counts,
            "sector_pulse": sector_pulse,
            "prices_synced_at": refreshed_utc.strftime("%H:%M UTC") if refreshed_utc else None,
        },
    )


@router.post("/rankings/refresh", response_class=HTMLResponse)
def refresh_rankings_prices(
    request: Request,
    lens: Literal["undervalued", "overvalued", "quality", "growth", "margins", "all"] = "undervalued",
    sector: str | None = None,
):
    """Synchronously refresh live market prices across all ranked companies."""
    _svc.refresh_universe_prices()
    clean_sector = (sector or "").strip() or None
    if request.headers.get("HX-Request"):
        stocks, _sectors, _counts = _svc.get_rankings(lens=lens, sector=clean_sector)
        return templates.TemplateResponse(
            request=request,
            name="partials/rankings_table.html",
            context={"stocks": stocks, "lens": lens, "sector": clean_sector or ""},
        )
    qs = f"?lens={lens}" + (f"&sector={clean_sector}" if clean_sector else "")
    return RedirectResponse(url=f"/rankings{qs}", status_code=303)


@router.get("/compare", response_class=RedirectResponse)
def compare_shortcut() -> RedirectResponse:
    """Quick shortcut to the Head-to-Head comparison workspace."""
    return RedirectResponse(url="/company/AAPL/vs/MSFT", status_code=302)


_PORTFOLIO_SAMPLE_TICKERS = ("AAPL", "MSFT", "NVDA", "AMZN", "ORCL")


@router.get("/portfolio", response_class=HTMLResponse)
def portfolio_analyzer(request: Request) -> HTMLResponse:
    """Portfolio Conviction & Concentration Analyzer.

    Enriches the user's Watchlist with SIC-derived sectors and 0ms-cached
    upcoming earnings dates (within 30 days). Falls back to a 5-stock sample
    starter list when the Watchlist is empty so first-time visitors can try
    the analyzer immediately.
    """
    from tickerlens.data.calendar import peeked_earnings_event
    from tickerlens.data.sic import sector_for_sic
    from tickerlens.models.company import Company
    from tickerlens.models.database import get_session

    def _upcoming_earnings(ticker: str | None) -> tuple[str | None, int | None]:
        if not ticker:
            return None, None
        ev = peeked_earnings_event(ticker)
        if ev and ev.earnings_date and ev.days_until is not None and 0 <= ev.days_until <= 30:
            return ev.earnings_date, ev.days_until
        return None, None

    watchlist = _svc.get_watchlist()
    holdings: list[dict] = []
    is_sample = False

    if watchlist:
        # Look up SIC codes for any row whose sector is not already populated.
        missing_ciks = [r.cik for r in watchlist if not r.sector]
        sic_by_cik: dict[str, str | None] = {}
        if missing_ciks:
            own_session = _svc._session is None
            db = _svc._session or get_session()
            try:
                rows = (
                    db.query(Company.cik, Company.sic)
                    .filter(Company.cik.in_(missing_ciks))
                    .all()
                )
                sic_by_cik = {cik: sic for cik, sic in rows}
            except Exception:
                sic_by_cik = {}
            finally:
                if own_session:
                    db.close()

        for row in watchlist:
            ticker = (row.ticker or row.cik).upper()
            sector = row.sector or sector_for_sic(sic_by_cik.get(row.cik)) or "Other"
            earnings_date, earnings_days = _upcoming_earnings(row.ticker)
            holdings.append(
                {
                    "ticker": ticker,
                    "name": row.name,
                    "sector": sector,
                    "last_price": row.last_price,
                    "target_price": row.target_price,
                    "upside_pct": row.upside_pct,
                    "signal": row.signal,
                    "in_buy_zone": bool(row.in_buy_zone),
                    "earnings_date": earnings_date,
                    "earnings_days": earnings_days,
                }
            )
    else:
        is_sample = True
        all_ranked, _sectors, _counts = _svc.get_rankings(lens="all")
        by_ticker = {s.ticker.upper(): s for s in all_ranked if s.ticker}
        sample_rows = [by_ticker[t] for t in _PORTFOLIO_SAMPLE_TICKERS if t in by_ticker]
        if not sample_rows:
            sample_rows = all_ranked[:5]
        for s in sample_rows:
            ticker = s.ticker.upper()
            earnings_date, earnings_days = _upcoming_earnings(ticker)
            holdings.append(
                {
                    "ticker": ticker,
                    "name": s.name,
                    "sector": s.sector or "Other",
                    "last_price": s.last_price,
                    "target_price": None,
                    "upside_pct": s.upside_pct,
                    "signal": s.signal,
                    "in_buy_zone": False,
                    "earnings_date": earnings_date,
                    "earnings_days": earnings_days,
                }
            )

    return templates.TemplateResponse(
        request=request,
        name="portfolio.html",
        context={
            "holdings": holdings,
            "is_sample": is_sample,
        },
    )


@router.get("/calendar", response_class=HTMLResponse)
def earnings_calendar(
    request: Request,
    filter: Literal["all", "watchlist"] = "all",
) -> HTMLResponse:
    """Earnings calendar view of upcoming reporting dates (PRD §4.5).

    Renders from the same in-memory earnings cache as the home strip and
    warms cache misses in the background. An HTMX request returns only the
    events fragment so the page can pick up dates that have landed.
    """
    events = _svc.get_cached_upcoming_earnings(
        watchlist_only=(filter == "watchlist")
    )
    template = (
        "partials/calendar_events.html"
        if request.headers.get("HX-Request")
        else "calendar.html"
    )
    return templates.TemplateResponse(
        request=request,
        name=template,
        context={
            "events": events,
            "filter": filter,
        },
    )


@router.get("/company/{ticker}/price-history")
def company_price_history(
    ticker: str,
    range: Literal["now", "1d", "1m", "6m", "ytd", "1y", "5y"] = "1y",
) -> JSONResponse:
    """TTL-cached historical or real-time intraday price series for Overview."""
    from tickerlens.data.yahoo import get_price_history

    pts = get_price_history(ticker.upper(), range_key=range)
    cache_hdr = "no-cache" if range in ("now", "1d") else "public, max-age=300"
    return JSONResponse(
        content={"ticker": ticker.upper(), "range": range, "points": pts},
        headers={"Cache-Control": cache_hdr},
    )


@router.get("/company/{ticker}", response_class=HTMLResponse)
def company_overview(
    request: Request, ticker: str, background_tasks: BackgroundTasks
) -> HTMLResponse:
    ticker = ticker.upper()
    try:
        overview = _svc.get_overview(ticker)
        # Stored company: render immediately (<50ms) and refresh quote + SEC
        # filings freshness post-response in BackgroundTasks.
        background_tasks.add_task(_svc.refresh_company_quote, ticker)
        background_tasks.add_task(_svc.refresh_financials_if_stale, ticker)
    except CompanyNotFoundError:
        # No local data yet — fetch on first visit
        try:
            _svc.fetch_and_persist(ticker, periods=8)
            _svc.enrich_company(ticker)
            overview = _svc.get_overview(ticker)
        except UnsupportedFilerError as exc:
            # Non-USD reporters / 20-F filers: the message is already
            # plain-language, so render it without the generic prefix.
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=404, detail=f"Could not fetch data for {ticker}: {exc}") from exc

    from tickerlens.data.calendar import peeked_earnings_event
    from tickerlens.data.yahoo import peeked_day_change_pct

    ev = peeked_earnings_event(ticker)
    next_earnings = (
        ev
        if (ev and ev.earnings_date and ev.days_until is not None and 0 <= ev.days_until <= 30)
        else None
    )

    return templates.TemplateResponse(
        request=request,
        name="company/overview.html",
        context={
            "overview": overview,
            "day_change_pct": peeked_day_change_pct(ticker),
            "next_earnings": next_earnings,
            "valuation": _svc.get_valuation(ticker),
            "signal_change": _svc.get_signal_change(ticker),
            "valuation_history": _svc.get_valuation_history(ticker, limit=8),
            "watching": _svc.is_watching(ticker),
            "note": _svc.get_watchlist_note(ticker),
            "tags": _svc.get_watchlist_tags(ticker),
            "target_price": _svc.get_watchlist_target(ticker),
            "also_trades_as": _svc.get_sibling_tickers(ticker),
            "peers": _svc.get_peers(ticker),
            "ai_analysis": _svc.get_ai_analysis(ticker),
            "dcf": _svc.get_dcf(ticker),
        },
    )


@router.post("/company/{ticker}/watch", response_class=HTMLResponse)
def watch_company(request: Request, ticker: str):
    """Pin a company to the watchlist. HTMX swaps the button or pins section in place."""
    ticker = ticker.upper()
    try:
        _svc.watch_ticker(ticker)
    except CompanyNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    from_home = request.query_params.get("next") == "home"
    from_rankings = request.query_params.get("next") == "rankings"
    if request.headers.get("HX-Request"):
        if from_home:
            return templates.TemplateResponse(
                request=request,
                name="partials/watchlist.html",
                context={
                    "watchlist": _svc.get_watchlist(),
                    "benchmarks": _svc.get_benchmarks(),
                },
            )
        if from_rankings:
            return templates.TemplateResponse(
                request=request,
                name="partials/ranking_watch_btn.html",
                context={"ticker": ticker, "watching": True},
            )
        return templates.TemplateResponse(
            request=request,
            name="partials/watch_button.html",
            context={"ticker": ticker, "watching": True},
        )
    return RedirectResponse(
        url="/" if from_home else ("/rankings" if from_rankings else f"/company/{ticker}"),
        status_code=303,
    )


@router.post("/company/{ticker}/watch/remove", response_class=HTMLResponse)
def unwatch_company(request: Request, ticker: str):
    """Remove a company from the watchlist.

    HTMX swaps the watch button in place; the home-page pin form passes
    ``?next=home`` so HTMX re-renders the pins section instead and plain
    form POSTs redirect back home.
    """
    ticker = ticker.upper()
    _svc.unwatch_ticker(ticker)
    from_home = request.query_params.get("next") == "home"
    from_rankings = request.query_params.get("next") == "rankings"
    if request.headers.get("HX-Request"):
        if from_home:
            return templates.TemplateResponse(
                request=request,
                name="partials/watchlist.html",
                context={
                    "watchlist": _svc.get_watchlist(),
                    "benchmarks": _svc.get_benchmarks(),
                },
            )
        if from_rankings:
            return templates.TemplateResponse(
                request=request,
                name="partials/ranking_watch_btn.html",
                context={"ticker": ticker, "watching": False},
            )
        return templates.TemplateResponse(
            request=request,
            name="partials/watch_button.html",
            context={"ticker": ticker, "watching": False},
        )
    return RedirectResponse(
        url="/" if from_home else ("/rankings" if from_rankings else f"/company/{ticker}"),
        status_code=303,
    )


@router.post("/company/{ticker}/watch/note", response_class=HTMLResponse)
async def save_watch_note(request: Request, ticker: str):
    """Save (or clear) the personal note on a watched company (PRD §4.6).

    HTMX swaps the note partial in place; plain form POSTs redirect back to
    the company page. 404 when the ticker is not on the watchlist. The form
    body is parsed directly (no python-multipart dependency — plain and
    HTMX forms both send application/x-www-form-urlencoded by default).
    """
    from urllib.parse import parse_qs

    ticker = ticker.upper()
    body = (await request.body()).decode("utf-8", "replace")
    note = parse_qs(body, keep_blank_values=True).get("note", [""])[0]
    try:
        saved = _svc.set_watchlist_note(ticker, note)
    except CompanyNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if request.headers.get("HX-Request"):
        return templates.TemplateResponse(
            request=request,
            name="partials/watch_note.html",
            context={"ticker": ticker, "note": saved},
        )
    return RedirectResponse(url=f"/company/{ticker}", status_code=303)


@router.post("/company/{ticker}/watch/tags", response_class=HTMLResponse)
async def save_watch_tags(request: Request, ticker: str):
    """Save (or clear) the tags on a watched company (PRD §4.6).

    Same contract as the note route: HTMX swaps the tags partial in place,
    plain form POSTs redirect back to the company page, 404 when the ticker
    is not on the watchlist. Tags arrive as one comma-separated field.
    """
    from urllib.parse import parse_qs

    ticker = ticker.upper()
    body = (await request.body()).decode("utf-8", "replace")
    tags = parse_qs(body, keep_blank_values=True).get("tags", [""])[0]
    try:
        saved = _svc.set_watchlist_tags(ticker, tags)
    except CompanyNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if request.headers.get("HX-Request"):
        return templates.TemplateResponse(
            request=request,
            name="partials/watch_tags.html",
            context={"ticker": ticker, "tags": saved},
        )
    return RedirectResponse(url=f"/company/{ticker}", status_code=303)


@router.post("/company/{ticker}/watch/target", response_class=HTMLResponse)
async def save_watch_target(request: Request, ticker: str):
    """Save (or clear) the personal buy-zone target entry price on a watched stock."""
    from urllib.parse import parse_qs

    ticker = ticker.upper()
    body = (await request.body()).decode("utf-8", "replace")
    raw = parse_qs(body, keep_blank_values=True).get("target_price", [""])[0].strip()
    parsed: float | None = None
    if raw:
        try:
            parsed = float(raw.lstrip("$").replace(",", ""))
        except ValueError:
            parsed = None
    try:
        saved = _svc.set_watchlist_target(ticker, parsed)
    except CompanyNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    from_home = request.query_params.get("next") == "home"
    if request.headers.get("HX-Request"):
        if from_home:
            return templates.TemplateResponse(
                request=request,
                name="partials/watchlist.html",
                context={
                    "watchlist": _svc.get_watchlist(),
                    "benchmarks": _svc.get_benchmarks(),
                },
            )
        try:
            last_price = _svc.get_overview(ticker).last_price
        except Exception:
            last_price = None
        return templates.TemplateResponse(
            request=request,
            name="partials/watch_target.html",
            context={
                "ticker": ticker,
                "target_price": saved,
                "last_price": last_price,
            },
        )
    return RedirectResponse(
        url="/" if from_home else f"/company/{ticker}", status_code=303
    )


@router.post("/watchlist/refresh", response_class=HTMLResponse)
def refresh_watchlist(request: Request):
    """Refresh Yahoo quotes for every watched company (PRD §4.6, slice 2).

    HTMX swaps the pins section in place; plain form POST redirects home.
    """
    _svc.refresh_watchlist_quotes()
    if request.headers.get("HX-Request"):
        return templates.TemplateResponse(
            request=request,
            name="partials/watchlist.html",
            context={
                "watchlist": _svc.get_watchlist(),
                "benchmarks": _svc.get_benchmarks(),
            },
        )
    return RedirectResponse(url="/", status_code=303)


@router.get("/company/{ticker}/detail", response_class=HTMLResponse)
def company_detail(
    request: Request,
    ticker: str,
    background_tasks: BackgroundTasks,
    granularity: Literal["quarterly", "yearly"] = "quarterly",
    quarter: str | None = None,
    year: int | None = None,
    chart_from: str | None = None,
    chart_to: str | None = None,
) -> HTMLResponse:
    ticker = ticker.upper()
    try:
        ctx = _svc.get_detail(
            ticker, granularity=granularity, selected_quarter=quarter, selected_year=year,
            chart_from=chart_from, chart_to=chart_to,
        )
        background_tasks.add_task(_svc.refresh_company_quote, ticker)
        background_tasks.add_task(_svc.refresh_financials_if_stale, ticker)
    except CompanyNotFoundError:
        try:
            _svc.fetch_and_persist(ticker, periods=8)
            _svc.enrich_company(ticker)
            ctx = _svc.get_detail(
                ticker, granularity=granularity, selected_quarter=quarter, selected_year=year,
                chart_from=chart_from, chart_to=chart_to,
            )
        except Exception as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    return templates.TemplateResponse(
        request=request,
        name="company/detail.html",
        context={
            "ctx": ctx,
            "also_trades_as": _svc.get_sibling_tickers(ticker),
            "peers": _svc.get_peers(ticker),
        },
    )


@router.get("/company/{ticker}/compare", response_class=HTMLResponse)
def company_compare(
    request: Request,
    ticker: str,
    period_a: str | None = None,
    period_b: str | None = None,
    preset: Literal["yoy", "qoq", "5y"] | None = None,
    mode: Literal["quarterly", "yearly"] = "quarterly",
    year_a: int | None = None,
    year_b: int | None = None,
) -> HTMLResponse:
    """Side-by-side compare of two quarters or two fiscal years (PRD §4.2)."""
    ticker = ticker.upper()
    try:
        ctx = _svc.get_compare(
            ticker, period_a=period_a, period_b=period_b, preset=preset,
            mode=mode, year_a=year_a, year_b=year_b,
        )
    except CompanyNotFoundError:
        try:
            _svc.fetch_and_persist(ticker, periods=8)
            _svc.enrich_company(ticker)
            ctx = _svc.get_compare(
                ticker, period_a=period_a, period_b=period_b, preset=preset,
                mode=mode, year_a=year_a, year_b=year_b,
            )
        except Exception as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
    return templates.TemplateResponse(
        request=request,
        name="company/compare.html",
        context={"ctx": ctx, "also_trades_as": _svc.get_sibling_tickers(ticker)},
    )


@router.get("/company/{ticker}/vs/{other}", response_class=HTMLResponse)
def company_vs(
    request: Request, ticker: str, other: str, background_tasks: BackgroundTasks
) -> HTMLResponse:
    """Side-by-side latest-quarter comparison of two companies (PRD §4.2).

    Either side is fetched on first visit when not stored yet; 404 when a
    ticker cannot be loaded at all.
    """
    ticker, other = ticker.upper(), other.upper()
    for t in (ticker, other):
        try:
            _svc.get_detail(t, backfill_disclosures=False)
        except CompanyNotFoundError:
            try:
                _svc.fetch_and_persist(t, periods=8)
                _svc.enrich_company(t)
            except UnsupportedFilerError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except Exception as exc:
                raise HTTPException(
                    status_code=404, detail=f"Could not fetch data for {t}: {exc}"
                ) from exc
    background_tasks.add_task(_svc.refresh_company_quote, ticker)
    background_tasks.add_task(_svc.refresh_company_quote, other)
    background_tasks.add_task(_svc.refresh_financials_if_stale, ticker)
    background_tasks.add_task(_svc.refresh_financials_if_stale, other)
    try:
        vs = _svc.get_company_vs(ticker, other)
    except CompanyNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return templates.TemplateResponse(
        request=request,
        name="company/vs.html",
        context={"vs": vs},
    )


@router.get("/company/{ticker}/detail/data", response_class=HTMLResponse)
def company_detail_data(
    request: Request,
    ticker: str,
    granularity: Literal["quarterly", "yearly"] = "quarterly",
    quarter: str | None = None,
    year: int | None = None,
    chart_from: str | None = None,
    chart_to: str | None = None,
) -> HTMLResponse:
    """HTMX endpoint — returns only the swappable data section of the detail page."""
    ticker = ticker.upper()
    try:
        ctx = _svc.get_detail(
            ticker, granularity=granularity, selected_quarter=quarter, selected_year=year,
            chart_from=chart_from, chart_to=chart_to,
        )
    except CompanyNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return templates.TemplateResponse(
        request=request,
        name="partials/detail_data.html",
        context={"ctx": ctx},
    )


@router.get("/company/{ticker}/detail/download")
def download_period_csv(
    request: Request,
    ticker: str,
    granularity: Literal["quarterly", "yearly"] = "quarterly",
    quarter: str | None = None,
    year: int | None = None,
) -> StreamingResponse:
    """Per-period CSV export of the selected period's financials (PRD §4.3 #7)."""
    ticker = ticker.upper()
    try:
        ctx = _svc.get_detail(
            ticker, granularity=granularity, selected_quarter=quarter, selected_year=year
        )
    except CompanyNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    payload = build_period_csv(ctx).encode("utf-8")
    return StreamingResponse(
        io.BytesIO(payload),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{download_filename(ctx)}"'},
    )


@router.get("/company/{ticker}/download/history.zip")
def download_history_zip(ticker: str) -> StreamingResponse:
    """Full-history ZIP of per-period CSVs (PRD §4.8, first slice).

    One ``{TICKER}/{TICKER}_{PERIOD}.csv`` per stored quarter. Synchronous,
    in-memory — fine at personal-use scale. CSV-only for now (no PDFs yet).
    """
    ticker = ticker.upper()
    try:
        zip_ticker, entries = _svc.get_history_zip_entries(ticker)
    except CompanyNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    payload = build_history_zip(zip_ticker, entries)
    return StreamingResponse(
        io.BytesIO(payload),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{zip_ticker}_history.zip"'},
    )


@router.get("/company/{ticker}/compare/download")
def download_compare_zip(
    ticker: str,
    period_a: str | None = None,
    period_b: str | None = None,
    preset: Literal["yoy", "qoq", "5y"] | None = None,
    mode: Literal["quarterly", "yearly"] = "quarterly",
    year_a: int | None = None,
    year_b: int | None = None,
) -> StreamingResponse:
    """Compare-view ZIP: both periods' CSVs + summary CSV (PRD §4.8, second slice).

    Mirrors the compare page's parameters so the archive matches the screen.
    """
    ticker = ticker.upper()
    try:
        zip_ticker, entries = _svc.get_compare_zip_entries(
            ticker,
            period_a=period_a,
            period_b=period_b,
            preset=preset,
            mode=mode,
            year_a=year_a,
            year_b=year_b,
        )
    except CompanyNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    payload = build_history_zip(zip_ticker, entries)
    return StreamingResponse(
        io.BytesIO(payload),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{zip_ticker}_compare.zip"'},
    )
@router.get("/company/{ticker}/download/range.zip")
def download_range_zip(
    ticker: str,
    chart_from: str | None = None,
    chart_to: str | None = None,
) -> StreamingResponse:
    """Range-view ZIP: per-quarter CSVs for the chart window + summary CSV.

    Mirrors the detail view's ``chart_from``/``chart_to`` range selectors
    (PRD §4.8, third slice) so the archive matches the chart on screen.
    """
    ticker = ticker.upper()
    try:
        zip_ticker, entries = _svc.get_range_zip_entries(
            ticker, chart_from=chart_from, chart_to=chart_to
        )
    except CompanyNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    payload = build_history_zip(zip_ticker, entries)
    return StreamingResponse(
        io.BytesIO(payload),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{zip_ticker}_range.zip"'},
    )


@router.get("/company/{ticker}/download/year.zip")
def download_year_zip(
    ticker: str,
    year: int | None = None,
) -> StreamingResponse:
    """Single-year ZIP: per-quarter CSVs for one fiscal year + summary CSV.

    ``year`` is a fiscal year (e.g. 2025); an unknown year falls back to the
    latest stored fiscal year (PRD §4.8, fourth slice).
    """
    ticker = ticker.upper()
    try:
        zip_ticker, resolved_year, entries = _svc.get_year_zip_entries(
            ticker, year=year
        )
    except CompanyNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    payload = build_history_zip(zip_ticker, entries)
    return StreamingResponse(
        io.BytesIO(payload),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{zip_ticker}_year_FY{resolved_year}.zip"'
        },
    )


@router.get("/company/{ticker}/tearsheet", response_class=HTMLResponse)
def company_tearsheet(request: Request, ticker: str) -> HTMLResponse:
    """Printable institutional research tearsheet / PDF export (PRD §4.8, §5.5)."""
    import datetime as dt

    ticker = ticker.upper()
    # Refresh quote so prices never lag (never raises; no-op when cache fresh).
    _svc.refresh_company_quote(ticker)
    # Refresh XBRL financials when a newer 10-Q/10-K was filed since our last
    # pull (never raises; no-op when the filings check TTL hasn't expired).
    _svc.refresh_financials_if_stale(ticker)
    try:
        overview = _svc.get_overview(ticker)
        detail = _svc.get_detail(ticker)
        val = _svc.get_valuation(ticker)
    except CompanyNotFoundError:
        try:
            _svc.fetch_and_persist(ticker, periods=8)
            _svc.enrich_company(ticker)
            overview = _svc.get_overview(ticker)
            detail = _svc.get_detail(ticker)
            val = _svc.get_valuation(ticker)
        except UnsupportedFilerError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=404, detail=f"Could not load {ticker}: {exc}") from exc

    now_utc = dt.datetime.now(dt.timezone.utc).strftime("%B %d, %Y at %H:%M UTC")

    return templates.TemplateResponse(
        request=request,
        name="company/tearsheet.html",
        context={
            "overview": overview,
            "detail": detail,
            "valuation": val,
            "rows": _svc.get_stored_quarters(ticker),
            "ai_analysis": _svc.get_ai_analysis(ticker),
            "as_of_date": now_utc,
        },
    )


@router.get("/company/{ticker}/news", response_class=HTMLResponse)
def company_news(request: Request, ticker: str) -> HTMLResponse:
    """Latest headlines for a company (Google News RSS). HTMX-lazy partial.

    Fetched after the overview page renders so a slow news feed never
    blocks the page; returns an empty-state message (never an error) when
    the feed is unreachable.
    """
    ticker = ticker.upper()
    return templates.TemplateResponse(
        request=request,
        name="partials/news.html",
        context={"ticker": ticker, "news": get_company_news(ticker, company_name=_stored_company_name(ticker))},
    )


def _stored_company_name(ticker: str) -> str | None:
    """Company name for the ticker from the local DB, or None. Never raises."""
    try:
        from tickerlens.models.company import Company
        from tickerlens.models.database import get_session

        with get_session() as db:
            row = db.query(Company.name).filter(Company.ticker == ticker).first()
            return row[0] if row else None
    except Exception:
        return None


@router.get("/api/search")
def api_search(q: str = "") -> dict:
    """Autocomplete suggestions for the search combobox (PRD §4.10).

    Matches ticker and company name with ranked suggestions; the client
    navigates to ``/company/{ticker}``, which resolves the CIK live.
    """
    entries = get_search_entries(_svc.edgar_client)
    return {"results": [r.model_dump() for r in search_companies(q, entries)]}


@router.post("/company/{ticker}/refresh", response_class=HTMLResponse)
def refresh_company(request: Request, ticker: str) -> HTMLResponse:
    """Re-fetch EDGAR data and enrich from Yahoo + Wikipedia."""
    ticker = ticker.upper()
    try:
        _svc.fetch_and_persist(ticker, periods=8)
        # A recent "exhibit had nothing" stamp must not block a deliberate
        # Refresh. Page views keep the stamp and skip the crawl.
        _svc.enrich_company(ticker, force_disclosure_recrawl=True)
        overview = _svc.get_overview(ticker)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    from tickerlens.data.calendar import peeked_earnings_event
    from tickerlens.data.yahoo import peeked_day_change_pct

    ev = peeked_earnings_event(ticker)
    next_earnings = (
        ev
        if (ev and ev.earnings_date and ev.days_until is not None and 0 <= ev.days_until <= 30)
        else None
    )

    return templates.TemplateResponse(
        request=request,
        name="company/overview.html",
        context={
            "overview": overview,
            "day_change_pct": peeked_day_change_pct(ticker),
            "next_earnings": next_earnings,
            "valuation": _svc.get_valuation(ticker),
            "signal_change": _svc.get_signal_change(ticker),
            "watching": _svc.is_watching(ticker),
            "note": _svc.get_watchlist_note(ticker),
            "tags": _svc.get_watchlist_tags(ticker),
            "target_price": _svc.get_watchlist_target(ticker),
            "also_trades_as": _svc.get_sibling_tickers(ticker),
            "peers": _svc.get_peers(ticker),
            "ai_analysis": _svc.get_ai_analysis(ticker),
        },
    )
