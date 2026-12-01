"""HTTPS scheme behind a TLS-terminating proxy (Railway).

Uvicorn ignores X-Forwarded-Proto unless the direct peer is localhost.
These tests cover the in-app upgrade: https only, no downgrade, and no
trust of the Forwarded header or of X-Forwarded-For.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tickerlens.config import get_settings
from tickerlens.main import app
from tickerlens.proxy_scheme import forwarded_proto_is_https

PASSCODE = "test-passcode-123"


@pytest.fixture
def gated_client(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TICKERLENS_PASSCODE", PASSCODE)
    monkeypatch.setenv("EDGAR_USER_AGENT", "Tickerlens Personal test@example.com")
    get_settings.cache_clear()
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client
    get_settings.cache_clear()


def _static_location(client: TestClient, headers: dict[str, str] | None = None) -> str:
    resp = client.get("/static", headers=headers, follow_redirects=False)
    assert resp.status_code == 307
    return resp.headers["location"]


def test_forwarded_proto_helper_accepts_only_https() -> None:
    assert forwarded_proto_is_https([(b"x-forwarded-proto", b"https")])
    assert forwarded_proto_is_https([(b"x-forwarded-proto", b" HTTPS ")])
    assert forwarded_proto_is_https([(b"x-forwarded-proto", b"https, https")])
    assert not forwarded_proto_is_https([])
    assert not forwarded_proto_is_https([(b"x-forwarded-proto", b"http")])
    assert not forwarded_proto_is_https([(b"x-forwarded-proto", b"https, http")])
    assert not forwarded_proto_is_https(
        [
            (b"x-forwarded-proto", b"https"),
            (b"x-forwarded-proto", b"http"),
        ]
    )
    assert not forwarded_proto_is_https([(b"forwarded", b"proto=https")])


def test_login_assets_stay_http_without_a_proxy(gated_client: TestClient) -> None:
    resp = gated_client.get("/login")
    assert resp.status_code == 200
    assert 'href="http://testserver/static/manifest.json"' in resp.text
    assert "https://testserver/static/" not in resp.text


def test_login_assets_are_https_when_forwarded_proto_is_https(
    gated_client: TestClient,
) -> None:
    resp = gated_client.get("/login", headers={"x-forwarded-proto": "https"})
    assert resp.status_code == 200
    assert 'href="https://testserver/static/manifest.json"' in resp.text
    assert 'href="https://testserver/static/icons/icon-192.png"' in resp.text
    assert 'href="https://testserver/static/icons/icon.svg"' in resp.text
    assert "http://testserver/" not in resp.text


def test_static_redirect_follows_forwarded_https(gated_client: TestClient) -> None:
    assert _static_location(gated_client).startswith("http://")
    assert _static_location(
        gated_client, {"x-forwarded-proto": "https"}
    ) == "https://testserver/static/"


def test_http_and_mixed_proto_do_not_upgrade(gated_client: TestClient) -> None:
    for headers in (
        {"x-forwarded-proto": "http"},
        {"x-forwarded-proto": "https, http"},
        {"forwarded": "proto=https"},
        {"x-forwarded-for": "203.0.113.5"},
    ):
        location = _static_location(gated_client, headers)
        assert location.startswith("http://"), headers
        assert not location.startswith("https://")


def test_https_request_is_not_downgraded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TICKERLENS_PASSCODE", PASSCODE)
    monkeypatch.setenv("EDGAR_USER_AGENT", "Tickerlens Personal test@example.com")
    get_settings.cache_clear()
    with TestClient(
        app, base_url="https://testserver", raise_server_exceptions=False
    ) as client:
        location = _static_location(client, {"x-forwarded-proto": "http"})
        assert location == "https://testserver/static/"
        resp = client.post(
            "/login",
            data={"passcode": PASSCODE, "next": "/"},
            headers={"x-forwarded-proto": "http"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        cookie = resp.headers["set-cookie"].lower()
        assert "secure" in cookie
        assert client.get("/").status_code == 200
    get_settings.cache_clear()


def test_secure_cookie_follows_upgraded_scheme(gated_client: TestClient) -> None:
    plain = gated_client.post(
        "/login",
        data={"passcode": PASSCODE, "next": "/"},
        follow_redirects=False,
    )
    assert plain.status_code == 303
    assert "secure" not in plain.headers["set-cookie"].lower()

    upgraded = gated_client.post(
        "/login",
        data={"passcode": PASSCODE, "next": "/"},
        headers={"x-forwarded-proto": "https"},
        follow_redirects=False,
    )
    assert upgraded.status_code == 303
    assert upgraded.headers["location"] == "/"
    assert "secure" in upgraded.headers["set-cookie"].lower()
    assert "httponly" in upgraded.headers["set-cookie"].lower()


def test_forwarded_proto_does_not_bypass_the_gate(gated_client: TestClient) -> None:
    resp = gated_client.get(
        "/", headers={"x-forwarded-proto": "https"}, follow_redirects=False
    )
    assert resp.status_code == 307
    assert resp.headers["location"] == "/login?next=%2F"
