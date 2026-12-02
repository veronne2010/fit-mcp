"""Vercel Python Function entrypoint for FitWxMCP (migration scaffold).

The full persistent Store adapter is deliberately required before enabling
stateful tools; this entrypoint fails closed rather than silently using /tmp.
"""
from __future__ import annotations

import os
from typing import Any

from starlette.responses import JSONResponse, PlainTextResponse


def _check_configuration() -> None:
    missing = [name for name in ("DATABASE_URL", "FITWX_MCP_TOKEN") if not os.getenv(name)]
    if missing:
        raise RuntimeError("Missing required environment variables: " + ", ".join(missing))


async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
    """ASGI callable. Intentionally returns a setup error until DB adapter lands."""
    if scope["type"] != "http":
        return
    try:
        _check_configuration()
    except RuntimeError as exc:
        response = JSONResponse({"error": "configuration_error", "detail": str(exc)}, status_code=503)
        await response(scope, receive, send)
        return

    token = os.environ["FITWX_MCP_TOKEN"]
    headers = {k.lower(): v for k, v in scope.get("headers", [])}
    auth = headers.get(b"authorization", b"").decode("latin-1")
    if auth != f"Bearer {token}":
        response = PlainTextResponse("Unauthorized", status_code=401)
        await response(scope, receive, send)
        return

    response = JSONResponse(
        {
            "name": "FitWxMCP",
            "status": "migration_in_progress",
            "message": "Persistent Neon Store and MCP transport are not enabled yet.",
        },
        status_code=501,
    )
    await response(scope, receive, send)
