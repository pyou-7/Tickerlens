"""GET /calendar renders from the earnings cache and fills misses in the background.

Yahoo is stubbed. The route must not call it on the request thread.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from tickerlens.data.calendar import CalendarCache, EarningsEvent
from tickerlens.main import app
from tickerlens.models.base import Base
from tickerlens.models.company import Company
from tickerlens.models.watchlist import WatchlistEntry
from tickerlens.services.financials import FinancialsService


def _event(
    ticker: str,
    earnings_date: str | None = "2027-01-28",
    days_until: int | None = 57,
) -> EarningsEvent:
    return EarningsEvent(
        ticker=ticker,
        company_name=None,
        earnings_date=earnings_date,
        days_until=days_until,
        eps_estimate_avg=1.25,
        revenue_estimate_avg=None,
        dividend_date=None,
        ex_dividend_date=None,
    )


def _wait_for_warmer(cal_mod, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while cal_mod._earn_warming and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not cal_mod._earn_warming


@pytest.fixture
def offline_calendar(monkeypatch: pytest.MonkeyPatch):
    """Two tracked companies, a private earnings cache, and no live Yahoo."""
    import tickerlens.data.calendar as cal_mod

    # StaticPool keeps one shared connection. A plain :memory: URL would
    # give every session its own empty database.
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    db = factory()
    for cik, ticker, name in (
        ("0000320193", "AAPL", "Apple Inc."),
        ("0000789019", "MSFT", "Microsoft Corp"),
    ):
        company = Company()
        company.cik = cik
        company.ticker = ticker
        company.name = name
        db.add(company)
    db.commit()
    db.close()

    monkeypatch.setattr("tickerlens.services.financials.get_session", factory)
    monkeypatch.setattr(cal_mod, "_earn_warming", False)

    def _forbid_sync(*_args: object, **_kwargs: object) -> list[EarningsEvent]:
        raise AssertionError("calendar route must not fetch Yahoo synchronously")

    monkeypatch.setattr(FinancialsService, "get_upcoming_earnings", _forbid_sync)

    yield SimpleNamespace(factory=factory, cal=cal_mod, monkeypatch=monkeypatch)
    _wait_for_warmer(cal_mod)


def _client() -> TestClient:
    client = TestClient(app)
    client.get("/healthz")
    return client


def test_calendar_returns_without_calling_yahoo_synchronously(
    offline_calendar,
) -> None:
    """Cached dates render immediately; a slow miss does not hold the response."""
    calls: list[str] = []

    def fetch(ticker: str, name: str | None = None) -> EarningsEvent:
        calls.append(ticker)
        if ticker == "AAPL":
            return _event(ticker, earnings_date="2027-01-28", days_until=57)
        time.sleep(0.4)
        return _event(ticker, earnings_date="2027-03-15", days_until=100)

    cache = CalendarCache(ttl_seconds=3600, fetch_fn=fetch)
    cache.get("AAPL")  # the one date already on hand
    calls.clear()
    offline_calendar.monkeypatch.setattr(
        offline_calendar.cal, "default_calendar_cache", cache
    )

    client = _client()
    started = time.perf_counter()
    resp = client.get("/calendar")
    elapsed = time.perf_counter() - started

    assert resp.status_code == 200
    assert elapsed < 0.3
    assert "Earnings Calendar" in resp.text
    assert "AAPL" in resp.text
    assert "MSFT" in resp.text
    assert "Apple Inc." in resp.text
    assert "2027-01-28" in resp.text
    assert "2027-03-15" not in resp.text
    assert "updating dates" in resp.text
    assert 'hx-get="/calendar?filter=all"' in resp.text
    assert 'hx-trigger="every 4s"' in resp.text
    # The fetch may have started on the warmer thread; it must not have finished.
    assert calls == [] or calls == ["MSFT"]

    _wait_for_warmer(offline_calendar.cal)
    assert calls == ["MSFT"]
    peeked = cache.peek("MSFT")
    assert peeked is not None
    assert peeked.earnings_date == "2027-03-15"

    again = client.get("/calendar")
    assert again.status_code == 200
    assert "2027-03-15" in again.text
    assert "2027-01-28" in again.text
    assert "updating dates" not in again.text
    assert "hx-trigger" not in again.text
    assert "Scheduled Date" in again.text
    assert "AAPL" in again.text and "MSFT" in again.text


def test_calendar_htmx_fragment_picks_up_dates_without_the_page_shell(
    offline_calendar,
) -> None:
    release = threading.Event()

    def fetch(ticker: str, name: str | None = None) -> EarningsEvent:
        release.wait(2)
        return _event(ticker, earnings_date="2027-03-15", days_until=100)

    cache = CalendarCache(ttl_seconds=3600, fetch_fn=fetch)
    offline_calendar.monkeypatch.setattr(
        offline_calendar.cal, "default_calendar_cache", cache
    )
    client = _client()

    cold = client.get("/calendar", headers={"HX-Request": "true"})
    assert cold.status_code == 200
    assert "<html" not in cold.text.lower()
    assert "Earnings Calendar" not in cold.text
    assert "AAPL" in cold.text and "MSFT" in cold.text
    assert "updating dates" in cold.text
    assert "2027-03-15" not in cold.text

    release.set()
    _wait_for_warmer(offline_calendar.cal)
    warm = client.get("/calendar", headers={"HX-Request": "true"})
    assert warm.status_code == 200
    assert "2027-03-15" in warm.text
    assert "updating dates" not in warm.text
    assert "<html" not in warm.text.lower()


def test_cached_missing_date_is_not_marked_updating(offline_calendar) -> None:
    """A stored 'no date' stays TBD, with the same table and no updating note."""

    def fetch(ticker: str, name: str | None = None) -> EarningsEvent:
        raise AssertionError("warm cache must not fetch")

    cache = CalendarCache(ttl_seconds=3600, fetch_fn=fetch)
    cache._cache["AAPL"] = (time.monotonic(), _event("AAPL", earnings_date=None, days_until=None))
    cache._cache["MSFT"] = (time.monotonic(), _event("MSFT", earnings_date=None, days_until=None))
    offline_calendar.monkeypatch.setattr(
        offline_calendar.cal, "default_calendar_cache", cache
    )

    resp = _client().get("/calendar")
    assert resp.status_code == 200
    assert "AAPL" in resp.text and "MSFT" in resp.text
    assert "TBD / Pending" in resp.text
    assert "updating dates" not in resp.text
    assert "Scheduled Date" in resp.text
    assert "EPS Consensus" in resp.text


def test_calendar_yahoo_errors_do_not_break_the_page(offline_calendar) -> None:
    def fetch(ticker: str, name: str | None = None) -> EarningsEvent:
        raise RuntimeError("yahoo down")

    cache = CalendarCache(ttl_seconds=3600, fetch_fn=fetch)
    offline_calendar.monkeypatch.setattr(
        offline_calendar.cal, "default_calendar_cache", cache
    )
    client = _client()
    resp = client.get("/calendar")
    assert resp.status_code == 200
    assert "AAPL" in resp.text and "MSFT" in resp.text
    assert "updating dates" in resp.text

    _wait_for_warmer(offline_calendar.cal)
    again = client.get("/calendar")
    assert again.status_code == 200
    assert "AAPL" in again.text and "MSFT" in again.text
    assert "Earnings Calendar" in again.text


def test_calendar_yahoo_timeout_does_not_block_or_break_the_page(
    offline_calendar,
) -> None:
    """A hung Yahoo calendar read is bounded in the background and the page stays up."""
    release = threading.Event()
    offline_calendar.monkeypatch.setattr(offline_calendar.cal, "_TIMEOUT_SECONDS", 0.3)

    class _HangTicker:
        def __init__(self, symbol: str) -> None:
            self.symbol = symbol

        @property
        def calendar(self) -> dict:
            release.wait(3)
            return {}

    offline_calendar.monkeypatch.setattr(
        offline_calendar.cal, "yf", SimpleNamespace(Ticker=_HangTicker)
    )
    cache = CalendarCache(ttl_seconds=3600)
    offline_calendar.monkeypatch.setattr(
        offline_calendar.cal, "default_calendar_cache", cache
    )
    client = _client()
    try:
        started = time.perf_counter()
        resp = client.get("/calendar")
        elapsed = time.perf_counter() - started
        assert resp.status_code == 200
        assert elapsed < 0.25
        assert "AAPL" in resp.text and "MSFT" in resp.text
        assert "updating dates" in resp.text
    finally:
        release.set()

    _wait_for_warmer(offline_calendar.cal)
    again = client.get("/calendar")
    assert again.status_code == 200
    assert "AAPL" in again.text and "MSFT" in again.text
    assert "TBD / Pending" in again.text
    assert "updating dates" not in again.text
    assert cache.peek("AAPL") is not None
    assert cache.peek("MSFT") is not None


def test_company_names_with_backslashes_or_apostrophes_stay_filterable(
    offline_calendar,
) -> None:
    """A name like US BANCORP \\DE\\ must not break the Alpine filter expression.

    The old single-quoted interpolation left a trailing backslash that ate the
    closing quote, so that row never hid. JSON encoding keeps the expression
    valid for the client-side ticker/name filter.
    """
    db = offline_calendar.factory()
    usb = Company()
    usb.cik = "0000036104"
    usb.ticker = "USB"
    usb.name = "US BANCORP \\DE\\"
    campbell = Company()
    campbell.cik = "0000016732"
    campbell.ticker = "CPB"
    campbell.name = "CAMPBELL'S Co"
    db.add(usb)
    db.add(campbell)
    db.commit()
    db.close()

    cache = CalendarCache(
        ttl_seconds=3600,
        fetch_fn=lambda ticker, name=None: _event(ticker),
    )
    offline_calendar.monkeypatch.setattr(
        offline_calendar.cal, "default_calendar_cache", cache
    )
    resp = _client().get("/calendar")
    assert resp.status_code == 200
    assert '&#34;USB&#34;' in resp.text
    assert '&#34;US BANCORP \\\\DE\\\\&#34;' in resp.text
    assert '&#34;CAMPBELL\\u0027S Co&#34;' in resp.text
    assert "matches('USB'" not in resp.text
    _wait_for_warmer(offline_calendar.cal)


def test_watchlist_filter_still_limits_the_companies(offline_calendar) -> None:
    db = offline_calendar.factory()
    db.add(WatchlistEntry(cik="0000320193"))
    db.commit()
    db.close()

    def fetch(ticker: str, name: str | None = None) -> EarningsEvent:
        return _event(ticker)

    cache = CalendarCache(ttl_seconds=3600, fetch_fn=fetch)
    offline_calendar.monkeypatch.setattr(
        offline_calendar.cal, "default_calendar_cache", cache
    )
    client = _client()
    resp = client.get("/calendar?filter=watchlist")
    assert resp.status_code == 200
    assert "AAPL" in resp.text
    assert "MSFT" not in resp.text

    _wait_for_warmer(offline_calendar.cal)
    settled = client.get("/calendar?filter=watchlist")
    assert "AAPL" in settled.text
    assert "MSFT" not in settled.text
    assert "2027-01-28" in settled.text
    assert "updating dates" not in settled.text
