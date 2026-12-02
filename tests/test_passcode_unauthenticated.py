"""Regression tests for the passcode gate's unauthenticated surface.

``tests/test_passcode_gate.py`` and ``tests/test_https_proxy.py`` already
lock the gate-off home page, the ``/`` and ``/company/AAPL`` redirects, the
login form, ``/healthz`` GET and HEAD, ``/favicon.ico``, the HttpOnly
cookie, the ``Secure`` flag behind ``X-Forwarded-Proto: https``, Bearer
auth, and the 401 error copy. The ``/api/search`` redirect there is checked
only as a ``/login?next=`` prefix.

This module locks the remaining public cases: ``/calendar`` and the search
query inside ``next``, the manifest and service worker while the gate is
on, and the segment boundary that keeps ``/login-other`` closed.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from tickerlens.config import get_settings
from tickerlens.main import app

PASSCODE = "test-passcode-123"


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

    def _offline(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("passcode gate test must not reach the network")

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


def _assert_no_auth_cookie(response: Response) -> None:
    assert "tickerlens_auth" not in response.headers.get("set-cookie", "")


def test_unauthenticated_calendar_redirects_with_next(
    gated_client: TestClient,
) -> None:
    resp = gated_client.get("/calendar", follow_redirects=False)
    assert resp.status_code == 307
    assert resp.headers["location"] == "/login?next=%2Fcalendar"
    _assert_no_auth_cookie(resp)

    page = gated_client.get(resp.headers["location"])
    assert page.status_code == 200
    assert 'name="next" value="/calendar"' in page.text


def test_unauthenticated_api_search_next_keeps_the_query(
    gated_client: TestClient,
) -> None:
    resp = gated_client.get("/api/search?q=AAPL", follow_redirects=False)
    assert resp.status_code == 307
    assert resp.headers["location"] == "/login?next=%2Fapi%2Fsearch%3Fq%3DAAPL"
    _assert_no_auth_cookie(resp)

    page = gated_client.get(resp.headers["location"])
    assert page.status_code == 200
    assert 'name="next" value="/api/search?q=AAPL"' in page.text


def test_manifest_is_reachable_without_a_cookie(gated_client: TestClient) -> None:
    resp = gated_client.get("/static/manifest.json")
    assert resp.status_code == 200
    body = resp.json()
    assert body["name"] == "Tickerlens — Financial Research"
    assert body["start_url"] == "/"
    _assert_no_auth_cookie(resp)


def test_service_worker_is_reachable_without_a_cookie(
    gated_client: TestClient,
) -> None:
    resp = gated_client.get("/static/sw.js")
    assert resp.status_code == 200
    assert "CACHE_NAME" in resp.text
    assert "PRECACHE_ASSETS" in resp.text
    assert "Enter the passcode" not in resp.text
    _assert_no_auth_cookie(resp)


def test_exempt_prefix_stops_at_a_segment_boundary(
    gated_client: TestClient,
) -> None:
    """``/login-other`` is the case named in ``tickerlens.auth``."""
    expected = {
        "/login-other": "/login?next=%2Flogin-other",
        "/healthz-extra": "/login?next=%2Fhealthz-extra",
        "/staticfile": "/login?next=%2Fstaticfile",
    }
    for path, location in expected.items():
        resp = gated_client.get(path, follow_redirects=False)
        assert resp.status_code == 307, path
        assert resp.headers["location"] == location, path
        _assert_no_auth_cookie(resp)
