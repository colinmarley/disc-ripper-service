"""
Shared service token (RIPPER_SERVICE_TOKEN), checked on every inbound request.

This is ASGI middleware rather than a router dependency so that anything the
app serves is covered by default: every router, the description at /, the OpenAPI
docs, SSE streams, file downloads, unknown paths, and any route or mount
added later. Only the paths in OPEN_PATHS skip the check.

When the token is unset or empty the service stays open, as it was before
the token existed; main.py logs a warning about that at startup.

The token is read from settings on each request and never logged.
"""

import hmac
import json

from config.settings import settings

# Liveness only: the compose healthcheck and outside monitors poll it.
OPEN_PATHS = frozenset({"/health"})

_UNAUTHORIZED_BODY = json.dumps(
    {"detail": "Missing or invalid service token"}
).encode()


def token_matches(authorization: str | None, expected: str) -> bool:
    """Whether an Authorization header value carries `Bearer <expected>`."""
    if not authorization:
        return False
    scheme, _, presented = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(presented.strip().encode(), expected.encode())


class ServiceTokenMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        expected = settings.service_token
        if not expected or scope.get("path") in OPEN_PATHS:
            await self.app(scope, receive, send)
            return

        authorization = None
        for name, value in scope.get("headers") or []:
            if name == b"authorization":
                authorization = value.decode("latin-1")
                break

        if token_matches(authorization, expected):
            await self.app(scope, receive, send)
            return

        if scope["type"] == "websocket":
            # Refuse the handshake (1008 = policy violation).
            await send({"type": "websocket.close", "code": 1008})
            return

        await send({
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(_UNAUTHORIZED_BODY)).encode()),
                (b"www-authenticate", b"Bearer"),
            ],
        })
        await send({"type": "http.response.body", "body": _UNAUTHORIZED_BODY})
