"""Regression tests for Dec 7–12 routes, Market Pulse, and 5-tab navigation.

Locks the unauthenticated passcode-gate surface for ``/rankings``,
``/rankings/refresh``, ``/compare``, and ``/portfolio``, plus the home-page
Market Pulse strip and the desktop / mobile nav links in ``base.html``.
Home-page cases stub ``routes.company._svc`` so the suite stays offline.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from tickerlens.config import get_settings
from tickerlens.main import app
from tickerlens.routes import company as company_routes
from tickerlens.services.financials import RankedStock

PASSCODE = "test-passcode-123"

_NAV_HREFS = ("/", "/rankings", "/compare", "/portfolio", "/calendar")

_PULSE_COUNTS: dict[str, int] = {
    "undervalued": 2,
    "overvalued": 1,
    "quality": 4,
    "growth": 0,
    "margins": 0,
    "all": 4,
}


def _offline(*_args: object, **_kwargs: object) -> None:
    raise AssertionError("new-route regression test must not reach the network")


def _assert_no_auth_cookie(response: Response) -> None:
    assert "tickerlens_auth" not in response.headers.get("set-cookie", "")


def _ranked(ticker: str, upside_pct: float) -> RankedStock:
    return RankedStock(
        cik="0000000001",
        ticker=ticker,
        name=f"{ticker} Inc.",
        upside_pct=upside_pct,
    )


def _pulse_rankings() -> list[RankedStock]:
    """Four names whose upsides have a known median of +2.5%."""
    return [
        _ranked("AAA", 20.0),
        _ranked("BBB", 10.0),
        _ranked("CCC", -5.0),
        _ranked("DDD", -15.0),
    ]


def _stub_home_svc(
    monkeypatch: pytest.MonkeyPatch,
    get_rankings: Callable[..., Any],
) -> MagicMock:
    """Replace the route service so ``GET /`` never touches DB or network."""
    mock_svc = MagicMock()
    mock_svc.warm_tracked_quotes.return_value = None
    mock_svc.get_watchlist.return_value = []
    mock_svc.get_benchmarks.return_value = []
    mock_svc.get_popular_stocks.return_value = []
    mock_svc.get_cached_upcoming_earnings.return_value = []
    mock_svc.get_rankings.side_effect = get_rankings
    monkeypatch.setattr(company_routes, "_svc", mock_svc)
    return mock_svc


def _desktop_nav(html: str) -> str:
    start = html.index('class="hidden sm:flex items-center gap-1"')
    end = html.index("</div>", start)
    return html[start:end]


def _mobile_nav(html: str) -> str:
    start = html.index('aria-label="Mobile navigation"')
    end = html.index("</nav>", start)
    return html[start:end]


@pytest.fixture
def gated_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """Gate on. EDGAR and the earnings calendar cannot reach the network."""
    monkeypatch.setenv("TICKERLENS_PASSCODE", PASSCODE)
    monkeypatch.setenv("EDGAR_USER_AGENT", "Tickerlens Personal test@example.com")
    get_settings.cache_clear()
    monkeypatch.setattr(
        "tickerlens.data.edgar.EdgarClient.company_tickers",
        lambda self: {
            "0": {"ticker": "AAPL", "cik_str": 320193, "title": "Apple Inc."},
        },
    )
    monkeypatch.setattr("tickerlens.data.edgar.EdgarClient.fetch_json", _offline)
    monkeypatch.setattr(
        "tickerlens.data.calendar.default_calendar_cache._fetch_fn",
        _offline,
    )
    monkeypatch.setattr(
        "tickerlens.services.financials.FinancialsService.get_upcoming_earnings",
        lambda self, watchlist_only=False, session=None: [],
    )
    monkeypatch.setattr(
        "tickerlens.services.financials.FinancialsService.get_cached_upcoming_earnings",
        lambda self, watchlist_only=False, session=None: [],
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client
    get_settings.cache_clear()


@pytest.fixture
def open_home_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """Gate off. Callers stub ``_svc`` before requesting ``GET /``."""
    monkeypatch.delenv("TICKERLENS_PASSCODE", raising=False)
    monkeypatch.setenv("EDGAR_USER_AGENT", "Tickerlens Personal test@example.com")
    get_settings.cache_clear()
    monkeypatch.setattr("tickerlens.data.edgar.EdgarClient.fetch_json", _offline)
    monkeypatch.setattr(
        "tickerlens.data.calendar.default_calendar_cache._fetch_fn",
        _offline,
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client
    get_settings.cache_clear()


# ── Passcode gate: unauthenticated new routes ────────────────────────────────


def test_unauthenticated_rankings_redirects_with_next(
    gated_client: TestClient,
) -> None:
    resp = gated_client.get("/rankings", follow_redirects=False)
    assert resp.status_code == 307
    assert resp.headers["location"] == "/login?next=%2Frankings"
    _assert_no_auth_cookie(resp)

    page = gated_client.get(resp.headers["location"])
    assert page.status_code == 200
    assert 'name="next" value="/rankings"' in page.text


def test_unauthenticated_rankings_next_keeps_lens_query(
    gated_client: TestClient,
) -> None:
    resp = gated_client.get("/rankings?lens=undervalued", follow_redirects=False)
    assert resp.status_code == 307
    assert resp.headers["location"] == "/login?next=%2Frankings%3Flens%3Dundervalued"
    _assert_no_auth_cookie(resp)

    page = gated_client.get(resp.headers["location"])
    assert page.status_code == 200
    assert 'name="next" value="/rankings?lens=undervalued"' in page.text


def test_unauthenticated_compare_redirects_with_next(
    gated_client: TestClient,
) -> None:
    resp = gated_client.get("/compare", follow_redirects=False)
    assert resp.status_code == 307
    assert resp.headers["location"] == "/login?next=%2Fcompare"
    _assert_no_auth_cookie(resp)

    page = gated_client.get(resp.headers["location"])
    assert page.status_code == 200
    assert 'name="next" value="/compare"' in page.text


def test_unauthenticated_portfolio_redirects_with_next(
    gated_client: TestClient,
) -> None:
    resp = gated_client.get("/portfolio", follow_redirects=False)
    assert resp.status_code == 307
    assert resp.headers["location"] == "/login?next=%2Fportfolio"
    _assert_no_auth_cookie(resp)

    page = gated_client.get(resp.headers["location"])
    assert page.status_code == 200
    assert 'name="next" value="/portfolio"' in page.text


def test_unauthenticated_rankings_refresh_cannot_bypass_gate(
    gated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _must_not_refresh(*_args: object, **_kwargs: object) -> int:
        raise AssertionError("POST /rankings/refresh must not bypass the passcode gate")

    monkeypatch.setattr(
        company_routes._svc,
        "refresh_universe_prices",
        _must_not_refresh,
    )
    resp = gated_client.post("/rankings/refresh", follow_redirects=False)
    assert resp.status_code == 307
    assert resp.headers["location"].startswith("/login")
    assert resp.headers["location"] == "/login?next=%2Frankings%2Frefresh"
    _assert_no_auth_cookie(resp)


# ── Home Market Pulse and 5-tab navigation (gate off) ────────────────────────


def test_home_market_pulse_renders_tracked_counts_and_median(
    open_home_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    items = _pulse_rankings()

    def _get_rankings(
        lens: str = "undervalued",
        sector: str | None = None,
        limit: int | None = None,
        session: object | None = None,
    ) -> tuple[list[RankedStock], list[str], dict[str, int]]:
        if lens == "all":
            return items, [], dict(_PULSE_COUNTS)
        return [], [], dict(_PULSE_COUNTS)

    mock_svc = _stub_home_svc(monkeypatch, _get_rankings)
    resp = open_home_client.get("/")
    assert resp.status_code == 200
    assert "4 tracked" in resp.text
    assert "2 undervalued" in resp.text
    assert "1 overvalued" in resp.text
    assert "Median +2.5%" in resp.text
    mock_svc.get_rankings.assert_any_call(lens="all")


def test_home_market_pulse_degrades_when_rankings_raise(
    open_home_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("rankings unavailable")

    _stub_home_svc(monkeypatch, _boom)
    resp = open_home_client.get("/")
    assert resp.status_code == 200
    assert "Research any public company." in resp.text
    assert "Median " not in resp.text
    assert " tracked" not in resp.text


def test_base_nav_includes_five_primary_destinations(
    open_home_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _empty_rankings(
        lens: str = "undervalued",
        sector: str | None = None,
        limit: int | None = None,
        session: object | None = None,
    ) -> tuple[list[RankedStock], list[str], dict[str, int]]:
        return [], [], dict(_PULSE_COUNTS)

    _stub_home_svc(monkeypatch, _empty_rankings)
    resp = open_home_client.get("/")
    assert resp.status_code == 200

    desktop = _desktop_nav(resp.text)
    mobile = _mobile_nav(resp.text)
    for href in _NAV_HREFS:
        assert f'href="{href}"' in desktop, href
        assert f'href="{href}"' in mobile, href
    assert "grid-cols-5" in resp.text
