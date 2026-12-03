from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

import fitwx_core as core

APP_DIR = Path(__file__).resolve().parent
log = logging.getLogger("fitwx.web")
INDEX = APP_DIR / "index.html"
COOKIE = "fitwx_web_session"
SESSION_SECONDS = 12 * 60 * 60
MAX_UPLOAD_BYTES = min(int(os.getenv("FITWX_MAX_UPLOAD_MB", "4")), 4) * 1024 * 1024  # limite pratico Vercel Hobby: payload funzione 4.5 MB


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _secret() -> bytes:
    value = os.getenv("FITWX_SESSION_SECRET") or os.getenv("UI_SESSION_SECRET") or ""
    if len(value) < 32:
        raise RuntimeError("FITWX_SESSION_SECRET deve contenere almeno 32 caratteri")
    return value.encode()


def _password_ok(password: str) -> bool:
    plain = os.getenv("FITWX_UI_PASSWORD")
    if plain is not None:
        return hmac.compare_digest(password, plain)
    encoded = os.getenv("UI_PASSWORD_HASH", "")
    # Formato supportato: pbkdf2_sha256$iterazioni$salt_base64$digest_base64
    try:
        algo, iterations, salt, digest = encoded.split("$", 3)
        if algo.lower() not in {"pbkdf2_sha256", "pbkdf2-sha256"}:
            return False
        expected = _unb64(digest)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), _unb64(salt), int(iterations))
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def make_password_hash(password: str, iterations: int = 310_000) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${_b64(salt)}${_b64(digest)}"


def _new_session(username: str) -> str:
    payload = _b64(json.dumps({"u": username, "exp": int(time.time()) + SESSION_SECONDS}, separators=(",", ":")).encode())
    sig = _b64(hmac.new(_secret(), payload.encode(), hashlib.sha256).digest())
    return payload + "." + sig


def _session_user(request: Request) -> str | None:
    token = request.cookies.get(COOKIE, "")
    try:
        payload, signature = token.split(".", 1)
        expected = _b64(hmac.new(_secret(), payload.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(signature, expected):
            return None
        data = json.loads(_unb64(payload))
        if int(data.get("exp", 0)) < time.time():
            return None
        return str(data.get("u") or "") or None
    except Exception:
        return None


def _json_default(value: Any):
    if isinstance(value, Path):
        return str(value)
    return str(value)


def _ok(data: Any, status: int = 200) -> Response:
    body = json.dumps(data, ensure_ascii=False, default=_json_default, separators=(",", ":"))
    return Response(body, status_code=status, media_type="application/json; charset=utf-8")


def _error(message: str, status: int = 400) -> JSONResponse:
    return _ok({"error": message}, status)


async def require_user(request: Request) -> str | None:
    return _session_user(request)


async def home(request: Request):
    return FileResponse(INDEX, media_type="text/html", headers={"Cache-Control": "no-store"})


async def auth(request: Request):
    if request.method == "GET":
        user = _session_user(request)
        return _ok({"authenticated": bool(user), "username": user})
    try:
        body = await request.json()
    except Exception:
        return _error("invalid_json", 400)
    action = body.get("action")
    
    if action == "login":
        username = os.getenv("FITWX_UI_USERNAME") or os.getenv("UI_USERNAME") or "admin"

        username_input = str(body.get("username", ""))
        password_input = str(body.get("password", ""))

        username_ok = hmac.compare_digest(username_input, username)
        password_ok = _password_ok(password_input)

        log.warning(
            "AUTH_DIAGNOSTIC username_ok=%s password_ok=%s "
            "hash_present=%s plain_password_present=%s username_source=%s",
            username_ok,
            password_ok,
            bool(os.getenv("UI_PASSWORD_HASH")),
            os.getenv("FITWX_UI_PASSWORD") is not None,
            "FITWX_UI_USERNAME" if os.getenv("FITWX_UI_USERNAME")
            else "UI_USERNAME" if os.getenv("UI_USERNAME") else "default",
        )

        if not username_ok or not password_ok:
            return _error("invalid_credentials", 401)

        response = _ok({"authenticated": True, "username": username})
        response.set_cookie(
            COOKIE,
            _new_session(username),
            max_age=SESSION_SECONDS,
            httponly=True,
            secure=request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https",
            samesite="strict",
            path="/",
        )
        return response
    if action == "logout":
        response = _ok({"authenticated": False})
        response.delete_cookie(COOKIE, path="/")
        return response
    return _error("unknown_action", 400)


async def api_guard(request: Request, call):
    if not _session_user(request):
        return _error("unauthorized", 401)
    try:
        result = await call()
        return _ok(result)
    except KeyError as exc:
        return _error(str(exc), 404)
    except (ValueError, LookupError) as exc:
        return _error(str(exc), 400)
    except Exception as exc:
        logging.getLogger("fitwx.web").exception("API error %s", request.url.path)
        return _error(f"{type(exc).__name__}: {exc}", 502)


async def dashboard(request: Request):
    async def run():
        store, fit, wx = request.app.state.store, request.app.state.fit, request.app.state.weather
        return {
            "version": core.VERSION,
            "fit_files": store.q("SELECT count(*) n FROM fit")[0]["n"],
            "activities": store.q("SELECT count(*) n FROM fit")[0]["n"],
            "records": store.q("SELECT coalesce(sum(records),0) n FROM fit")[0]["n"],
            "weather_snapshots": store.q("SELECT count(*) n FROM cache")[0]["n"],
            "province": wx.province,
            "storage": "Neon PostgreSQL + Object Storage",
            "mcp": {"enabled": True, "path": "/mcp", "token_required": bool(os.getenv("FITWX_MCP_TOKEN"))},
        }
    return await api_guard(request, run)


async def fit_collection(request: Request):
    if not _session_user(request):
        return _error("unauthorized", 401)
    fit = request.app.state.fit
    if request.method == "GET":
        try:
            limit = max(1, min(int(request.query_params.get("limit", 500)), 1000))
            sport = request.query_params.get("sport") or None
            return _ok({"files": fit.list(limit, sport)})
        except Exception as exc:
            return _error(str(exc), 400)
    try:
        form = await request.form()
        files = form.getlist("files")
        if not files:
            one = form.get("file")
            files = [one] if one else []
        if not files:
            return _error("Seleziona almeno un file .FIT", 400)
        results = []
        for upload in files:
            name = Path(upload.filename or "activity.fit").name
            if not name.lower().endswith(".fit"):
                results.append({"name": name, "error": "Estensione non valida: serve .FIT"})
                continue
            data = await upload.read(MAX_UPLOAD_BYTES + 1)
            if len(data) > MAX_UPLOAD_BYTES:
                results.append({"name": name, "error": f"File oltre il limite di {MAX_UPLOAD_BYTES // (1024*1024)} MB"})
                continue
            try:
                results.append({"name": name, **await asyncio.to_thread(fit.import_bytes, data, name)})
            except Exception as exc:
                results.append({"name": name, "error": f"{type(exc).__name__}: {exc}"})
        return _ok({"results": results, "imported": sum(1 for x in results if "id" in x and not x.get("duplicate")),
                    "duplicates": sum(1 for x in results if x.get("duplicate")),
                    "errors": sum(1 for x in results if "error" in x)})
    except Exception as exc:
        return _error(f"{type(exc).__name__}: {exc}", 400)


async def fit_item(request: Request):
    if not _session_user(request): return _error("unauthorized", 401)
    fit_id = int(request.path_params["fit_id"])
    fit = request.app.state.fit
    try:
        if request.method == "DELETE":
            return _ok(await asyncio.to_thread(fit.delete, fit_id))
        return _ok(await asyncio.to_thread(fit.summary, fit_id))
    except KeyError as exc: return _error(str(exc), 404)
    except Exception as exc: return _error(str(exc), 400)


async def fit_xml(request: Request):
    if not _session_user(request): return _error("unauthorized", 401)
    try:
        fit_id = int(request.path_params["fit_id"])
        message = request.query_params.get("message") or None
        every_n = max(1, int(request.query_params.get("every_n", 1)))
        offset = max(0, int(request.query_params.get("offset", 0)))
        text = await asyncio.to_thread(request.app.state.fit.xml_text, fit_id, message, every_n)
        chunk = text[offset:offset + 60000]
        return _ok({"fit_id": fit_id, "format": "xml", "total_chars": len(text), "offset": offset,
                    "next_offset": offset + len(chunk) if offset + len(chunk) < len(text) else None, "content": chunk})
    except KeyError as exc: return _error(str(exc), 404)
    except Exception as exc: return _error(str(exc), 400)


async def fit_tcx(request: Request):
    if not _session_user(request): return _error("unauthorized", 401)
    try:
        fit_id = int(request.path_params["fit_id"])
        path = await asyncio.to_thread(request.app.state.fit.tcx, fit_id)
        return FileResponse(path, media_type="application/vnd.garmin.tcx+xml", filename=path.name)
    except KeyError as exc: return _error(str(exc), 404)
    except Exception as exc: return _error(str(exc), 400)


async def weather_catalog(request: Request):
    place = request.query_params.get("place") or None
    return await api_guard(request, lambda: asyncio.to_thread(request.app.state.weather.sources_catalog, place))

async def weather_locations(request: Request):
    q = request.query_params.get("q") or None
    return await api_guard(request, lambda: asyncio.to_thread(request.app.state.weather.lamma_locations, q))

async def weather_forecast(request: Request):
    p = request.query_params.get("place") or "Firenze"
    refresh = request.query_params.get("refresh") == "1"
    return await api_guard(request, lambda: asyncio.to_thread(request.app.state.weather.lamma_forecast, p, 0, 60000, refresh))

async def weather_bulletin(request: Request):
    refresh = request.query_params.get("refresh") == "1"
    return await api_guard(request, lambda: asyncio.to_thread(request.app.state.weather.lamma_bulletin, 0, 60000, refresh))

async def weather_stations(request: Request):
    station = request.query_params.get("station") or None
    limit = max(1, min(int(request.query_params.get("limit", 200)), 1000))
    return await api_guard(request, lambda: asyncio.to_thread(request.app.state.weather.lamma_stations_dump, station, limit))

async def weather_meteoam(request: Request):
    place = request.query_params.get("place") or "Firenze"
    preset = request.query_params.get("preset", "preset1")
    if preset not in {"preset1", "preset2"}: return _error("preset deve essere preset1 o preset2")
    return await api_guard(request, lambda: asyncio.to_thread(request.app.state.weather.meteoam_forecast, place, None, None, preset, 0, 60000, request.query_params.get("refresh") == "1"))

async def weather_metar(request: Request):
    icao = request.query_params.get("icao") or core.TOSCANA_ICAO
    kind = request.query_params.get("kind", "metar").lower()
    if kind not in {"metar", "taf"}: return _error("kind deve essere metar o taf")
    hours = max(1, min(int(request.query_params.get("hours", 6)), 72))
    return await api_guard(request, lambda: asyncio.to_thread(request.app.state.weather.metar, icao, kind, hours))

async def weather_sir_stations(request: Request):
    q = request.query_params.get("q") or None
    limit = max(1, min(int(request.query_params.get("limit", 50)), 500))
    return await api_guard(request, lambda: asyncio.to_thread(request.app.state.weather.sir_stations, q, limit))

async def weather_sir_daily(request: Request):
    station = request.query_params.get("station_id", "")
    if not station: return _error("station_id obbligatorio")
    year = int(request.query_params["year"]) if request.query_params.get("year") else None
    return await api_guard(request, lambda: asyncio.to_thread(request.app.state.weather.sir_daily, station, year, 0, 60000))

async def weather_sir_network(request: Request):
    kind = request.query_params.get("kind", "pluviometri")
    q = request.query_params.get("q") or None
    limit = max(1, min(int(request.query_params.get("limit", 100)), 1000))
    return await api_guard(request, lambda: asyncio.to_thread(request.app.state.weather.sir_network, kind, q, limit))

async def weather_cfr(request: Request):
    refresh = request.query_params.get("refresh") == "1"
    return await api_guard(request, lambda: asyncio.to_thread(request.app.state.weather.cfr_bulletin, refresh))

async def weather_province_stations(request: Request):
    province = request.query_params.get("province") or None
    kinds = request.query_params.getlist("kind") or None
    refresh = request.query_params.get("refresh") == "1"
    registry = request.query_params.get("registry") == "1"
    return await api_guard(request, lambda: asyncio.to_thread(request.app.state.weather.province_stations, province, kinds, refresh, registry, 0, 60000))

async def weather_download(request: Request):
    if not _session_user(request): return _error("unauthorized", 401)
    try:
        body = await request.json()
        args = {k: body.get(k) for k in ("place", "sources", "province", "lat", "lon", "station_ids", "kinds", "icao", "year", "network_kinds", "refresh", "max_chars_each") if k in body}
        return await api_guard(request, lambda: asyncio.to_thread(request.app.state.weather.download_location_data, **args))
    except Exception as exc: return _error(str(exc), 400)

async def weather_update(request: Request):
    if not _session_user(request): return _error("unauthorized", 401)
    try:
        body = await request.json()
        place = body.get("place") or None
        province = body.get("province") or None
        return await api_guard(request, lambda: asyncio.to_thread(request.app.state.weather.full_update, place, province))
    except Exception as exc: return _error(str(exc), 400)

async def weather_cache(request: Request):
    source = request.query_params.get("source") or None
    limit = max(1, min(int(request.query_params.get("limit", 100)), 1000))
    return await api_guard(request, lambda: asyncio.to_thread(lambda: {"items": request.app.state.weather.cache_list(source, limit)}))

async def weather_snapshot(request: Request):
    key = request.query_params.get("key", "")
    if not key: return _error("key obbligatoria")
    offset = max(0, int(request.query_params.get("offset", 0)))
    history = max(0, int(request.query_params.get("history", 0)))
    return await api_guard(request, lambda: asyncio.to_thread(request.app.state.weather.snapshot, key, offset, 60000, history))

async def settings(request: Request):
    if not _session_user(request): return _error("unauthorized", 401)
    cfg = request.app.state.config
    if request.method == "GET":
        return _ok({"province": cfg.d.get("province", "FI"), "place": cfg.d.get("place", ""),
                    "autostart": bool(cfg.d.get("autostart", True)), "update_on_start": False,
                    "mcp_transport": "HTTP sulla stessa origine web", "mcp_path": "/mcp",
                    "storage": "Neon PostgreSQL + Object Storage"})
    try:
        body = await request.json()
        province = body.get("province", cfg.d.get("province", "FI"))
        province = core.norm_province(province)
        cfg.d.update(province=province or "", place=str(body.get("place", cfg.d.get("place", ""))).strip(),
                     autostart=bool(body.get("autostart", cfg.d.get("autostart", True))),
                     update_on_start=False)
        cfg.save()
        request.app.state.weather.province = province
        return _ok({"saved": True})
    except Exception as exc: return _error(str(exc), 400)

async def logs(request: Request):
    if not _session_user(request): return _error("unauthorized", 401)
    store = request.app.state.store
    if request.method == "DELETE":
        store.clear_logs()
        return _ok({"cleared": True})
    try:
        return _ok({"lines": store.log_lines(500)})
    except Exception as exc: return _error(str(exc), 500)


@asynccontextmanager
async def lifespan(app: Starlette):
    root = Path(os.getenv("FWM_DATA", "/tmp/fitwxmcp")).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    _secret()  # fallisce all'avvio se il segreto di sessione non è configurato
    if not (os.getenv("FITWX_UI_PASSWORD") is not None or os.getenv("UI_PASSWORD_HASH")):
        raise RuntimeError("Imposta FITWX_UI_PASSWORD oppure UI_PASSWORD_HASH")
    core.setup_logging(root, to_stderr=True)
    store = core.Store(root)
    db_log_handler = core.VercelLogHandler()
    db_log_handler.setFormatter(logging.Formatter("%(name)s: %(message)s"))
    logging.getLogger("fitwx").addHandler(db_log_handler)
    fit = core.FitService(store)
    weather = core.Weather(store)
    cfg = core.Config(root / "config.json")
    try:
        weather.province = core.norm_province(cfg.d.get("province"))
    except ValueError:
        weather.province = "FI"
    app.state.store, app.state.fit, app.state.weather, app.state.config = store, fit, weather, cfg
    core.STORE, core.FIT, core.WX = store, fit, weather
    class _NoopWatcher:
        def __init__(self):
            import threading
            self.stop_ev = threading.Event()
        def start(self): pass
        def join(self, timeout=None): pass
    watcher = _NoopWatcher()
    app.state.watcher = watcher
    # Mount the original MCP tool/resource/prompt surface under the same web origin.
    token = os.getenv("FITWX_MCP_TOKEN", "")
    if len(token) < 24:
        raise RuntimeError("FITWX_MCP_TOKEN deve essere configurato con almeno 24 caratteri")
    srv, v2 = core.build_mcp("0.0.0.0", int(os.getenv("FITWX_MCP_PORT", "8765")))
    # Conserva l'app Starlette originale per il lifespan MCP. TokenMiddleware è
    # un ASGI wrapper puro e non espone .router.
    raw_mcp_app = srv.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0") if v2 else srv.streamable_http_app()
    app.state.mcp_app = core.TokenMiddleware(raw_mcp_app, token)
    log.info("FitWxMCP Web %s avviato; dati in %s", core.VERSION, root)
    try:
        # Il lifespan appartiene all'app MCP originale, prima del wrapper Bearer.
        async with raw_mcp_app.router.lifespan_context(raw_mcp_app):
            # Le funzioni serverless non devono avviare aggiornamenti in background.
            yield
    finally:
        watcher.stop_ev.set()
        watcher.join(timeout=5)
        weather.http.close()
        try:
            store.db.close()
        except Exception:
            pass


routes = [
    Route("/", home), Route("/api/ui/", auth, methods=["GET", "POST"]),
    Route("/api/dashboard", dashboard), Route("/api/fit", fit_collection, methods=["GET", "POST"]),
    Route("/api/fit/{fit_id:int}", fit_item, methods=["GET", "DELETE"]),
    Route("/api/fit/{fit_id:int}/xml", fit_xml), Route("/api/fit/{fit_id:int}/tcx", fit_tcx),
    Route("/api/weather/catalog", weather_catalog), Route("/api/weather/locations", weather_locations),
    Route("/api/weather/forecast", weather_forecast), Route("/api/weather/bulletin", weather_bulletin),
    Route("/api/weather/stations", weather_stations), Route("/api/weather/meteoam", weather_meteoam),
    Route("/api/weather/metar", weather_metar), Route("/api/weather/sir/stations", weather_sir_stations),
    Route("/api/weather/sir/daily", weather_sir_daily), Route("/api/weather/sir/network", weather_sir_network),
    Route("/api/weather/cfr", weather_cfr), Route("/api/weather/province-stations", weather_province_stations),
    Route("/api/weather/download", weather_download, methods=["POST"]), Route("/api/weather/update", weather_update, methods=["POST"]),
    Route("/api/weather/cache", weather_cache), Route("/api/weather/snapshot", weather_snapshot),
    Route("/api/settings", settings, methods=["GET", "POST"]), Route("/api/logs", logs, methods=["GET", "DELETE"]),
]

app = Starlette(routes=routes, lifespan=lifespan)
# Mount after route definitions; Starlette dispatches earlier API routes first.
async def mcp_dispatch(scope, receive, send):
    if not app.state.config.d.get("autostart", True):
        body = b"MCP disattivato dalle impostazioni FitWxMCP"
        await send({"type": "http.response.start", "status": 503,
                    "headers": [(b"content-type", b"text/plain; charset=utf-8"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})
        return
    await app.state.mcp_app(scope, receive, send)

# FastMCP espone già il proprio endpoint interno /mcp: montiamo l'app sulla root
# soltanto dopo tutte le route web, così /mcp resta /mcp e non diventa /mcp/mcp.
app.router.routes.append(Mount("/", app=mcp_dispatch))
