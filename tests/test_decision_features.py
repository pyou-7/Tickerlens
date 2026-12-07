"""Hermetic tests for Buy Zone targets, revenue sparklines, Head-to-Head scorecard, and nav."""

from __future__ import annotations

import datetime as dt
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from tickerlens.main import app
from tickerlens.models.base import Base
from tickerlens.models.company import Company
from tickerlens.models.quarterly_financial import QuarterlyFinancial
from tickerlens.routes import company as company_routes
from tickerlens.services.financials import FinancialsService, WatchlistRow


@pytest.fixture
def isolated_env(monkeypatch):
    """In-memory SQLite DB with two seeded companies (AAPL, MSFT) and quarterly financials."""
    monkeypatch.delenv("TICKERLENS_PASSCODE", raising=False)
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    session = SessionLocal()

    aapl = Company(
        cik="0000320193",
        ticker="AAPL",
        name="Apple Inc.",
        last_price=190.0,
        market_cap=2_900_000_000_000.0,
    )
    msft = Company(
        cik="0000789019",
        ticker="MSFT",
        name="Microsoft Corp.",
        last_price=420.0,
        market_cap=3_100_000_000_000.0,
    )
    session.add_all([aapl, msft])

    # Seed 4 quarters each so valuation, AI analysis, and sparklines compute cleanly.
    for i in range(4):
        end_date = dt.date(2025, 3 * (i + 1), 28)
        session.add(
            QuarterlyFinancial(
                cik="0000320193",
                fiscal_year=2025,
                fiscal_period=f"Q{i + 1}",
                period_end=end_date,
                revenue=90_000_000_000.0 + i * 4_000_000_000.0,
                net_income=24_000_000_000.0 + i * 1_000_000_000.0,
                eps_diluted=1.55 + i * 0.08,
                free_cash_flow=25_500_000_000.0,
                total_assets=350_000_000_000.0,
                total_liabilities=280_000_000_000.0,
                total_equity=70_000_000_000.0,
                cash_and_equivalents=60_000_000_000.0,
            )
        )
        session.add(
            QuarterlyFinancial(
                cik="0000789019",
                fiscal_year=2025,
                fiscal_period=f"Q{i + 1}",
                period_end=end_date,
                revenue=62_000_000_000.0 + i * 3_500_000_000.0,
                net_income=22_000_000_000.0 + i * 1_200_000_000.0,
                eps_diluted=2.95 + i * 0.15,
                free_cash_flow=19_000_000_000.0,
                total_assets=510_000_000_000.0,
                total_liabilities=240_000_000_000.0,
                total_equity=270_000_000_000.0,
                cash_and_equivalents=75_000_000_000.0,
            )
        )
    session.commit()

    svc = FinancialsService(session=session)
    cik_map = {"AAPL": "0000320193", "MSFT": "0000789019"}
    with (
        patch.object(company_routes, "_svc", svc),
        patch("tickerlens.services.financials._resolve_cik", side_effect=lambda _client, t: cik_map[t.upper()]),
        patch.object(svc, "refresh_company_quote", return_value=None),
        patch.object(svc, "refresh_financials_if_stale", return_value=None),
        patch("tickerlens.services.financials.peeked_quote", return_value=None),
    ):
        yield svc, TestClient(app)

    session.close()


def test_watchlist_row_buy_zone_properties():
    in_zone = WatchlistRow(
        cik="0000320193",
        ticker="AAPL",
        name="Apple",
        last_price=185.0,
        market_cap=2.8e12,
        signal="Buy",
        target_price=190.0,
    )
    assert in_zone.in_buy_zone is True
    assert in_zone.pct_from_target is not None and in_zone.pct_from_target < 0

    above = WatchlistRow(
        cik="0000320193",
        ticker="AAPL",
        name="Apple",
        last_price=210.0,
        market_cap=3.1e12,
        signal="Hold",
        target_price=200.0,
    )
    assert above.in_buy_zone is False
    assert pytest.approx(above.pct_from_target, rel=1e-3) == 5.0


def test_buy_zone_target_route_and_sparkline(isolated_env):
    svc, client = isolated_env
    svc.watch_ticker("AAPL")

    # Setting target above current price ($190) puts AAPL In Buy Zone
    resp = client.post(
        "/company/AAPL/watch/target",
        data={"target_price": "200.00"},
        headers={"HX-Request": "true"},
    )
    assert resp.status_code == 200
    assert "In Buy Zone" in resp.text
    assert "$200.00" in resp.text

    # Watchlist includes target_price and 4-quarter revenue sparkline
    rows = svc.get_watchlist()
    assert len(rows) == 1
    assert rows[0].target_price == 200.0
    assert rows[0].in_buy_zone is True
    assert len(rows[0].revenue_trend) == 4

    # Homepage renders In Buy Zone pill, filter bar, company logo, and SVG sparkline
    home = client.get("/")
    assert home.status_code == 200
    assert "In Buy Zone" in home.text
    assert "Buy Signals" in home.text
    assert "Undervalued" in home.text
    assert "Overvalued" in home.text
    assert "Market rankings" in home.text
    assert "<polyline" in home.text
    assert "financialmodelingprep.com/image-stock/AAPL.png" in home.text

    # Clearing target price removes it
    clear = client.post(
        "/company/AAPL/watch/target",
        data={"target_price": ""},
        headers={"HX-Request": "true"},
    )
    assert clear.status_code == 200
    assert svc.get_watchlist_target("AAPL") is None


def test_vs_page_renders_head_to_head_scorecard(isolated_env):
    _svc, client = isolated_env
    resp = client.get("/company/AAPL/vs/MSFT")
    assert resp.status_code == 200
    assert "Head-to-Head Scorecard" in resp.text
    assert "Growth" in resp.text
    assert "Margins &amp; Profitability" in resp.text or "Margins & Profitability" in resp.text
    assert "Balance Sheet" in resp.text
    assert "Valuation" in resp.text
    assert "financialmodelingprep.com/image-stock/AAPL.png" in resp.text
    assert "financialmodelingprep.com/image-stock/MSFT.png" in resp.text
    # Mobile & desktop Compare nav present
    assert 'href="/compare"' in resp.text
    assert 'href="/rankings"' in resp.text


def test_rankings_page_lenses_and_inline_watch(isolated_env):
    svc, client = isolated_env

    # Quality lens includes both AAPL & MSFT and renders Pin lens to Home control
    resp = client.get("/rankings?lens=quality")
    assert resp.status_code == 200
    assert "Stock Rankings" in resp.text
    assert "Pin lens to Home" in resp.text
    assert "AAPL" in resp.text
    assert "MSFT" in resp.text
    assert "+ Watch" in resp.text

    # All other lenses return 200 cleanly
    for lens in ("undervalued", "overvalued", "growth", "margins", "all"):
        r = client.get(f"/rankings?lens={lens}")
        assert r.status_code == 200

    # Inline + Watch from Rankings swaps to Watching ✓ without full reload
    watch_resp = client.post(
        "/company/MSFT/watch?next=rankings",
        headers={"HX-Request": "true"},
    )
    assert watch_resp.status_code == 200
    assert "Watching ✓" in watch_resp.text
    assert svc.is_watching("MSFT") is True

    # Inline unwatch swaps back to + Watch
    unwatch_resp = client.post(
        "/company/MSFT/watch/remove?next=rankings",
        headers={"HX-Request": "true"},
    )
    assert unwatch_resp.status_code == 200
    assert "+ Watch" in unwatch_resp.text
    assert svc.is_watching("MSFT") is False


def test_universe_price_refresh_updates_rankings(isolated_env):
    svc, client = isolated_env
    with patch(
        "tickerlens.data.yahoo.batch_fetch_prices",
        return_value={"AAPL": 205.50, "MSFT": 410.25},
    ):
        updated = svc.refresh_universe_prices()
        assert updated == 2
        resp = client.post(
            "/rankings/refresh?lens=all",
            headers={"HX-Request": "true"},
        )
        assert resp.status_code == 200
        assert "$205.50" in resp.text
        assert "$410.25" in resp.text


def test_valuation_model_sector_caps_and_fcf_anchoring():
    from tickerlens.services.valuation import compute_valuation

    # Regulated electric utility (SIC 4911) capped at 18x P/E even on 25% bounce
    util = compute_valuation(
        ticker="EIX",
        current_price=65.0,
        ttm_eps_diluted=5.0,
        eps_growth_pct=25.0,
        ttm_revenue=18e9,
        revenue_growth_pct=5.0,
        shares_outstanding=385e6,
        sic="4911",
    )
    assert util.fair_multiple == 18.0
    assert util.target_price == 90.0

    # Oil & gas refiner (SIC 2911) capped at 15x P/E
    energy = compute_valuation(
        ticker="MPC",
        current_price=150.0,
        ttm_eps_diluted=12.0,
        eps_growth_pct=20.0,
        ttm_revenue=140e9,
        revenue_growth_pct=10.0,
        shares_outstanding=350e6,
        sic="2911",
    )
    assert energy.fair_multiple == 15.0
    assert energy.target_price == 180.0

    # High-FCF SaaS with thin GAAP net margin (<5%) anchors on FCF margin instead of 0.8% GAAP
    saas = compute_valuation(
        ticker="CRWD",
        current_price=250.0,
        ttm_eps_diluted=0.20,
        eps_growth_pct=65.0,  # hyper-growth routes to sales path
        ttm_revenue=4e9,
        revenue_growth_pct=25.0,
        shares_outstanding=250e6,
        ttm_net_income=32e6,  # 0.8% GAAP margin
        ttm_free_cash_flow=1.1e9,  # 27.5% FCF margin
    )
    assert saas.method == "sales"
    assert saas.target_price is not None and saas.target_price > 100.0
    assert any("FCF margin" in r for r in saas.reasoning)


def test_price_history_endpoint_and_overview_chart(isolated_env):
    _svc, client = isolated_env
    sample = [{"d": "2026-01-02", "p": 180.0}, {"d": "2026-12-04", "p": 190.0}]
    with patch("tickerlens.data.yahoo.get_price_history", return_value=sample):
        resp = client.get("/company/AAPL/price-history?range=1y")
        assert resp.status_code == 200
        assert "max-age=300" in resp.headers.get("cache-control", "")
        payload = resp.json()
        assert payload["ticker"] == "AAPL"
        assert payload["range"] == "1y"
        assert len(payload["points"]) == 2

        for rk in ("now", "1d", "ytd"):
            r = client.get(f"/company/AAPL/price-history?range={rk}")
            assert r.status_code == 200
            assert r.json()["range"] == rk
            if rk in ("now", "1d"):
                assert "no-cache" in r.headers.get("cache-control", "")

    ov = client.get("/company/AAPL")
    assert ov.status_code == 200
    assert "Price history" in ov.text
    assert "/price-history?range=" in ov.text


def test_watchlist_pulse_summary_renders_for_multi_stock_watchlist(isolated_env):
    svc, client = isolated_env
    svc.watch_ticker("AAPL")
    svc.watch_ticker("MSFT")
    svc.set_watchlist_target("AAPL", 200.0)
    home = client.get("/")
    assert home.status_code == 200
    assert "1 In Buy Zone" in home.text
    assert "Buy" in home.text


def test_stage_aware_valuation_model_pillars():
    from tickerlens.services.valuation import compute_valuation

    # 1. High-growth reinvestment stage (e.g. AXON): +25% rev YoY, flat GAAP EPS
    growth = compute_valuation(
        ticker="AXON",
        current_price=360.0,
        ttm_eps_diluted=3.0,
        eps_growth_pct=-1.0,
        ttm_revenue=2.4e9,
        revenue_growth_pct=25.0,
        shares_outstanding=75e6,
        market_cap=27e9,
        book_value_per_share=12.0,
    )
    assert growth.target_price is not None and growth.target_price > 100.0
    assert any("Growth/reinvestment stage" in r for r in growth.reasoning)

    # 2. Mature mega-cap defensive floor (e.g. WMT): $1T cap, +5% rev YoY, +3% EPS
    megacap = compute_valuation(
        ticker="WMT",
        current_price=125.0,
        ttm_eps_diluted=2.75,
        eps_growth_pct=3.5,
        ttm_revenue=680e9,
        revenue_growth_pct=5.5,
        shares_outstanding=8e9,
        market_cap=1_000e9,
        book_value_per_share=11.0,
    )
    assert megacap.fair_multiple == 16.0
    assert megacap.target_price == pytest.approx(44.0, abs=0.2)
    assert any("Mature mega-cap stage" in r for r in megacap.reasoning)

    # 3. High-multiple optionality + multi-pillar floor (e.g. TSLA): 450x P/E
    tsla = compute_valuation(
        ticker="TSLA",
        current_price=410.0,
        ttm_eps_diluted=0.91,
        eps_growth_pct=-37.0,
        ttm_revenue=103e9,
        revenue_growth_pct=0.0,
        shares_outstanding=3.95e9,
        market_cap=1_620e9,
        book_value_per_share=20.0,
        ttm_free_cash_flow=3.3e9,
    )
    assert tsla.target_price is not None and tsla.target_price >= 25.0
    assert any("Multi-pillar fundamental floor" in r for r in tsla.reasoning)
    assert any("Optionality context" in r for r in tsla.reasoning)
