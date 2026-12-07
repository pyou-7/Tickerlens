"""Hermetic tests for Feature 1: Portfolio Conviction & Concentration Analyzer (/portfolio)."""

from __future__ import annotations

import datetime as dt
import json
import re
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from tickerlens.data.calendar import EarningsEvent
from tickerlens.main import app
from tickerlens.models.base import Base
from tickerlens.models.company import Company
from tickerlens.models.quarterly_financial import QuarterlyFinancial
from tickerlens.routes import company as company_routes
from tickerlens.services.financials import FinancialsService


def _extract_holdings_json(html: str) -> list[dict]:
    match = re.search(
        r'<script id="portfolio-holdings-data" type="application/json">(.*?)</script>',
        html,
        re.DOTALL,
    )
    assert match is not None, "Missing #portfolio-holdings-data JSON payload"
    return json.loads(match.group(1))


@pytest.fixture
def isolated_portfolio_env(monkeypatch):
    """In-memory SQLite DB seeded with 5 starter companies across distinct SIC sectors."""
    monkeypatch.delenv("TICKERLENS_PASSCODE", raising=False)
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    session = SessionLocal()

    seeded = [
        ("0000320193", "AAPL", "Apple Inc.", "3571", 190.0, 2_900e9, 90e9, 24e9, 1.55),
        ("0000789019", "MSFT", "Microsoft Corp.", "7372", 420.0, 3_100e9, 62e9, 22e9, 2.95),
        ("0001045810", "NVDA", "NVIDIA Corp.", "3674", 135.0, 3_300e9, 35e9, 19e9, 0.78),
        ("0001018724", "AMZN", "Amazon.com Inc.", "5961", 210.0, 2_200e9, 155e9, 15e9, 1.40),
        ("0001341439", "ORCL", "Oracle Corp.", "7372", 175.0, 480e9, 14e9, 3.2e9, 1.15),
    ]
    cik_map: dict[str, str] = {}
    for cik, ticker, name, sic, price, mcap, rev0, ni0, eps0 in seeded:
        cik_map[ticker] = cik
        session.add(
            Company(
                cik=cik,
                ticker=ticker,
                name=name,
                sic=sic,
                last_price=price,
                market_cap=mcap,
            )
        )
        for i in range(4):
            end_date = dt.date(2025, 3 * (i + 1), 28)
            session.add(
                QuarterlyFinancial(
                    cik=cik,
                    fiscal_year=2025,
                    fiscal_period=f"Q{i + 1}",
                    period_end=end_date,
                    revenue=rev0 + i * (rev0 * 0.04),
                    net_income=ni0 + i * (ni0 * 0.04),
                    eps_diluted=eps0 + i * 0.05,
                    free_cash_flow=ni0 * 0.95,
                    total_assets=mcap * 0.15,
                    total_liabilities=mcap * 0.08,
                    total_equity=mcap * 0.07,
                    cash_and_equivalents=mcap * 0.02,
                )
            )
    session.commit()

    svc = FinancialsService(session=session)
    with (
        patch.object(company_routes, "_svc", svc),
        patch("tickerlens.services.financials._resolve_cik", side_effect=lambda _c, t: cik_map[t.upper()]),
        patch.object(svc, "refresh_company_quote", return_value=None),
        patch.object(svc, "refresh_financials_if_stale", return_value=None),
        patch("tickerlens.services.financials.peeked_quote", return_value=None),
        patch("tickerlens.data.calendar.peeked_earnings_event", return_value=None),
    ):
        yield svc, TestClient(app)

    session.close()


def test_portfolio_sample_mode_when_watchlist_empty(isolated_portfolio_env):
    _svc, client = isolated_portfolio_env

    # Home page has no watchlist, so Portfolio check link should not appear in watchlist partial
    home = client.get("/")
    assert home.status_code == 200
    assert "Portfolio check →" not in home.text

    # /portfolio falls back to the 5-stock sample starter list
    resp = client.get("/portfolio")
    assert resp.status_code == 200
    assert "Portfolio Check" in resp.text
    assert "Sample starter portfolio" in resp.text
    assert "tickerlens_alloc" in resp.text
    assert "Equal Weight" in resp.text
    assert "Sector Exposure" in resp.text

    holdings = _extract_holdings_json(resp.text)
    assert [h["ticker"] for h in holdings] == ["AAPL", "MSFT", "NVDA", "AMZN", "ORCL"]
    sectors_by_ticker = {h["ticker"]: h["sector"] for h in holdings}
    assert sectors_by_ticker["MSFT"] == "Technology"
    assert sectors_by_ticker["ORCL"] == "Technology"
    assert sectors_by_ticker["AMZN"] == "Retail Trade"
    assert sectors_by_ticker["AAPL"] == "Manufacturing"


def test_portfolio_watched_stocks_with_sector_buy_zone_and_earnings(isolated_portfolio_env):
    svc, client = isolated_portfolio_env
    svc.watch_ticker("AAPL")
    svc.watch_ticker("MSFT")
    # Put AAPL in buy zone (target $205 > last_price $190)
    svc.set_watchlist_target("AAPL", 205.0)

    # Watchlist on home page shows quiet "Portfolio check →" link next to Refresh
    home = client.get("/")
    assert home.status_code == 200
    assert 'href="/portfolio"' in home.text
    assert "Portfolio check →" in home.text

    def fake_earnings(ticker: str):
        if ticker == "AAPL":
            return EarningsEvent(
                ticker="AAPL",
                company_name="Apple Inc.",
                earnings_date="2026-12-20",
                days_until=13,
                eps_estimate_avg=2.10,
                revenue_estimate_avg=120e9,
                dividend_date=None,
                ex_dividend_date=None,
            )
        if ticker == "MSFT":
            # More than 30 days away — should be excluded from 30d window
            return EarningsEvent(
                ticker="MSFT",
                company_name="Microsoft Corp.",
                earnings_date="2027-01-28",
                days_until=52,
                eps_estimate_avg=3.20,
                revenue_estimate_avg=70e9,
                dividend_date=None,
                ex_dividend_date=None,
            )
        return None

    with patch("tickerlens.data.calendar.peeked_earnings_event", side_effect=fake_earnings):
        resp = client.get("/portfolio")

    assert resp.status_code == 200
    assert "Portfolio Check" in resp.text
    assert "Sample starter portfolio" not in resp.text
    assert "2026-12-20" in resp.text
    assert "13d" in resp.text
    assert "2027-01-28" not in resp.text
    assert "In Buy Zone" in resp.text
    assert "financialmodelingprep.com/image-stock/AAPL.png" in resp.text
    assert "financialmodelingprep.com/image-stock/MSFT.png" in resp.text

    holdings = _extract_holdings_json(resp.text)
    by_ticker = {h["ticker"]: h for h in holdings}
    assert set(by_ticker.keys()) == {"AAPL", "MSFT"}
    assert by_ticker["AAPL"]["sector"] == "Manufacturing"
    assert by_ticker["AAPL"]["in_buy_zone"] is True
    assert by_ticker["AAPL"]["earnings_date"] == "2026-12-20"
    assert by_ticker["AAPL"]["earnings_days"] == 13
    assert by_ticker["MSFT"]["sector"] == "Technology"
    assert by_ticker["MSFT"]["in_buy_zone"] is False
    assert by_ticker["MSFT"]["earnings_date"] is None
