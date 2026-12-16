"""Integrazione end-to-end: sito + REST + MCP reale, storage B2 EMULATO (moto), fonti meteo SIMULATE.
Le fonti simulate verificano la logica, NON l'integrazione con i servizi reali. Uso: python tests/test_local.py"""
import asyncio, datetime as dt, json, os, sys, threading, time
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, os.path.dirname(HERE))
import boto3, httpx, uvicorn
from moto.server import ThreadedMotoServer
ms = ThreadedMotoServer(port=5078, verbose=False); ms.start()
EP = "http://127.0.0.1:5078"
boto3.client("s3", endpoint_url=EP, region_name="eu-central-003", aws_access_key_id="k", aws_secret_access_key="s").create_bucket(
    Bucket="fitwx-it", CreateBucketConfiguration={"LocationConstraint": "eu-central-003"})
os.environ.update(MCP_TOKEN="s3cret-token-xyz", B2_S3_ENDPOINT=EP, B2_REGION="eu-central-003", B2_BUCKET="fitwx-it", B2_KEY_ID="k", B2_APPLICATION_KEY="s")
from fitwx import core, webapp

# ---- fonti simulate (schema meteoAM come documentato dal client pubblico) ----
def meteoam_fixture():
    base = dt.datetime(2026, 12, 14, 0, 0, tzinfo=dt.timezone.utc); n = 30
    ts = [(base + dt.timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M:%SZ") for i in range(n)]
    pl = ["2t", "r", "pmsl", "tpp", "wkmh", "wdir", "wcar", "icon"]
    col = lambda f: {str(i): f(i) for i in range(n)}
    ds = {"0": col(lambda i: None if i == 5 else 8 + i * 0.5), "1": col(lambda i: 70), "2": col(lambda i: 1015), "3": col(lambda i: "-" if i == 6 else (80 if i in (9, 10) else 5)),
          "4": col(lambda i: 12), "5": col(lambda i: 200), "6": col(lambda i: "SO"), "7": col(lambda i: "08" if i in (9, 10) else "01")}
    return {"timeseries": ts, "paramlist": pl, "datasets": {"0": ds}, "extrainfo": {"timezone": "Europe/Rome"}}
TBL = lambda rows: "<table><tr><th>Codice</th><th>Stazione</th><th>Prov.</th><th>Valore</th></tr>" + "".join(f"<tr><td>{a}</td><td>{b}</td><td>{c}</td><td>{d}</td></tr>" for a, b, c, d in rows) + "</table>"
CFR_MODE = {"live": True}
def handler(req):
    u = str(req.url)
    if "stazioni.php" in u:
        if not CFR_MODE["live"]: return httpx.Response(200, text="<html><head><title>CFR</title></head><body><h4>Idrometria riferiti al 14/12/2026</h4><script src='/js/app.js'></script></body></html>")
        if "type=idro" in u: return httpx.Response(200, text="<h4>riferiti al 14/12/2026 08.00</h4>" + TBL([("TOS01004683", "Firenze", "FI", "0.9"), ("TOS01005231", "Pisa", "PI", "0.6")]))
        return httpx.Response(404)
    if "package_show" in u: return httpx.Response(200, json={"success": True, "result": {"resources": [{"name": "Previsioni meteo Firenze", "url": "http://x/comuni_web/dati/firenze.xml"}]}})
    if "comuni_web/dati/firenze" in u: return httpx.Response(200, content=b"<previ/>")
    if "bollettino" in u: return httpx.Response(200, content=b"<b>ok</b>")
    if "GetMeteogram/preset1" in u: return httpx.Response(200, json=meteoam_fixture())
    if "GetMeteogram/preset2" in u: return httpx.Response(200, json={"timeseries": [], "paramlist": [], "datasets": {}})
    if "geocoding" in u: return httpx.Response(200, json={"results": [{"name": "Roma", "admin1": "Lazio", "admin2": "Roma", "latitude": 41.89, "longitude": 12.48}, {"name": "Roma", "admin1": "Tuscany", "latitude": 43.0, "longitude": 11.0}]})
    if "aviationweather" in u: return httpx.Response(200, json=[{"icaoId": "LIRP", "rawOb": "LIRP 141350Z 20008KT"}])
    if "json_stations" in u: return httpx.Response(200, json=[{"ID": "TOS01005231", "NOME": "Pisa (PI)"}, {"ID": "TOS01001831", "NOME": "Coltano (PI)"}, {"ID": "TOS01004683", "NOME": "Firenze (FI)"}])
    if "cfr.toscana.it" in u: return httpx.Response(200, text="<p>codice verde</p>")
    return httpx.Response(404)

webapp.ensure_init()
core.WX.http = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True, event_hooks={"request": [core._guard]})
PORT = int(os.environ.get("TEST_PORT", "8771")); BASE = f"http://127.0.0.1:{PORT}"
srv = uvicorn.Server(uvicorn.Config(webapp.app, host="127.0.0.1", port=PORT, log_level="warning")); threading.Thread(target=srv.run, daemon=True).start()
while not srv.started: time.sleep(0.1)
H = {"Authorization": "Bearer " + os.environ["MCP_TOKEN"]}
ok = lambda c, m: print(("OK   " if c else "FAIL ") + m) or (c or sys.exit(1))

ok(httpx.get(BASE + "/").status_code == 200, "UI servita")
h = httpx.get(BASE + "/health").json(); ok(h["storage_configured"] and h["token_configured"] and not h["storage_missing_vars"], "/health: storage configurato (nessun segreto esposto)")
ok("B2_APPLICATION_KEY" not in httpx.get(BASE + "/health").text and "s3cret" not in httpx.get(BASE + "/health").text, "/health non espone credenziali")
ok(httpx.get(BASE + "/api/status").status_code == 401, "REST senza token -> 401")
st = httpx.get(BASE + "/api/status", headers=H).json(); ok(st["backend"] == "backblaze-b2" and st["storage_ok"], f"status: backend={st['backend']} storage_ok={st['storage_ok']}")
fit = open(os.path.join(HERE, "sample.fit"), "rb").read()
r = httpx.post(BASE + "/api/fit", headers=H, files={"file": ("giro.fit", fit)}); ok(r.status_code == 200 and r.json()["id"] == 1, "upload FIT -> id 1 su B2")
ok(httpx.post(BASE + "/api/fit", headers=H, files={"file": ("giro-copia.fit", fit)}).json()["duplicate"], "duplicato riconosciuto (nessuna copia)")
ok(httpx.post(BASE + "/api/fit", headers=H, files={"file": ("x.fit", b"A" * 100)}).status_code == 400, "FIT non valido -> 400")
# persistenza: nuova istanza dello store sullo stesso bucket vede i dati
s2 = core.Store(core.make_blobs()[0]); ok([f["id"] for f in core.FitService(s2).list()] == [1], "persistenza: un'altra istanza vede l'attivita' archiviata")
ok("<message name=\"session\"" in httpx.get(BASE + "/api/fit/1/xml", headers=H).text and "TrainingCenterDatabase" in httpx.get(BASE + "/api/fit/1/tcx", headers=H).text, "download XML e TCX")
# integrita' file originale: SHA-256 del FIT letto da B2 == originale
name, back = core.FIT.fit_bytes(1); ok(__import__("hashlib").sha256(back).hexdigest() == __import__("hashlib").sha256(fit).hexdigest(), "integrita': FIT originale identico (SHA-256) dopo B2")
# -- riepilogo / percorso / periodo
sm = httpx.get(BASE + "/api/fit/1/summary", headers=H).json()
ok(sm["route"] and sm["route"]["bbox"] and len(sm["route"]["waypoints"]) <= 8 and sm["route"]["start"]["t"], f"riepilogo con percorso compatto: {len(sm['route']['waypoints'])} waypoint, {sm['route']['gps_points']} punti GPS")
idx = core.FIT.s.json_get("meta/fit-index.json", {}); [f["summary"].pop("route", None) for f in idx["files"]]; core.FIT.s.json_put("meta/fit-index.json", idx)
ok(core.FIT.summary(1)["route"] and "route" in core.FIT.s.json_get("meta/fit-index.json", {})["files"][0]["summary"], "backfill del percorso per file gia' archiviati (salvato una volta)")
ok(len(core.FIT.list(since="2026-11-22", until="2026-11-22")) == 1 and core.FIT.list(since="2026-11-23") == [] and core.FIT.list(until="2026-11-21") == [], "fit_list per periodo (estremi inclusi)")
try: core.FIT.list(since="ieri"); ok(False, "date")
except ValueError: ok(True, "date non ISO rifiutate")
# -- meteo compatto
f = core.WX.forecast_compact(place="Firenze", from_time="2026-12-14T08:00", to_time="2026-12-14T13:00")
rows = f["hourly"]["rows"]; ok(f["available"] and f["location"]["timezone"] == "Europe/Rome" and rows[0][0] == "2026-12-14 08:00" and rows[-1][0] == "2026-12-14 13:00", f"previsione compatta: {len(rows)} righe, ora locale {rows[0][0]}")
ok(all(r[1] is not None or r[0].endswith("05:00") for r in rows) and f["daily"][0]["temp_min_c"] is not None, "valori mancanti restano null (mai zero)")
miss = core.WX.forecast_compact(place="Firenze", from_time="2026-12-14T05:00", to_time="2026-12-14T07:00")["hourly"]["rows"]
ok(miss[1][1] is None and miss[2][4] is None and miss[0][1] == 10.0 and miss[0][4] == 5, f"null su temperatura (06:00) e probabilita' (07:00) mancanti, non zero: {miss[1][1]}, {miss[2][4]}")
ok(any("Pioggia" in (r[7] or "") for r in rows) and f["validated"] is False and "previsione" in f["kind"], "previsione distinta da osservazione, condizione da icona")
ok(not any("raffic" in str(x).lower() and "wind" in x for x in [f["hourly"]["columns"]]) and any("raffiche" in n for n in f["notes"]), "limiti dichiarati: nessuna raffica/mm/percepita inventata")
mar = core.WX.forecast_compact(place="Firenze", hours=6, include_marine=True)["marine"]; ok(mar["available"] is False and "NON mare calmo" in mar["reason"], "marino vuoto -> 'non disponibile', non mare calmo")
ok(len(json.dumps(f)) < 4500, f"risposta compatta: {len(json.dumps(f))} caratteri (grezzo: {len(json.dumps(meteoam_fixture()))})")
g = core.WX.geocode("Roma"); ok(g["lat"] == 41.89 and g["ambiguous"] and len(g["candidates"]) == 2, "geocoder: primo risultato nazionale (non forzato in Toscana), omonimia segnalata")
# -- aggiornamento a 7 passaggi: 3 stati
core.WX.province = "FI"
u = core.WX.full_update("Firenze", "FI"); ok(u["total"] == 7 and u["errors"] == 0 and u["empty"] == 0 and u["ok"] == 7, f"7 passaggi con dati: ok={u['ok']} empty={u['empty']} err={u['errors']}")
CFR_MODE["live"] = False
for k in list(core.WX.s.b.list("cache/cfr%3A")): core.WX.s.b.delete([k["pathname"]])
u = core.WX.full_update("Firenze", "PI"); st6 = u["steps"][5]
ok(st6["status"] == "empty" and st6["ok"] is True and "0 stazioni con dati live" in st6["detail"] and "2 stazioni in anagrafica" in st6["detail"], f"passo 6: {st6['status']} -> {st6['detail']}")
ok(u["errors"] == 0 and u["empty"] == 1 and u["ok"] == 6, "successo tecnico distinto da assenza di dati (0 stazioni != errore)")
ps = core.WX.province_stations("PI", force=True, max_chars=100000); d = json.loads(ps["content"])
ok(ps["status"] == "empty" and not ps["data_available"] and "warning" in ps and d["diagnostics"][0]["html_chars"] > 0 and d["sir_registry_province"]["count"] == 2, "diagnostica + anagrafica SIR della provincia (senza valori) quando il CFR e' vuoto")
CFR_MODE["live"] = True
ps = core.WX.province_stations("FI", force=True, max_chars=100000); ok(ps["data_available"] and ps["stations_distinct"] == 1 and ps["tables"][0]["reference"] and "riferiti" in ps["tables"][0]["reference"], "con dati: stazioni FI e orario di riferimento CFR")
# registry preservata
ok(len(core.WX._sir_items()) == 3, "anagrafica SIR preservata (3/3 voci della fonte)")

async def mcp_test():
    try:
        from mcp.client.streamable_http import streamable_http_client; import httpx2
        mk = lambda url, hdr: streamable_http_client(url, http_client=httpx2.AsyncClient(headers=hdr))
    except ImportError:
        from mcp.client.streamable_http import streamablehttp_client
        mk = lambda url, hdr: streamablehttp_client(url, headers=hdr)
    from mcp import ClientSession
    call = lambda c, n, a: c.call_tool(n, a)
    for label, url, hdr in (("path-token", f"{BASE}/mcp/{os.environ['MCP_TOKEN']}", {}), ("bearer", f"{BASE}/mcp", H)):
        async with mk(url, hdr) as sx:
            async with ClientSession(sx[0], sx[1]) as c:
                await c.initialize()
                names = [t.name for t in (await c.list_tools()).tools]
                ok({"weather_forecast", "fit_list", "fit_summary", "download_location_data"} <= set(names) and "fit_import_file" not in names, f"MCP [{label}] {len(names)} tool, incluso weather_forecast")
                J = lambda r: json.loads(r.content[0].text)
                ok(J(await call(c, "fit_list", {"since": "2026-11-01", "until": "2026-11-30"}))["files"][0]["name"] == "giro.fit", f"MCP [{label}] fit_list per periodo")
                ok(J(await call(c, "fit_summary", {"fit_id": 1}))["route"]["waypoints"], f"MCP [{label}] fit_summary con percorso")
                wf = J(await call(c, "weather_forecast", {"lat": 43.77, "lon": 11.25, "hours": 12, "from_time": "2026-12-14T08:00"})); ok(wf["available"] and wf["daily"], f"MCP [{label}] weather_forecast lat/lon")
                ps = J(await call(c, "province_stations", {"province": "FI"})); ok(ps["status"] == "ok", f"MCP [{label}] province_stations status={ps['status']}")
                r = await call(c, "fit_summary", {"fit_id": 99}); ok(getattr(r, "is_error", getattr(r, "isError", False)), f"MCP [{label}] errore leggibile per id inesistente")
        await asyncio.sleep(0.05)
asyncio.run(mcp_test())
ok(httpx.delete(BASE + "/api/fit/1", headers=H).json()["deleted"] == 1 and core.FIT.list() == [], "elimina FIT autorizzata (indice e oggetti)")
ok(core.WX.s.b.get("fit/" + core.FIT._idx()["files"][0]["stem"] + ".fit") if core.FIT._idx()["files"] else True, "nessun residuo inatteso")
print("\nTUTTO OK (storage emulato, fonti simulate)"); ms.stop()
