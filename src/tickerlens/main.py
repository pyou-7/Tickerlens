from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from tickerlens import auth
from tickerlens.models.database import create_tables, ensure_schema
from tickerlens.proxy_scheme import HttpsProxySchemeMiddleware
from tickerlens.routes import company
from tickerlens.routes.company import resolve_renamed_ticker
from tickerlens.services.search import get_search_entries, search_companies

@asynccontextmanager
async def _lifespan(app: FastAPI):
    # Idempotent: creates any missing tables (e.g. after a model is added)
    # and adds any missing columns (e.g. after a feature extends a table).
    create_tables()
    ensure_schema()
    auth.warn_if_gate_off()
    company._svc.warm_universe_prices_async()
    yield


class _CachedStaticFiles(StaticFiles):
    """Serve /static assets with a short Cache-Control header.

    Five minutes speeds up repeat page loads without pinning an unhashed
    file (e.g. search.js) across deploys. The service worker (sw.js) stays
    no-cache so browsers always pick up updates immediately.
    """

    async def get_response(self, path: str, scope):  # type: ignore[no-untyped-def]
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            if path == "sw.js":
                response.headers["Cache-Control"] = "no-cache"
            else:
                response.headers.setdefault("Cache-Control", "public, max-age=300")
        return response


app = FastAPI(title="Tickerlens", lifespan=_lifespan)

_BASE = Path(__file__).parent
app.mount("/static", _CachedStaticFiles(directory=_BASE / "static"), name="static")

templates = Jinja2Templates(directory=_BASE / "templates")

app.include_router(company.router)
app.include_router(auth.router)
app.add_middleware(auth.PasscodeGateMiddleware)


@app.middleware("http")
async def renamed_ticker_redirect(request: Request, call_next):
    """Redirect retired symbols to their current ticker (batch 119).

    A renamed symbol's SEC listing is gone, so /company/MMC can never
    resolve — without this it 404s even though the company is in the DB
    under MRSH. Only GET/HEAD are redirected: POST forms (watch/unwatch)
    keep their own semantics, and a renamed ticker there still 404s
    rather than silently acting on a different company. The full subpath
    and query string are preserved, so /company/MMC/detail?granularity=
    yearly lands on /company/MRSH/detail?granularity=yearly. 301 because
    a ticker rename is permanent.
    """
    if request.method in ("GET", "HEAD"):
        parts = request.url.path.strip("/").split("/")
        if len(parts) >= 2 and parts[0] == "company":
            new_ticker = resolve_renamed_ticker(parts[1])
            if new_ticker:
                rest = "/".join(parts[2:])
                target = f"/company/{new_ticker}"
                if rest:
                    target += f"/{rest}"
                if request.url.query:
                    target += f"?{request.url.query}"
                return RedirectResponse(url=target, status_code=301)
    return await call_next(request)


@app.exception_handler(404)
async def not_found_handler(request: Request, exc) -> HTMLResponse:
    """Render a friendly HTML 404 page instead of FastAPI's default JSON.

    For /company/{ticker} misses, suggest close matches from the same
    ranking the search box uses (PRD §4.9: an unknown ticker is never a
    dead end). Suggestion lookup is best-effort — a failure still renders
    the plain 404 page.
    """
    detail = exc.detail if hasattr(exc, "detail") else None
    suggestions: list = []
    ticker = request.path_params.get("ticker")
    if ticker:
        try:
            entries = get_search_entries(company._svc.edgar_client)
            suggestions = search_companies(str(ticker), entries)[:5]
        except Exception:
            suggestions = []
    return templates.TemplateResponse(
        request=request,
        name="404.html",
        context={"detail": detail, "suggestions": suggestions},
        status_code=404,
    )


_FAVICON = _BASE / "static" / "icons" / "icon-192.png"


@app.api_route("/favicon.ico", methods=["GET", "HEAD"], include_in_schema=False)
async def favicon() -> FileResponse:
    """Serve the existing PWA icon at the conventional favicon path.

    Browsers request ``/favicon.ico`` on their own. The path is auth-exempt
    (see ``tickerlens.auth``); without this route that exemption 404s.
    """
    return FileResponse(
        _FAVICON,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=3600"},
    )


# Compress HTML/JSON/JS responses >= 500 B (shrinks /calendar ~898 KB -> ~60 KB).
app.add_middleware(GZipMiddleware, minimum_size=500)

# Outermost so every later redirect, url_for, and cookie sees the upgraded scheme.
app.add_middleware(HttpsProxySchemeMiddleware)
