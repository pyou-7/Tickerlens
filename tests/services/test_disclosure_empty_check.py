"""Negative exhibit checks are remembered and skipped until the TTL expires.

Network stays stubbed. The crawl under test is the one overview, detail,
slicer, and tearsheet share: ``get_detail`` -> ``_enrich_press_release_highlights``.
"""

from __future__ import annotations

import datetime as dt
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from tickerlens.models.base import Base
from tickerlens.models.company import Company
from tickerlens.models.quarterly_financial import QuarterlyFinancial
from tickerlens.services.financials import (
    DISCLOSURE_EMPTY_CHECK_TTL,
    FinancialsService,
    _disclosure_check_is_fresh,
    _utc_now,
)
from tickerlens.services.ir_download import EarningsPeriod

CIK = "0000320193"


@pytest.fixture
def session() -> Session:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    return factory()


def _company() -> Company:
    company = Company()
    company.cik = CIK
    company.name = "Apple Inc."
    company.ticker = "AAPL"
    company.updated_at = _utc_now()
    return company


def _row(period_end: dt.date, fiscal_period: str) -> QuarterlyFinancial:
    row = QuarterlyFinancial()
    row.cik = CIK
    row.period_end = period_end
    row.fiscal_year = 2025
    row.fiscal_period = fiscal_period
    row.revenue = 40_100.0
    row.updated_at = _utc_now()
    return row


def _period(period_end: dt.date, label: str) -> EarningsPeriod:
    year = int(label.rsplit(" FY", 1)[1])
    return EarningsPeriod(
        quarter_label=label,
        fiscal_year=str(year),
        fp=label.split(" ", 1)[0],
        fy=year,
        period_end=period_end,
        sec_form="10-Q",
        sec_accession="0000320193-25-000010",
        sec_doc="aapl-20250928.htm",
        er_accession="0000320193-25-000011",
        er_doc="ex991.htm",
    )


def _empty_html() -> str:
    return "<html><body><p>No earnings release content.</p></body></html>"


def _highlights_html() -> str:
    lede = (
        "CUPERTINO, California — Acme Corp today announced financial results for its "
        "fiscal 2025 third quarter ended September 28, 2025. The Company posted quarterly "
        "revenue of 40.1 billion dollars, up 5 percent year over year."
    )
    body = ("Additional operating detail and management commentary. " * 30) + lede
    bullets = "".join(
        f"<li>Highlight bullet number {i} with year-over-year comparison detail.</li>"
        for i in range(4)
    )
    return (
        "<html><head><title>EX-99.1</title></head><body>"
        "<h1>Acme Corp Reports Third Quarter 2025 Results</h1>"
        f"<p>{body}</p><h2>Financial Highlights</h2><ul>{bullets}</ul>"
        "<h2>Forward-Looking Statements</h2><p>Safe harbor language.</p>"
        "</body></html>"
    )


def _service(session: Session) -> tuple[FinancialsService, MagicMock]:
    edgar = MagicMock()
    edgar.cik_for_ticker.return_value = CIK
    edgar.fetch_text.return_value = _empty_html()
    return FinancialsService(edgar_client=edgar, session=session), edgar


def _stored(session: Session) -> list[QuarterlyFinancial]:
    return list(
        session.scalars(
            select(QuarterlyFinancial)
            .where(QuarterlyFinancial.cik == CIK)
            .order_by(QuarterlyFinancial.period_end)
        ).all()
    )


def test_disclosure_check_is_fresh_inside_ttl_only() -> None:
    now = dt.datetime(2026, 12, 2, 12, 0, 0)
    assert _disclosure_check_is_fresh(None, now) is False
    assert _disclosure_check_is_fresh(now, now) is True
    assert _disclosure_check_is_fresh(
        now - dt.timedelta(seconds=DISCLOSURE_EMPTY_CHECK_TTL - 1), now
    ) is True
    assert _disclosure_check_is_fresh(
        now - dt.timedelta(seconds=DISCLOSURE_EMPTY_CHECK_TTL), now
    ) is False
    assert DISCLOSURE_EMPTY_CHECK_TTL == 6 * 3600


def test_empty_crawl_not_repeated_within_ttl(session: Session) -> None:
    end = dt.date(2025, 9, 28)
    session.add(_company())
    session.add(_row(end, "Q3"))
    session.commit()

    svc, edgar = _service(session)
    periods = [_period(end, "Q3 FY2025")]
    with patch(
        "tickerlens.services.financials.discover_earnings_filings", return_value=periods
    ) as discover:
        svc.get_detail("AAPL", selected_quarter="Q3 FY2025")
        assert discover.call_count == 1
        assert edgar.fetch_text.call_count == 1
        row = _stored(session)[0]
        assert row.press_release_highlights is None
        assert row.management_guidance is None
        assert row.transcript_excerpts is None
        assert row.disclosure_checked_at is not None

        # A later extractor result must not be fetched while the stamp is fresh.
        edgar.fetch_text.return_value = _highlights_html()
        edgar.fetch_text.reset_mock()
        svc.get_detail("AAPL", selected_quarter="Q3 FY2025")
        assert discover.call_count == 1
        edgar.fetch_text.assert_not_called()

    row = _stored(session)[0]
    assert row.press_release_highlights is None
    assert row.management_guidance is None
    assert row.transcript_excerpts is None


def test_empty_crawl_repeated_after_ttl(session: Session) -> None:
    end = dt.date(2025, 9, 28)
    session.add(_company())
    session.add(_row(end, "Q3"))
    session.commit()

    svc, edgar = _service(session)
    periods = [_period(end, "Q3 FY2025")]
    with patch(
        "tickerlens.services.financials.discover_earnings_filings", return_value=periods
    ) as discover:
        svc.get_detail("AAPL", selected_quarter="Q3 FY2025")
        assert discover.call_count == 1

        row = _stored(session)[0]
        row.disclosure_checked_at = _utc_now() - dt.timedelta(
            seconds=DISCLOSURE_EMPTY_CHECK_TTL
        )
        session.flush()
        edgar.fetch_text.return_value = _highlights_html()
        edgar.fetch_text.reset_mock()
        ctx = svc.get_detail("AAPL", selected_quarter="Q3 FY2025")

    assert discover.call_count == 2
    assert edgar.fetch_text.call_count == 1
    assert ctx.press_release_highlights is not None
    assert "Acme Corp Reports Third Quarter 2025 Results" in ctx.press_release_highlights
    stored = _stored(session)[0]
    assert stored.press_release_highlights == ctx.press_release_highlights


def test_crawl_that_finds_data_saves_it(session: Session) -> None:
    end = dt.date(2025, 9, 28)
    session.add(_company())
    row = _row(end, "Q3")
    row.press_release_highlights = "Existing highlights worth keeping"
    row.press_release_source = "Earnings release Q3 FY2025"
    session.add(row)
    session.commit()

    svc, edgar = _service(session)
    edgar.fetch_text.return_value = (
        "<html><head><title>EX-99.1</title></head><body>"
        "<h1>Acme Corp Reports Third Quarter 2025 Results</h1>"
        "<h2>Full Year Fiscal 2026 Guidance</h2>"
        "<p>Revenue is expected to be between $45.0 billion and $46.5 billion for fiscal 2026, "
        "with operating margin expansion across every segment of the business portfolio.</p>"
        "<p>GAAP gross margin is expected to be approximately 47.0 percent for the full year.</p>"
        "<h2>Condensed Consolidated Statements of Operations</h2>"
        "<p>Revenue: $40,100</p>"
        "</body></html>"
    )
    periods = [_period(end, "Q3 FY2025")]
    with patch(
        "tickerlens.services.financials.discover_earnings_filings", return_value=periods
    ):
        ctx = svc.get_detail("AAPL", selected_quarter="Q3 FY2025")

    assert ctx.press_release_highlights == "Existing highlights worth keeping"
    assert ctx.management_guidance is not None
    assert "$45.0 billion" in ctx.management_guidance
    stored = _stored(session)[0]
    assert stored.management_guidance == ctx.management_guidance
    assert stored.press_release_highlights == "Existing highlights worth keeping"


def test_only_the_expired_quarter_is_crawled_again(session: Session) -> None:
    latest = dt.date(2025, 9, 28)
    older = dt.date(2025, 6, 28)
    session.add(_company())
    session.add_all([_row(older, "Q2"), _row(latest, "Q3")])
    session.commit()

    svc, edgar = _service(session)
    periods = [
        _period(older, "Q2 FY2025"),
        _period(latest, "Q3 FY2025"),
    ]
    with patch(
        "tickerlens.services.financials.discover_earnings_filings", return_value=periods
    ) as discover:
        svc.get_detail("AAPL")
        assert edgar.fetch_text.call_count == 2
        rows = {r.period_end: r for r in _stored(session)}
        assert rows[latest].disclosure_checked_at is not None
        assert rows[older].disclosure_checked_at is not None

        rows[older].disclosure_checked_at = _utc_now() - dt.timedelta(
            seconds=DISCLOSURE_EMPTY_CHECK_TTL + 1
        )
        session.flush()
        edgar.fetch_text.reset_mock()
        svc.get_detail("AAPL")

    assert discover.call_count == 2
    assert edgar.fetch_text.call_count == 1


def test_failed_exhibit_fetch_is_not_marked(session: Session) -> None:
    end = dt.date(2025, 9, 28)
    session.add(_company())
    session.add(_row(end, "Q3"))
    session.commit()

    svc, edgar = _service(session)
    edgar.fetch_text.side_effect = RuntimeError("edgar down")
    periods = [_period(end, "Q3 FY2025")]
    with patch(
        "tickerlens.services.financials.discover_earnings_filings", return_value=periods
    ) as discover:
        svc.get_detail("AAPL", selected_quarter="Q3 FY2025")
        assert _stored(session)[0].disclosure_checked_at is None
        svc.get_detail("AAPL", selected_quarter="Q3 FY2025")

    assert discover.call_count == 2
    assert edgar.fetch_text.call_count == 2


def test_refresh_bypasses_empty_disclosure_mark(session: Session) -> None:
    end = dt.date(2025, 9, 28)
    session.add(_company())
    session.add(_row(end, "Q3"))
    session.commit()

    svc, edgar = _service(session)
    periods = [_period(end, "Q3 FY2025")]
    quote = patch("tickerlens.services.financials.get_quote")
    description = patch(
        "tickerlens.services.financials.get_description", return_value="A description"
    )
    with patch(
        "tickerlens.services.financials.discover_earnings_filings", return_value=periods
    ) as discover, quote as quote_mock, description, patch.object(
        FinancialsService, "_fetch_risk_factors", return_value=(None, None)
    ):
        quote_mock.return_value = MagicMock(last_price=100.0, market_cap=1_000_000.0)
        svc.get_detail("AAPL", selected_quarter="Q3 FY2025")
        assert discover.call_count == 1
        assert _stored(session)[0].disclosure_checked_at is not None

        svc.enrich_company("AAPL", session=session)
        assert discover.call_count == 1

        edgar.fetch_text.return_value = _highlights_html()
        edgar.fetch_text.reset_mock()
        svc.enrich_company(
            "AAPL", session=session, force_disclosure_recrawl=True
        )

    assert discover.call_count == 2
    edgar.fetch_text.assert_called_once()
    stored = _stored(session)[0]
    assert stored.press_release_highlights is not None
    assert "Acme Corp Reports Third Quarter 2025 Results" in stored.press_release_highlights


def test_refresh_route_forces_disclosure_recrawl(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EDGAR_USER_AGENT", "Tickerlens Test test@example.com")
    monkeypatch.delenv("TICKERLENS_PASSCODE", raising=False)
    from tickerlens.config import get_settings

    get_settings.cache_clear()
    from tickerlens import routes
    from tickerlens.main import app
    from tickerlens.services.financials import CompanyOverview, KPIChange, KPISnapshot

    overview = CompanyOverview(
        cik=CIK,
        name="Apple Inc.",
        ticker="AAPL",
        description="Consumer electronics",
        sector="Technology",
        last_price=100.0,
        market_cap=1_000_000.0,
        latest_label="Q3 FY2025",
        latest_period_end=dt.date(2025, 9, 28),
        latest_kpi=KPISnapshot(revenue=40_100.0),
        yoy=KPIChange(),
        ttm_kpi=KPISnapshot(revenue=40_100.0),
        ttm_quarters=4,
    )
    mock_svc = MagicMock()
    mock_svc.get_overview.return_value = overview
    mock_svc.get_valuation.return_value = None
    mock_svc.get_signal_change.return_value = None
    mock_svc.is_watching.return_value = False
    mock_svc.get_watchlist_note.return_value = None
    mock_svc.get_watchlist_tags.return_value = []
    mock_svc.get_sibling_tickers.return_value = []
    mock_svc.get_peers.return_value = []
    mock_svc.get_ai_analysis.return_value = None
    monkeypatch.setattr(routes.company, "_svc", mock_svc)

    response = TestClient(app).post("/company/AAPL/refresh")
    assert response.status_code == 200
    mock_svc.enrich_company.assert_called_once_with(
        "AAPL", force_disclosure_recrawl=True
    )
