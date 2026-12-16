# -*- coding: utf-8 -*-
"""App ASGI per Vercel: sito web (UI + REST) e server MCP stateless su /mcp.

Autenticazione (variabile d'ambiente MCP_TOKEN, obbligatoria):
  - REST/UI:   Authorization: Bearer <MCP_TOKEN>
  - MCP:       Authorization: Bearer <MCP_TOKEN>   oppure   URL  /mcp/<MCP_TOKEN>   (per i client che non permettono header)
"""
import asyncio
import hmac
import json
import logging
import os
import re
import threading

import httpx

from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse

from . import core
from .webui import INDEX_HTML

log = logging.getLogger("fitwx")
logging.basicConfig(level=logging.INFO)
MAX_UPLOAD = 4_400_000          # il limite di Vercel per il corpo della richiesta e' ~4.5 MB

_init_lock = threading.Lock()
_ready = False


def ensure_init() -> None:
    """Inizializza storage e singleton una sola volta per istanza della funzione (poi riusati finche' e' 'calda')."""
    global _ready
    if _ready:
        core.apply_settings()
        return
    with _init_lock:
        if not _ready:
            blobs, backend = core.make_blobs()
            core.init(core.Store(blobs, backend))
            _ready = True
            log.info("Storage: %s", backend)


def _token() -> str:
    return os.environ.get("MCP_TOKEN", "")


def _ok(candidate: str | None) -> bool:
    t = _token()
    return bool(t and candidate) and hmac.compare_digest(candidate.encode(), t.encode())


def _bearer(headers) -> str | None:
    h = headers.get("authorization", "")
    return h[7:].strip() if h[:7].lower() == "bearer " else headers.get("x-api-key")


api = FastAPI(title="FitWx MCP", docs_url=None, redoc_url=None, openapi_url=None)


async def auth(request: Request) -> None:
    if not _token():
        raise HTTPException(503, "MCP_TOKEN non configurato nel progetto Vercel")
    if not _ok(_bearer(request.headers)):
        raise HTTPException(401, "Token non valido")
    await asyncio.to_thread(ensure_init)


async def bg(fn, *a, **k):
    try:
        return await asyncio.to_thread(fn, *a, **k)
    except (ValueError, KeyError, LookupError) as e:
        raise HTTPException(400, str(e))
    except core.StorageError as e:
        raise HTTPException(502, f"Storage non disponibile: {e}")
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Fonte meteo non raggiungibile: {type(e).__name__}")


@api.get("/", response_class=HTMLResponse)
async def index():
    return HTMLResponse(INDEX_HTML, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                                              "Referrer-Policy": "no-referrer"})


@api.get("/health")
async def health():
    return {"ok": True, "version": core.VERSION, "token_configured": bool(_token()),
            "storage_configured": core.b2_configured(),
            "storage_missing_vars": [v for v in core.B2_VARS if not os.environ.get(v)]}


@api.get("/api/status", dependencies=[Depends(auth)])
async def status():
    info = await bg(core.t_storage_info)
    info["provinces"] = core.PROVINCES
    return info


@api.get("/api/settings", dependencies=[Depends(auth)])
async def get_settings():
    return await bg(core.STORE.settings, 0)


@api.put("/api/settings", dependencies=[Depends(auth)])
async def put_settings(request: Request):
    body = await request.json()
    prov = core.norm_province(body.get("province"))
    return await bg(core.STORE.save_settings, {"province": prov or "", "place": (body.get("place") or "").strip()[:80]})


# ---------------- FIT ----------------
@api.get("/api/fit", dependencies=[Depends(auth)])
async def fit_list():
    return {"files": await bg(core.FIT.list, 500)}


@api.post("/api/fit", dependencies=[Depends(auth)])
async def fit_upload(file: UploadFile = File(...)):
    data = await file.read()
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, "File troppo grande per l'upload diretto (max ~4.4 MB)")
    if not (file.filename or "").lower().endswith(".fit"):
        raise HTTPException(400, "Serve un file .fit")
    return await bg(core.FIT.import_bytes, data, file.filename)


@api.get("/api/fit/{fid}/summary", dependencies=[Depends(auth)])
async def fit_summary(fid: int):
    return await bg(core.FIT.summary, fid)


@api.get("/api/fit/{fid}/xml", dependencies=[Depends(auth)])
async def fit_xml(fid: int):
    row = await bg(core.FIT.row, fid)
    text = await bg(core.FIT.xml_text, fid)
    return Response(text, media_type="application/xml", headers={"Content-Disposition": f'attachment; filename="{row["stem"]}.xml"'})


@api.get("/api/fit/{fid}/tcx", dependencies=[Depends(auth)])
async def fit_tcx(fid: int):
    row = await bg(core.FIT.row, fid)
    _, text = await bg(core.FIT.tcx, fid)
    return Response(text, media_type="application/xml", headers={"Content-Disposition": f'attachment; filename="{row["stem"]}.tcx"'})


@api.delete("/api/fit/{fid}", dependencies=[Depends(auth)])
async def fit_delete(fid: int):
    return await bg(core.FIT.delete, fid)


# ---------------- Meteo e stazioni ----------------
@api.post("/api/update", dependencies=[Depends(auth)])
async def update(request: Request):
    """Aggiornamento SINCRONO con avanzamento in streaming (NDJSON): la pagina resta in attesa fino alla fine."""
    body = await request.json() if (await request.body()) else {}
    s = core.STORE.settings(0)
    prov = body.get("province", s.get("province"))
    place = (body.get("place") or s.get("place") or "").strip() or None
    core.norm_province(prov)                                   # validazione (ValueError -> 400)
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()

    def prog(i, n, label, state, det):
        loop.call_soon_threadsafe(q.put_nowait, {"i": i, "n": n, "step": label, "state": state, "detail": det})

    async def gen():
        task = asyncio.create_task(asyncio.to_thread(core.WX.full_update, place, prov, prog))
        while True:
            try:
                yield json.dumps(await asyncio.wait_for(q.get(), 0.4)) + "\n"
            except asyncio.TimeoutError:
                if task.done() and q.empty():
                    break
        try:
            yield json.dumps({"done": True, **(await task)}) + "\n"
        except Exception as e:
            yield json.dumps({"done": True, "error": f"{type(e).__name__}: {e}"}) + "\n"
    return StreamingResponse(gen(), media_type="application/x-ndjson", headers={"Cache-Control": "no-store"})


@api.post("/api/sync/{what}", dependencies=[Depends(auth)])
async def sync(what: str):
    if what == "lamma":
        return await bg(core.WX.lamma_sync_all)
    if what == "meteoam":
        return await bg(core.WX.meteoam_sync)
    raise HTTPException(404, "usa 'lamma' o 'meteoam'")


@api.get("/api/stations", dependencies=[Depends(auth)])
async def stations(province: str | None = None, refresh: bool = False):
    r = await bg(core.WX.province_stations, province, None, refresh, False, 0, 400_000)
    if r.get("next_offset") is not None:
        raise HTTPException(413, "Risposta troppo grande: usa il tool MCP province_stations con offset")
    return json.loads(r["content"])


@api.get("/api/cache", dependencies=[Depends(auth)])
async def cache_list(source: str | None = None):
    return {"items": await bg(core.WX.cache_list, source, 200)}


@api.get("/api/sources", dependencies=[Depends(auth)])
async def sources(place: str | None = None):
    return await bg(core.WX.sources_catalog, place)


# =============================================================================
# Gateway: /mcp -> server MCP stateless, resto -> FastAPI
# =============================================================================
async def _plain(send, status: int, text: str, extra: list | None = None):
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json")] + (extra or [])})
    await send({"type": "http.response.body", "body": json.dumps({"error": text}).encode()})


async def handle_mcp(scope, receive, send):
    if not _token():
        return await _plain(send, 503, "MCP_TOKEN non configurato nel progetto Vercel")
    path = scope["path"].rstrip("/")
    headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
    m = re.fullmatch(r"/mcp/([^/]+)", path)
    if not (_ok(_bearer(headers)) or (m and _ok(m.group(1)))):
        return await _plain(send, 401, "Unauthorized", [(b"www-authenticate", b'Bearer realm="fitwx"')])
    await asyncio.to_thread(ensure_init)
    inner = core.mcp_asgi_app()                           # nuova istanza per richiesta: niente stato tra invocazioni
    sc = dict(scope, path="/mcp", raw_path=b"/mcp", root_path="")
    async with inner.router.lifespan_context(inner):
        await inner(sc, receive, send)


class Gateway:
    def __init__(self, web):
        self.web = web

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and (scope["path"] == "/mcp" or scope["path"].startswith("/mcp/")):
            return await handle_mcp(scope, receive, send)
        await self.web(scope, receive, send)


app = Gateway(api)
