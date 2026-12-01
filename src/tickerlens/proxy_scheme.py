"""Upgrade the ASGI scheme when Railway's edge says the client used HTTPS.

Railway terminates TLS and forwards plain HTTP to the container. Uvicorn's
proxy-header handling is on by default, but it only trusts a direct peer of
127.0.0.1 or ::1 (``FORWARDED_ALLOW_IPS``). Railway does not publish a stable
address for that peer, so the app otherwise keeps scheme ``http``. Absolute
``url_for`` links, the ``/static`` slash redirect, and the passcode cookie's
``Secure`` flag all follow that scheme.

The public edge overwrites ``X-Forwarded-Proto`` and sets it to ``https``
(a client-supplied value is replaced, not appended). This middleware honors
only that upgrade. It does not read ``Forwarded`` or ``X-Forwarded-For``, and
any other proto value is ignored, so a process that can reach the port
directly cannot downgrade the scheme or clear ``Secure``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, MutableMapping
from typing import Any

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


def forwarded_proto_is_https(headers: Iterable[tuple[bytes, bytes]]) -> bool:
    """True only when every ``X-Forwarded-Proto`` value is exactly ``https``.

    A missing header, a downgrade (``http``), or a mixed list (``https, http``)
    returns False. The socket scheme is left unchanged in those cases.
    """
    saw = False
    for name, value in headers:
        if name != b"x-forwarded-proto":
            continue
        saw = True
        parts = [
            part.strip().lower()
            for part in value.decode("latin-1").split(",")
            if part.strip()
        ]
        if not parts or any(part != "https" for part in parts):
            return False
    return saw


class HttpsProxySchemeMiddleware:
    """Set the request scheme to https when the forwarded proto is https."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") == "http" and scope.get("scheme") == "http":
            headers = scope.get("headers")
            if isinstance(headers, list) and forwarded_proto_is_https(headers):
                scope = dict(scope)
                scope["scheme"] = "https"
        await self.app(scope, receive, send)
