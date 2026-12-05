"""Tests for response GZip compression and /static Cache-Control headers (Slice 6)."""

from __future__ import annotations

from fastapi.testclient import TestClient

from tickerlens.main import app


def test_large_responses_are_gzip_compressed() -> None:
    """Responses >= 500 bytes are gzip-encoded when the client accepts gzip."""
    client = TestClient(app)
    resp = client.get("/static/js/search.js", headers={"Accept-Encoding": "gzip"})
    assert resp.status_code == 200
    assert resp.headers.get("content-encoding") == "gzip"
    assert "initSearchCombobox" in resp.text


def test_healthz_works_with_and_without_gzip() -> None:
    """Liveness probe returns valid JSON with or without Accept-Encoding: gzip."""
    client = TestClient(app)
    for headers in ({}, {"Accept-Encoding": "gzip"}, {"Accept-Encoding": "identity"}):
        resp = client.get("/healthz", headers=headers)
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}


def test_html_page_is_gzip_compressed(monkeypatch) -> None:
    """HTML pages like /calendar are gzip-encoded when requested."""
    from unittest.mock import MagicMock

    from tickerlens import routes
    from tickerlens.data.calendar import EarningsEvent

    mock_svc = MagicMock()
    mock_svc.get_cached_upcoming_earnings.return_value = [
        EarningsEvent(
            ticker="AAPL",
            company_name="Apple Inc.",
            earnings_date="2027-01-28",
            days_until=30,
            eps_estimate_avg=2.35,
            revenue_estimate_avg=124_000_000_000.0,
            dividend_date=None,
            ex_dividend_date=None,
        )
    ]
    monkeypatch.setattr(routes.company, "_svc", mock_svc)

    client = TestClient(app)
    resp = client.get("/calendar", headers={"Accept-Encoding": "gzip"})
    assert resp.status_code == 200
    assert resp.headers.get("content-encoding") == "gzip"
    assert "Earnings Calendar" in resp.text


def test_static_assets_carry_short_cache_control() -> None:
    """Static JS and manifest files carry a 5-minute public Cache-Control."""
    client = TestClient(app)
    for path in ("/static/js/search.js", "/static/manifest.json", "/static/icons/icon-192.png"):
        resp = client.get(path)
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "public, max-age=300"


def test_service_worker_is_never_stale_cached() -> None:
    """sw.js uses Cache-Control: no-cache so browsers pick up updates immediately."""
    client = TestClient(app)
    resp = client.get("/static/sw.js")
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-cache"


def test_favicon_carries_cache_control() -> None:
    """/favicon.ico carries a 1-hour public Cache-Control."""
    client = TestClient(app)
    resp = client.get("/favicon.ico")
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "public, max-age=3600"


def test_dynamic_routes_do_not_receive_static_cache_control() -> None:
    """Dynamic endpoints must not inherit /static's public max-age header."""
    client = TestClient(app)
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert "max-age=300" not in (resp.headers.get("cache-control") or "")
