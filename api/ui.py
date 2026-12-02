"""Single-admin authentication API for the public FitWxMCP dashboard.

Routes are intentionally kept in one Vercel Function:
  GET  /api/ui          -> session status
  POST /api/ui          -> {action: "login", username, password}
  POST /api/ui          -> {action: "logout"}

This protects the browser UI only. The MCP endpoint has its own bearer token.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse

COOKIE_NAME = "fitwx_ui_session"
SESSION_SECONDS = 8 * 60 * 60
MAX_BODY_BYTES = 8 * 1024


def _json(data: dict[str, Any], status_code: int = 200, headers: dict[str, str] | None = None) -> JSONResponse:
    response = JSONResponse(data, status_code=status_code, headers=headers)
    response.headers["Cache-Control"] = "no-store, max-age=0"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'"
    return response


def _config() -> tuple[str, str, bytes]:
    username = os.getenv("UI_USERNAME", "").strip()
    password_hash = os.getenv("UI_PASSWORD_HASH", "").strip()
    secret = os.getenv("UI_SESSION_SECRET", "").encode("utf-8")
    if not username or not password_hash or len(secret) < 32:
        raise RuntimeError("UI_USERNAME, UI_PASSWORD_HASH e UI_SESSION_SECRET devono essere configurati (secret >= 32 caratteri)")
    return username, password_hash, secret


def _verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, iterations_s, salt, expected = encoded.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        iterations = int(iterations_s)
        if not 100_000 <= iterations <= 2_000_000:
            return False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations)
        expected_bytes = base64.urlsafe_b64decode(expected.encode("ascii") + b"=" * (-len(expected) % 4))
        return hmac.compare_digest(actual, expected_bytes)
    except (ValueError, TypeError, UnicodeError):
        return False


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _make_session(username: str, secret: bytes) -> str:
    expires = int(time.time()) + SESSION_SECONDS
    payload = _b64(json.dumps({"u": username, "e": expires}, separators=(",", ":")).encode())
    signature = _b64(hmac.new(secret, payload.encode(), hashlib.sha256).digest())
    return payload + "." + signature


def _read_session(token: str | None, secret: bytes, username: str) -> bool:
    if not token or "." not in token:
        return False
    try:
        payload, signature = token.rsplit(".", 1)
        expected = _b64(hmac.new(secret, payload.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(signature, expected):
            return False
        data = json.loads(_unb64(payload))
        return data.get("u") == username and int(data.get("e", 0)) > int(time.time())
    except (ValueError, TypeError, json.JSONDecodeError, UnicodeError):
        return False


async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
    if scope["type"] != "http":
        return
    request = Request(scope, receive=receive)
    try:
        username, password_hash, secret = _config()
    except RuntimeError as exc:
        response = _json({"error": "configuration_error", "detail": str(exc)}, 503)
        await response(scope, receive, send)
        return

    if request.method == "GET":
        authenticated = _read_session(request.cookies.get(COOKIE_NAME), secret, username)
        response = _json({"authenticated": authenticated, "username": username if authenticated else None})
        await response(scope, receive, send)
        return

    if request.method != "POST":
        response = _json({"error": "method_not_allowed"}, 405, {"Allow": "GET, POST"})
        await response(scope, receive, send)
        return

    content_length = request.headers.get("content-length")
    if content_length and (not content_length.isdigit() or int(content_length) > MAX_BODY_BYTES):
        response = _json({"error": "request_too_large"}, 413)
        await response(scope, receive, send)
        return
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        response = _json({"error": "application_json_required"}, 415)
        await response(scope, receive, send)
        return
    try:
        raw = await request.body()
        if len(raw) > MAX_BODY_BYTES:
            raise ValueError("too large")
        data = json.loads(raw or b"{}")
    except (ValueError, json.JSONDecodeError):
        response = _json({"error": "invalid_json"}, 400)
        await response(scope, receive, send)
        return

    action = data.get("action") if isinstance(data, dict) else None
    if action == "login":
        supplied_user = str(data.get("username", ""))[:256]
        supplied_password = str(data.get("password", ""))[:4096]
        valid_user = hmac.compare_digest(supplied_user.encode(), username.encode())
        valid_password = _verify_password(supplied_password, password_hash)
        if not (valid_user and valid_password):
            response = _json({"error": "invalid_credentials"}, 401)
        else:
            response = _json({"authenticated": True, "username": username})
            response.set_cookie(
                COOKIE_NAME,
                _make_session(username, secret),
                max_age=SESSION_SECONDS,
                httponly=True,
                secure=True,
                samesite="strict",
                path="/",
            )
    elif action == "logout":
        response = _json({"authenticated": False})
        response.delete_cookie(COOKIE_NAME, path="/", secure=True, httponly=True, samesite="strict")
    else:
        response = _json({"error": "unknown_action"}, 400)

    await response(scope, receive, send)
