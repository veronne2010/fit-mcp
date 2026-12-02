#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
FitWx MCP  -  server MCP locale per file .fit + meteo Toscana (LaMMA, meteoAM, SIR, CFR)

Modalita':
  fitwx_mcp.py              -> UI (tkinter) + server MCP HTTP su 127.0.0.1:8765/mcp
  fitwx_mcp.py --headless   -> solo server HTTP, senza UI
  fitwx_mcp.py --stdio      -> server MCP via stdio (per Claude Desktop / Claude Code)

Dati persistenti: %LOCALAPPDATA%\\FitWxMCP  (override: variabile FWM_DATA o --data)
Dipendenze: pip install -r requirements.txt   (Python >= 3.10)
"""
import argparse
import asyncio
import base64
import csv
import datetime as dt
import functools
import hashlib
import io
import json
import logging
import logging.handlers
import os
import queue
import re
import shutil
import socket
import sqlite3
import sys
import threading
import time
import unicodedata
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import fitdecode
import httpx

APP = "FitWxMCP"
VERSION = "1.0.0"
DEFAULT_PORT = 8765
DEFAULT_CHARS = 60_000          # dimensione pagina per le risposte lunghe
log = logging.getLogger("fitwx")


# =============================================================================
# Utilita'
# =============================================================================
def data_root(override: str | None = None) -> Path:
    if override:
        return Path(override)
    if os.environ.get("FWM_DATA"):
        return Path(os.environ["FWM_DATA"])
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    return Path(base) / APP


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def safe_name(s: str, maxlen: int = 80) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", s).strip("._") or "x"
    if len(s) > maxlen:
        s = s[: maxlen - 9] + "_" + hashlib.sha1(s.encode()).hexdigest()[:8]
    return s


def slugify(name: str) -> str:
    n = unicodedata.normalize("NFKD", name)
    n = "".join(c for c in n if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]", "", n.lower())


def decode_bytes(b: bytes) -> str:
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        return b.decode("cp1252", errors="replace")


def page(meta: dict, text: str, key: str, offset: int = 0, max_chars: int = DEFAULT_CHARS) -> dict:
    """Risposta paginata: evita di inondare il contesto del client MCP."""
    offset = max(0, int(offset))
    max_chars = max(1000, min(int(max_chars), 400_000))
    chunk = text[offset: offset + max_chars]
    nxt = offset + len(chunk)
    return {**meta, "key": key, "total_chars": len(text), "offset": offset,
            "next_offset": nxt if nxt < len(text) else None, "content": chunk}


# =============================================================================
# Persistenza: file su disco + indice SQLite (WAL)
# =============================================================================
class Store:
    def __init__(self, root: Path):
        self.root = root
        for d in ("fit", "xml", "tcx", "weather", "inbox", "logs"):
            (root / d).mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(root / "index.db", check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;
            CREATE TABLE IF NOT EXISTS fit(
                id INTEGER PRIMARY KEY AUTOINCREMENT, sha256 TEXT UNIQUE, name TEXT, size INTEGER,
                imported_at TEXT, sport TEXT, sub_sport TEXT, start_time TEXT, duration_s REAL,
                distance_m REAL, records INTEGER, summary TEXT, fit_path TEXT, xml_path TEXT);
            CREATE TABLE IF NOT EXISTS cache(
                key TEXT PRIMARY KEY, source TEXT, fetched_at REAL, path TEXT, ext TEXT, size INTEGER);
        """)

    def q(self, sql: str, args: tuple = ()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def x(self, sql: str, args: tuple = ()) -> int:
        with self.lock:
            return self.db.execute(sql, args).lastrowid

    # ---- cache meteo ------------------------------------------------------
    def cache_lookup(self, key: str) -> dict | None:
        r = self.q("SELECT * FROM cache WHERE key=?", (key,))
        if r and Path(r[0]["path"]).exists():
            return r[0]
        return None

    def cache_save(self, key: str, source: str, content: bytes, ext: str, keep: int = 30) -> Path:
        d = self.root / "weather" / safe_name(source) / safe_name(key)
        d.mkdir(parents=True, exist_ok=True)
        ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S")
        p = d / f"{ts}.{ext}"
        p.write_bytes(content)
        self.x("INSERT INTO cache(key,source,fetched_at,path,ext,size) VALUES(?,?,?,?,?,?) "
               "ON CONFLICT(key) DO UPDATE SET source=excluded.source, fetched_at=excluded.fetched_at,"
               "path=excluded.path, ext=excluded.ext, size=excluded.size",
               (key, source, time.time(), str(p), ext, len(content)))
        old = sorted(d.glob("*"), reverse=True)[keep:]
        for o in old:
            try:
                o.unlink()
            except OSError:
                pass
        return p

    def cache_history(self, key: str) -> list[Path]:
        r = self.q("SELECT path FROM cache WHERE key=?", (key,))
        if not r:
            return []
        return sorted(Path(r[0]["path"]).parent.glob("*"), reverse=True)


# =============================================================================
# FIT -> XML  (streaming, bassa memoria) + riepilogo + TCX
# =============================================================================
_BAD_XML = re.compile("[^\x09\x0A\x0D\x20-\ud7ff\ue000-\ufffd]")
SESSION_KEYS = ("sport", "sub_sport", "start_time", "total_timer_time", "total_elapsed_time", "total_distance",
                "total_calories", "avg_heart_rate", "max_heart_rate", "min_heart_rate", "avg_speed", "max_speed",
                "enhanced_avg_speed", "enhanced_max_speed", "avg_power", "max_power", "normalized_power",
                "avg_cadence", "max_cadence", "total_ascent", "total_descent", "training_stress_score",
                "intensity_factor", "avg_temperature", "max_temperature", "total_training_effect",
                "total_anaerobic_training_effect", "num_laps")


def _esc(s: str) -> str:
    return (_BAD_XML.sub("", s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _fmt(v: Any) -> str:
    if isinstance(v, dt.datetime):
        return v.isoformat()
    if isinstance(v, (bytes, bytearray)):
        return bytes(v).hex()
    if isinstance(v, (list, tuple)):
        return ",".join(_fmt(x) for x in v)
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def _json_safe(v: Any) -> Any:
    if isinstance(v, dt.datetime):
        return v.isoformat()
    if isinstance(v, (bytes, bytearray)):
        return bytes(v).hex()
    if isinstance(v, (list, tuple)):
        return [_json_safe(x) for x in v]
    return v


class FitProcessor(fitdecode.DefaultDataProcessor):
    """Come il default, ma converte le coordinate da semicircles a gradi decimali."""
    def process_units_semicircles(self, reader, field_data):
        if field_data.value is not None:
            field_data.value *= 180.0 / (2 ** 31)
        field_data.units = "deg"


def open_fit(src: Path, crc=fitdecode.CrcCheck.WARN) -> "fitdecode.FitReader":
    return fitdecode.FitReader(str(src), processor=FitProcessor(), check_crc=crc)


def check_fit_header(data: bytes) -> None:
    if len(data) < 14 or data[8:12] != b".FIT":
        raise ValueError("Il file non sembra un .fit valido (header '.FIT' assente)")


def convert_fit_to_xml(src: Path, dst: Path, display_name: str, sha: str) -> dict:
    """Scrive un XML completo (una riga per messaggio) e ritorna il riepilogo."""
    counts: dict[str, int] = {}
    sess: dict[str, Any] = {}
    dur = dist = 0.0
    sessions = 0
    first_ts = last_ts = None
    dev: dict[str, Any] = {}
    with open_fit(src) as fr, \
            open(dst, "w", encoding="utf-8", newline="\n") as out:
        out.write('<?xml version="1.0" encoding="UTF-8"?>\n')
        out.write(f'<fit file="{_esc(display_name)}" sha256="{sha}" converter="{APP}/{VERSION}" '
                  f'converted="{now_iso()}">\n')
        for frame in fr:
            ft = frame.frame_type
            if ft == fitdecode.FIT_FRAME_HEADER:
                out.write(f'<header size="{frame.header_size}" protocol_version="{frame.proto_ver}" '
                          f'profile_version="{frame.profile_ver}" data_size="{frame.body_size}"/>\n')
                continue
            if ft != fitdecode.FIT_FRAME_DATA:
                continue
            name = frame.name
            counts[name] = counts.get(name, 0) + 1
            parts = [f'<message name="{_esc(name)}" num="{frame.global_mesg_num}">']
            vals: dict[str, Any] = {}
            for f in frame.fields:
                v = f.value
                if v is None:
                    continue
                vals[f.name] = v
                u = f' units="{_esc(f.units)}"' if f.units else ""
                parts.append(f'<field name="{_esc(f.name)}"{u}>{_esc(_fmt(v))}</field>')
            parts.append("</message>\n")
            out.write("".join(parts))
            if name == "record":
                ts = vals.get("timestamp")
                if ts is not None:
                    first_ts = first_ts or ts
                    last_ts = ts
            elif name == "session":
                sessions += 1
                dur += float(vals.get("total_timer_time") or 0)
                dist += float(vals.get("total_distance") or 0)
                if sessions == 1:
                    sess = {k: _json_safe(vals[k]) for k in SESSION_KEYS if k in vals}
            elif name == "file_id":
                dev = {k: _json_safe(vals[k]) for k in ("type", "manufacturer", "product", "garmin_product",
                                                         "serial_number", "time_created") if k in vals}
        out.write("</fit>\n")
    start = sess.get("start_time") or (first_ts.isoformat() if first_ts else None)
    if not dur and first_ts and last_ts:
        dur = (last_ts - first_ts).total_seconds()
    return {"sport": sess.get("sport"), "sub_sport": sess.get("sub_sport"), "start_time": start,
            "duration_s": dur or None, "distance_m": dist or None, "records": counts.get("record", 0),
            "laps": counts.get("lap", 0), "sessions": sessions, "device": dev, "session": sess,
            "message_counts": dict(sorted(counts.items(), key=lambda kv: -kv[1]))}


def _tcx_sport(s: Any) -> str:
    s = (str(s) if s else "").lower()
    return "Running" if "run" in s or s == "walking" else "Biking" if "cycl" in s or "bik" in s else "Other"


def _t(ts: dt.datetime) -> str:
    return ts.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def convert_fit_to_tcx(src: Path, dst: Path) -> None:
    recs: list[dict] = []
    laps: list[dict] = []
    sess: dict = {}
    with open_fit(src, fitdecode.CrcCheck.DISABLED) as fr:
        for fm in fr:
            if fm.frame_type != fitdecode.FIT_FRAME_DATA or fm.name not in ("record", "lap", "session"):
                continue
            d = {f.name: f.value for f in fm.fields if f.value is not None}
            if fm.name == "record" and d.get("timestamp"):
                recs.append(d)
            elif fm.name == "lap":
                laps.append(d)
            elif fm.name == "session" and not sess:
                sess = d
    if not recs:
        raise ValueError("Nessun record con timestamp: impossibile creare un TCX")
    if not laps:
        laps = [{"start_time": sess.get("start_time") or recs[0]["timestamp"],
                 "total_timer_time": sess.get("total_timer_time"), "total_distance": sess.get("total_distance"),
                 "total_calories": sess.get("total_calories"), "avg_heart_rate": sess.get("avg_heart_rate"),
                 "max_heart_rate": sess.get("max_heart_rate")}]
    laps.sort(key=lambda l: l.get("start_time") or recs[0]["timestamp"])
    sport = _tcx_sport(sess.get("sport"))
    run = sport == "Running"
    o = io.StringIO()
    o.write('<?xml version="1.0" encoding="UTF-8"?>\n<TrainingCenterDatabase '
            'xmlns="http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2" '
            'xmlns:ns3="http://www.garmin.com/xmlschemas/ActivityExtension/v2">\n<Activities>\n')
    o.write(f'<Activity Sport="{sport}"><Id>{_t(laps[0].get("start_time") or recs[0]["timestamp"])}</Id>\n')
    ri = 0
    for li, lap in enumerate(laps):
        start = lap.get("start_time") or recs[0]["timestamp"]
        end = laps[li + 1].get("start_time") if li + 1 < len(laps) else None
        o.write(f'<Lap StartTime="{_t(start)}">')
        o.write(f'<TotalTimeSeconds>{float(lap.get("total_timer_time") or 0):.1f}</TotalTimeSeconds>')
        o.write(f'<DistanceMeters>{float(lap.get("total_distance") or 0):.1f}</DistanceMeters>')
        o.write(f'<Calories>{int(lap.get("total_calories") or 0)}</Calories>')
        if lap.get("avg_heart_rate"):
            o.write(f'<AverageHeartRateBpm><Value>{int(lap["avg_heart_rate"])}</Value></AverageHeartRateBpm>')
        if lap.get("max_heart_rate"):
            o.write(f'<MaximumHeartRateBpm><Value>{int(lap["max_heart_rate"])}</Value></MaximumHeartRateBpm>')
        o.write('<Intensity>Active</Intensity><TriggerMethod>Manual</TriggerMethod><Track>\n')
        while ri < len(recs) and (end is None or recs[ri]["timestamp"] < end):
            r = recs[ri]
            ri += 1
            o.write(f'<Trackpoint><Time>{_t(r["timestamp"])}</Time>')
            if "position_lat" in r and "position_long" in r:
                o.write(f'<Position><LatitudeDegrees>{r["position_lat"]:.7f}</LatitudeDegrees>'
                        f'<LongitudeDegrees>{r["position_long"]:.7f}</LongitudeDegrees></Position>')
            alt = r.get("enhanced_altitude", r.get("altitude"))
            if alt is not None:
                o.write(f'<AltitudeMeters>{alt:.1f}</AltitudeMeters>')
            if r.get("distance") is not None:
                o.write(f'<DistanceMeters>{r["distance"]:.1f}</DistanceMeters>')
            if r.get("heart_rate") is not None:
                o.write(f'<HeartRateBpm><Value>{int(r["heart_rate"])}</Value></HeartRateBpm>')
            if r.get("cadence") is not None and not run:
                o.write(f'<Cadence>{int(r["cadence"])}</Cadence>')
            spd = r.get("enhanced_speed", r.get("speed"))
            ext = []
            if spd is not None:
                ext.append(f'<ns3:Speed>{spd:.3f}</ns3:Speed>')
            if run and r.get("cadence") is not None:
                ext.append(f'<ns3:RunCadence>{int(r["cadence"])}</ns3:RunCadence>')
            if r.get("power") is not None:
                ext.append(f'<ns3:Watts>{int(r["power"])}</ns3:Watts>')
            if ext:
                o.write(f'<Extensions><ns3:TPX>{"".join(ext)}</ns3:TPX></Extensions>')
            o.write('</Trackpoint>\n')
        o.write('</Track></Lap>\n')
    o.write('</Activity>\n</Activities>\n</TrainingCenterDatabase>\n')
    dst.write_text(o.getvalue(), encoding="utf-8")


class FitService:
    def __init__(self, store: Store):
        self.s = store

    def import_bytes(self, data: bytes, name: str) -> dict:
        check_fit_header(data)
        sha = hashlib.sha256(data).hexdigest()
        ex = self.s.q("SELECT id,name FROM fit WHERE sha256=?", (sha,))
        if ex:
            return {"duplicate": True, "id": ex[0]["id"], "name": ex[0]["name"]}
        base = safe_name(Path(name).stem)
        fit_p = self.s.root / "fit" / f"{sha[:12]}_{base}.fit"
        xml_p = self.s.root / "xml" / f"{sha[:12]}_{base}.xml"
        fit_p.write_bytes(data)
        try:
            sm = convert_fit_to_xml(fit_p, xml_p, name, sha)
        except Exception:
            fit_p.unlink(missing_ok=True)
            xml_p.unlink(missing_ok=True)
            raise
        fid = self.s.x(
            "INSERT INTO fit(sha256,name,size,imported_at,sport,sub_sport,start_time,duration_s,distance_m,"
            "records,summary,fit_path,xml_path) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sha, name, len(data), now_iso(), sm["sport"], sm["sub_sport"], sm["start_time"], sm["duration_s"],
             sm["distance_m"], sm["records"], json.dumps(sm, ensure_ascii=False), str(fit_p), str(xml_p)))
        log.info("FIT importato: id=%s %s (%s record)", fid, name, sm["records"])
        return {"duplicate": False, "id": fid, "name": name, "xml_chars": xml_p.stat().st_size, **{
            k: sm[k] for k in ("sport", "start_time", "duration_s", "distance_m", "records")}}

    def import_file(self, path: str) -> dict:
        p = Path(path).expanduser()
        if p.suffix.lower() != ".fit" or not p.is_file():
            raise ValueError("Serve il percorso di un file .fit esistente")
        return self.import_bytes(p.read_bytes(), p.name)

    def row(self, fid: int) -> dict:
        r = self.s.q("SELECT * FROM fit WHERE id=?", (int(fid),))
        if not r:
            raise KeyError(f"Nessun file FIT con id={fid}")
        return r[0]

    def list(self, limit: int = 50, sport: str | None = None) -> list[dict]:
        sql = ("SELECT id,name,sport,sub_sport,start_time,duration_s,distance_m,records,imported_at "
               "FROM fit {w} ORDER BY COALESCE(start_time,imported_at) DESC LIMIT ?")
        if sport:
            return self.s.q(sql.format(w="WHERE lower(sport)=lower(?)"), (sport, int(limit)))
        return self.s.q(sql.format(w=""), (int(limit),))

    def summary(self, fid: int) -> dict:
        r = self.row(fid)
        return {"id": r["id"], "name": r["name"], "imported_at": r["imported_at"], **json.loads(r["summary"])}

    def xml_text(self, fid: int, message: str | None = None, every_n: int = 1) -> str:
        p = Path(self.row(fid)["xml_path"])
        if not message and every_n <= 1:
            return p.read_text(encoding="utf-8")
        pref = f'<message name="{_esc(message)}"' if message else "<message "
        n = max(1, int(every_n))
        out, i = [], 0
        with open(p, encoding="utf-8") as f:
            for line in f:
                if line.startswith(pref):
                    if i % n == 0:
                        out.append(line)
                    i += 1
        return "".join(out)

    def tcx(self, fid: int) -> Path:
        r = self.row(fid)
        dst = self.s.root / "tcx" / (Path(r["xml_path"]).stem + ".tcx")
        if not dst.exists():
            convert_fit_to_tcx(Path(r["fit_path"]), dst)
        return dst

    def delete(self, fid: int) -> dict:
        r = self.row(fid)
        for k in ("fit_path", "xml_path"):
            Path(r[k]).unlink(missing_ok=True)
        (self.s.root / "tcx" / (Path(r["xml_path"]).stem + ".tcx")).unlink(missing_ok=True)
        self.s.x("DELETE FROM fit WHERE id=?", (int(fid),))
        return {"deleted": int(fid), "name": r["name"]}


# =============================================================================
# Meteo: LaMMA, meteoAM, SIR Toscana, CFR Toscana (+ METAR/TAF come fonte osservata)
# =============================================================================
ALLOWED_HOSTS = ("lamma.toscana.it", "lamma.rete.toscana.it", "dati.toscana.it", "sir.toscana.it",
                 "cfr.toscana.it", "centrofunzionale.toscana.it", "meteoam.it", "aviationweather.gov",
                 "open-meteo.com")
LAMMA_BASE = "https://www.lamma.toscana.it/previ/ita/xml"
CKAN = {"lamma": "https://dati.lamma.toscana.it/api/3/action", "toscana": "https://dati.toscana.it/api/3/action"}
LAMMA_PKG = "previsioni-meteorologiche-delle-localita-della-toscana"
SIR_STATIONS = "https://www.sir.toscana.it/archivio/dati.php?D=json_stations"
SIR_DAILY = "https://www.sir.toscana.it/monitoraggio/stazioni_giornaliere.php"
SIR_WFS = "https://geo.sir.toscana.it/geoserver/geo/ows"
SIR_LAYERS = {"pluviometri": "geo:cf_pluviometri", "idrometri": "geo:cf_idrometri",
              "termometri": "geo:cf_termometri"}   # termometri: nome layer non verificato
METEOAM = "https://api.meteoam.it/deda-meteograms/api/GetMeteogram"
AVWX = "https://aviationweather.gov/api/data"
TOSCANA_ICAO = "LIRP,LIRQ,LIRS"          # Pisa, Firenze, Grosseto

H, M, D = 3600, 60, 86400

PLACE_PROV = {"firenze": "FI", "pisa": "PI", "livorno": "LI", "lucca": "LU", "arezzo": "AR", "siena": "SI",
              "grosseto": "GR", "prato": "PO", "pistoia": "PT", "massa": "MS", "carrara": "MS", "viareggio": "LU",
              "piombino": "LI", "portoferraio": "LI", "abetone": "PT", "abbadiasansalvatore": "SI"}
PORTALS = [
    {"name": "LaMMA", "url": "https://www.lamma.toscana.it", "hosts": ["www.lamma.toscana.it", "dati.lamma.toscana.it"]},
    {"name": "Open Data Regione Toscana", "url": "https://dati.toscana.it", "hosts": ["dati.toscana.it"]},
    {"name": "meteoAM (Aeronautica Militare)", "url": "https://www.meteoam.it", "hosts": ["api.meteoam.it"]},
    {"name": "SIR Toscana", "url": "https://www.sir.toscana.it", "hosts": ["www.sir.toscana.it", "geo.sir.toscana.it"]},
    {"name": "CFR Toscana", "url": "https://www.cfr.toscana.it", "hosts": ["www.cfr.toscana.it"]},
    {"name": "NOAA AviationWeather (METAR/TAF)", "url": "https://aviationweather.gov", "hosts": ["aviationweather.gov"]},
    {"name": "Open-Meteo Geocoding (solo per risolvere i luoghi)", "url": "https://open-meteo.com", "hosts": ["geocoding-api.open-meteo.com"]},
]
# id -> (portale, titolo, descrizione, parametri obbligatori, opzionali, TTL, prefisso chiave cache)
SOURCES = {
    "lamma_forecast": ("LaMMA", "Previsione comunale (XML, 2 agg./giorno)", "Previsione per una localita' toscana (~287).",
                       ["place"], [], "3 h", "lamma:forecast:{slug}"),
    "lamma_bulletin": ("LaMMA", "Bollettino meteo regionale (XML)", "Testo e dati del bollettino per la Toscana.",
                       [], [], "3 h", "lamma:bulletin"),
    "lamma_stations": ("LaMMA / Open Data", "Stazioni LaMMA, dump 30 minuti (CSV)", "Osservazioni delle stazioni LaMMA; filtra per testo (place).",
                       [], ["place"], "15 min", "lamma:stations_dump"),
    "lamma_catalog": ("LaMMA / Open Data", "Ricerca nel catalogo Open Data", "Cerca dataset (CKAN) LaMMA e Regione Toscana per parola chiave (place o query).",
                      [], ["place"], "6 h", "ckan:"),
    "meteoam_atmosphere": ("meteoAM", "Meteogramma orario atmosferico (JSON)", "Previsione oraria meteoAM per coordinate/localita'.",
                           ["place | lat+lon"], [], "1 h", "meteoam:preset1:"),
    "meteoam_marine": ("meteoAM", "Meteogramma marino (JSON)", "Onda/vento marino; vuoto per localita' interne.",
                       ["place | lat+lon"], [], "1 h", "meteoam:preset2:"),
    "metar": ("NOAA AviationWeather", "METAR aeroporti (osservazioni)", "Osservazioni aeronautiche; default LIRP,LIRQ,LIRS.",
              [], ["icao"], "10 min", "avwx:metar:"),
    "taf": ("NOAA AviationWeather", "TAF aeroporti (previsioni)", "Previsioni aeronautiche; default LIRP,LIRQ,LIRS.",
            [], ["icao"], "10 min", "avwx:taf:"),
    "cfr_alerts": ("CFR Toscana", "Stato allerte e bollettini", "Home CFR: codici di allerta, bollettini e link (poi cfr_read).",
                   [], [], "10 min", "cfr:home"),
    "cfr_stations": ("CFR Toscana / SIR", "Stazioni della provincia: ultimi dati", "Idro, termo, pluvio, anemo, igro... di tutta la provincia.",
                     ["province"], ["kinds"], "10 min", "province:"),
    "sir_registry": ("SIR Toscana", "Anagrafica stazioni della provincia", "Registro SIR (coordinate, ecc.) delle stazioni della provincia.",
                     ["province"], [], "1 giorno", "sir:stations"),
    "sir_daily": ("SIR Toscana", "Serie giornaliere di una stazione (CSV)", "Tmin/Tmax/U/pioggia/vento per anno; servono gli id TOS... (da cfr_stations).",
                  ["station_ids"], ["year"], "1 h", "sir:daily:"),
    "sir_network": ("SIR Toscana (WFS)", "Reti di monitoraggio con coordinate", "pluviometri / idrometri / termometri (GeoJSON), filtrati per testo (place).",
                    [], ["network_kinds", "place"], "1 giorno", "sir:wfs:"),
}
PLACES = {  # lat, lon (per meteoAM senza geocoding)
    "firenze": (43.7696, 11.2558), "pisa": (43.7228, 10.4017), "livorno": (43.5485, 10.3106),
    "lucca": (43.8430, 10.5027), "arezzo": (43.4631, 11.8781), "siena": (43.3186, 11.3306),
    "grosseto": (42.7635, 11.1124), "prato": (43.8777, 11.1023), "pistoia": (43.9330, 10.9170),
    "massa": (44.0354, 10.1394), "carrara": (44.0793, 10.0977), "viareggio": (43.8680, 10.2510),
    "piombino": (42.9234, 10.5253), "portoferraio": (42.8143, 10.3263), "abetone": (44.1456, 10.6717),
    "abbadiasansalvatore": (42.8837, 11.6770),
}


PROVINCES = {"AR": "Arezzo", "FI": "Firenze", "GR": "Grosseto", "LI": "Livorno", "LU": "Lucca",
             "MS": "Massa-Carrara", "PI": "Pisa", "PO": "Prato", "PT": "Pistoia", "SI": "Siena"}
CAPOLUOGO = {"MS": "Massa"}               # per le altre il capoluogo ha lo stesso nome della provincia
CFR_STATIONS = "https://www.cfr.toscana.it/monitoraggio/stazioni.php"
CFR_TYPES_DEFAULT = ("idro", "termo", "pluvio_men", "anemo", "igro")   # le altre pagine si scoprono dai link


def norm_province(v: str | None) -> str | None:
    """'FI' | 'Firenze' | 'massa carrara' -> sigla; vuoto/'tutte' -> None (nessun filtro)."""
    if v is None or str(v).strip().lower() in ("", "tutte", "tutta", "all", "*", "toscana"):
        return None
    t = str(v).strip().upper()
    if t in PROVINCES:
        return t
    sl = slugify(str(v))
    for sig, name in PROVINCES.items():
        if sl in (slugify(name), slugify(name.split("-")[0])):
            return sig
    raise ValueError(f"Provincia '{v}' non riconosciuta. Valori: {', '.join(f'{k}={n}' for k, n in PROVINCES.items())} o 'tutte'")


def default_place(prov: str | None) -> str:
    return CAPOLUOGO.get(prov, PROVINCES.get(prov, "Firenze")) if prov else "Firenze"


class Blocked(Exception):
    pass


def _host_ok(h: str) -> bool:
    h = (h or "").lower()
    return any(h == a or h.endswith("." + a) for a in ALLOWED_HOSTS)


def _guard(request: httpx.Request) -> None:      # chiamato ad ogni hop (anche redirect)
    if request.url.scheme not in ("http", "https") or not _host_ok(request.url.host):
        raise Blocked(f"Host non consentito: {request.url.host}")


@dataclass
class Fetched:
    content: bytes
    cached: bool
    stale: bool
    fetched_at: float
    path: Path
    error: str | None = None

    @property
    def text(self) -> str:
        return decode_bytes(self.content)

    def meta(self) -> dict:
        m = {"from_cache": self.cached, "stale": self.stale,
             "fetched_at": dt.datetime.fromtimestamp(self.fetched_at, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
             "saved_as": str(self.path)}
        if self.error:
            m["warning"] = f"Fonte non raggiungibile, uso l'ultima copia salvata: {self.error}"
        return m


class Weather:
    def __init__(self, store: Store):
        self.s = store
        self.province: str | None = "FI"
        verify = os.environ.get("FWM_VERIFY_SSL", "1") != "0"
        self.http = httpx.Client(
            timeout=httpx.Timeout(30.0, connect=10.0), follow_redirects=True, verify=verify,
            transport=httpx.HTTPTransport(retries=2),
            headers={"User-Agent": f"Mozilla/5.0 ({APP}/{VERSION}; uso personale)", "Accept": "*/*"},
            event_hooks={"request": [_guard]})

    # ---- fetch con cache TTL + fallback su copia vecchia -------------------
    def fetch(self, url: str, *, source: str, key: str, ttl: float, params: dict | None = None,
              headers: dict | None = None, ext: str = "txt", compact_json: bool = False,
              force: bool = False) -> Fetched:
        row = self.s.cache_lookup(key)
        if row and not force and time.time() - row["fetched_at"] < ttl:
            return Fetched(Path(row["path"]).read_bytes(), True, False, row["fetched_at"], Path(row["path"]))
        try:
            r = self.http.get(url, params=params, headers=headers)
            r.raise_for_status()
            content = r.content
            if compact_json:
                content = json.dumps(r.json(), ensure_ascii=False, separators=(",", ":")).encode()
            p = self.s.cache_save(key, source, content, ext)
            return Fetched(content, False, False, time.time(), p)
        except Exception as e:
            if row:
                return Fetched(Path(row["path"]).read_bytes(), True, True, row["fetched_at"], Path(row["path"]), str(e))
            raise

    def _paged(self, f: Fetched, meta: dict, key: str, offset: int, max_chars: int, text: str | None = None) -> dict:
        return page({**meta, **f.meta()}, f.text if text is None else text, key, offset, max_chars)

    # ---- CKAN (LaMMA e Open Data Toscana) ----------------------------------
    def ckan(self, portal: str, action: str, params: dict | None = None, ttl: float = 6 * H) -> Any:
        if portal not in CKAN:
            raise ValueError(f"portal deve essere uno tra {list(CKAN)}")
        key = f"ckan:{portal}:{action}:{json.dumps(params or {}, sort_keys=True)}"
        f = self.fetch(f"{CKAN[portal]}/{action}", source="ckan", key=key, ttl=ttl, params=params,
                       ext="json", compact_json=True)
        j = json.loads(f.text)
        if not j.get("success", True):
            raise RuntimeError(f"CKAN ha risposto con errore: {j.get('error')}")
        return j["result"]

    # ---- LaMMA --------------------------------------------------------------
    def lamma_locations(self, query: str | None = None) -> dict:
        res = self.ckan("lamma", "package_show", {"id": LAMMA_PKG}, ttl=7 * D)
        locs = []
        for r in res.get("resources", []):
            m = re.search(r"/comuni_web/dati/([^/]+)\.xml", r.get("url", ""))
            if m:
                nm = re.sub(r"^(Previsioni meteo|Previ-meteo)\s+", "", r.get("name", ""), flags=re.I)
                locs.append({"name": nm or m.group(1), "slug": m.group(1)})
        if query:
            qs = slugify(query)
            locs = [l for l in locs if qs in slugify(l["name"]) or qs in l["slug"]]
        return {"count": len(locs), "locations": sorted(locs, key=lambda l: l["slug"])}

    def lamma_forecast(self, location: str, offset: int = 0, max_chars: int = DEFAULT_CHARS, force: bool = False) -> dict:
        slug = slugify(location)
        url = f"{LAMMA_BASE}/comuni_web/dati/{slug}.xml"
        try:
            f = self.fetch(url, source="lamma", key=f"lamma:forecast:{slug}", ttl=3 * H, ext="xml", force=force)
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                try:
                    hint = [l["name"] for l in self.lamma_locations(location)["locations"][:10]]
                except Exception:
                    hint = []
                raise ValueError(f"Localita LaMMA '{location}' non trovata. Simili: {hint}. "
                                 "Usa lamma_locations per l'elenco completo.") from None
            raise
        return self._paged(f, {"source": "LaMMA", "location": location, "slug": slug, "url": url,
                               "format": "xml"}, f"lamma:forecast:{slug}", offset, max_chars)

    def lamma_bulletin(self, offset: int = 0, max_chars: int = DEFAULT_CHARS, force: bool = False) -> dict:
        url = f"{LAMMA_BASE}/bollettino_toscana.xml"
        f = self.fetch(url, source="lamma", key="lamma:bulletin", ttl=3 * H, ext="xml", force=force)
        return self._paged(f, {"source": "LaMMA", "what": "Bollettino meteo Toscana", "url": url, "format": "xml"},
                           "lamma:bulletin", offset, max_chars)

    def lamma_sync_all(self, workers: int = 6, progress=None) -> dict:
        t0 = time.time()
        locs = self.lamma_locations()["locations"]
        ok = 0
        missing: list[str] = []          # 404 anche con lo slug derivato dal nome: voce di catalogo non valida
        errors: list[str] = []

        def get(slug: str):
            self.fetch(f"{LAMMA_BASE}/comuni_web/dati/{slug}.xml", source="lamma", key=f"lamma:forecast:{slug}",
                       ttl=0, ext="xml", force=True)

        def one(loc: dict):
            try:
                get(loc["slug"])
            except httpx.HTTPStatusError as e:
                alt = slugify(loc["name"])
                if e.response.status_code == 404 and alt and alt != loc["slug"]:
                    get(alt)                 # secondo tentativo col nome del comune
                else:
                    raise

        with ThreadPoolExecutor(max_workers=max(1, min(int(workers), 12))) as ex:
            futs = {ex.submit(one, l): l for l in locs}
            for i, (fu, loc) in enumerate(futs.items(), 1):
                try:
                    fu.result()
                    ok += 1
                except httpx.HTTPStatusError as e:
                    if e.response.status_code == 404:
                        missing.append(f'{loc["name"]} ({loc["slug"]})')
                    else:
                        errors.append(f'{loc["slug"]}: HTTP {e.response.status_code}')
                except Exception as e:
                    errors.append(f'{loc["slug"]}: {type(e).__name__}')
                if progress:
                    progress(i, len(locs))
        try:
            self.lamma_bulletin(force=True)
        except Exception as e:
            errors.append(f"bulletin: {e}")
        return {"locations": len(locs), "ok": ok, "not_published_404": missing, "failed": len(errors),
                "errors": errors[:15], "seconds": round(time.time() - t0, 1),
                "stored_in": str(self.s.root / "weather" / "lamma")}

    def ckan_search(self, q: str, rows: int = 20, portal: str = "lamma") -> dict:
        res = self.ckan(portal, "package_search", {"q": q, "rows": min(int(rows), 100)})
        items = [{"name": p.get("name"), "title": p.get("title"), "notes": (p.get("notes") or "")[:240],
                  "resources": [{"name": r.get("name"), "format": r.get("format"), "url": r.get("url")}
                                for r in p.get("resources", [])[:8]]} for p in res.get("results", [])]
        return {"portal": portal, "total": res.get("count"), "returned": len(items), "datasets": items}

    def ckan_dataset(self, dataset_id: str, portal: str = "lamma", offset: int = 0, max_chars: int = DEFAULT_CHARS) -> dict:
        res = self.ckan(portal, "package_show", {"id": dataset_id})
        txt = json.dumps(res, ensure_ascii=False, separators=(",", ":"))
        return page({"portal": portal, "dataset": dataset_id}, txt, f"ckan:{portal}:{dataset_id}", offset, max_chars)

    def download_resource(self, url: str, offset: int = 0, max_chars: int = DEFAULT_CHARS, force: bool = False) -> dict:
        """Scarica una risorsa (CSV/XML/JSON/PDF...) da host consentiti e la salva su disco."""
        key = "res:" + url
        ext = (Path(urllib.parse.urlparse(url).path).suffix.lstrip(".") or "bin")[:5]
        f = self.fetch(url, source="resource", key=key, ttl=6 * H, ext=ext, force=force)
        textual = ext.lower() in ("csv", "xml", "json", "txt", "geojson", "html", "kml", "tsv")
        meta = {"url": url, "bytes": len(f.content), "textual": textual}
        if not textual:
            return {**meta, **f.meta(), "note": "Risorsa binaria: salvata su disco, non esposta come testo."}
        return self._paged(f, meta, key, offset, max_chars)

    def lamma_stations_dump(self, station: str | None = None, limit: int = 200) -> dict:
        """Dump CSV delle stazioni LaMMA (mezz'ora) dal portale Open Data Toscana."""
        res = self.ckan("toscana", "package_search", {"q": "Dump Stazioni Meteo", "rows": 5}, ttl=D)
        url = None
        for p in res.get("results", []):
            for r in p.get("resources", []):
                if (r.get("format") or "").upper() == "CSV":
                    url = r["url"]
                    break
            if url:
                break
        if not url:
            raise RuntimeError("Dataset 'Dump Stazioni Meteo' non trovato su dati.toscana.it")
        f = self.fetch(url, source="lamma", key="lamma:stations_dump", ttl=15 * M, ext="csv")
        text = f.text
        sample = text[:4096]
        try:
            delim = csv.Sniffer().sniff(sample, delimiters=";,\t|").delimiter
        except csv.Error:
            delim = ";" if sample.count(";") > sample.count(",") else ","
        rows = list(csv.reader(io.StringIO(text), delimiter=delim))
        head, body = (rows[0], rows[1:]) if rows else ([], [])
        if station:
            s = station.lower()
            body = [r for r in body if any(s in c.lower() for c in r)]
        return {**f.meta(), "source": "LaMMA/dati.toscana.it", "url": url, "columns": head,
                "matching_rows": len(body), "rows": body[: int(limit)]}

    # ---- meteoAM ------------------------------------------------------------
    def geocode(self, place: str) -> dict:
        s = slugify(place)
        if s in PLACES:
            return {"name": place, "lat": PLACES[s][0], "lon": PLACES[s][1], "source": "builtin"}
        f = self.fetch("https://geocoding-api.open-meteo.com/v1/search", source="geocode", key=f"geo:{s}", ttl=60 * D,
                       params={"name": place, "count": 5, "language": "it", "format": "json", "countryCode": "IT"},
                       ext="json", compact_json=True)
        res = json.loads(f.text).get("results") or []
        if not res:
            raise ValueError(f"Localita '{place}' non trovata dal geocoder")
        best = next((r for r in res if (r.get("admin1") or "").lower() in ("tuscany", "toscana")), res[0])
        return {"name": best["name"], "admin1": best.get("admin1"), "admin2": best.get("admin2"), "lat": best["latitude"],
                "lon": best["longitude"], "elevation": best.get("elevation"), "source": "open-meteo-geocoding"}

    def meteoam_forecast(self, place: str | None = None, lat: float | None = None, lon: float | None = None,
                         preset: str = "preset1", offset: int = 0, max_chars: int = DEFAULT_CHARS,
                         force: bool = False) -> dict:
        if not re.fullmatch(r"preset\d{1,2}", preset):
            raise ValueError("preset deve essere preset1 (atmosfera) o preset2 (marino)")
        if lat is None or lon is None:
            if not place:
                raise ValueError("Indica place oppure lat+lon")
            g = self.geocode(place)
            lat, lon = g["lat"], g["lon"]
        else:
            g = {"name": place or f"{lat},{lon}", "lat": lat, "lon": lon}
        url = f"{METEOAM}/{preset}/{float(lat):.5f},{float(lon):.5f}"
        key = f"meteoam:{preset}:{float(lat):.3f},{float(lon):.3f}"
        f = self.fetch(url, source="meteoam", key=key, ttl=1 * H, ext="json", compact_json=True, force=force,
                       headers={"Accept": "application/json", "Origin": "https://www.meteoam.it",
                                "Referer": "https://www.meteoam.it/"})
        return self._paged(f, {"source": "meteoAM", "preset": preset, "location": g, "url": url, "format": "json"},
                           key, offset, max_chars)

    def meteoam_sync(self, places: list[str] | None = None, presets: tuple = ("preset1", "preset2"),
                     progress=None) -> dict:
        names = places or list(PLACES)
        jobs = [(p, ps) for p in names for ps in presets]
        ok = skipped = fail = 0
        errors: list[str] = []

        def one(job):
            p, ps = job
            self.meteoam_forecast(place=p, preset=ps, force=True, max_chars=1000)

        with ThreadPoolExecutor(max_workers=4) as ex:
            futs = {ex.submit(one, j): j for j in jobs}
            for i, (fu, j) in enumerate(futs.items(), 1):
                try:
                    fu.result()
                    ok += 1
                except httpx.HTTPStatusError as e:
                    if j[1] != "preset1" and e.response.status_code in (400, 404, 204):
                        skipped += 1            # preset marino su localita' interna
                    else:
                        fail += 1
                        errors.append(f"{j}: {e}")
                except Exception as e:
                    fail += 1
                    errors.append(f"{j}: {e}")
                if progress:
                    progress(i, len(jobs))
        return {"requests": len(jobs), "ok": ok, "skipped_no_marine_data": skipped, "failed": fail,
                "errors": errors[:15], "stored_in": str(self.s.root / "weather" / "meteoam")}

    def metar(self, icao: str = TOSCANA_ICAO, kind: str = "metar", hours: int = 6, force: bool = False) -> dict:
        if kind not in ("metar", "taf"):
            raise ValueError("kind: metar | taf")
        ids = ",".join(i.strip().upper() for i in icao.split(",") if re.fullmatch(r"[A-Za-z]{4}", i.strip()))
        if not ids:
            raise ValueError("Codici ICAO non validi")
        f = self.fetch(f"{AVWX}/{kind}", source="avwx", key=f"avwx:{kind}:{ids}:{hours}", ttl=10 * M,
                       params={"ids": ids, "format": "json", "hours": int(hours)}, ext="json", compact_json=True, force=force)
        data = json.loads(f.text)
        return {**f.meta(), "source": "NOAA AviationWeather (METAR/TAF aeroporti, fonte osservativa aeronautica)",
                "kind": kind, "icao": ids, "reports": data}

    # ---- SIR Toscana --------------------------------------------------------
    def sir_stations(self, query: str | None = None, limit: int = 50) -> dict:
        f = self.fetch(SIR_STATIONS, source="sir", key="sir:stations", ttl=D, ext="json", compact_json=True)
        data = json.loads(f.text)
        items = data
        if isinstance(data, dict):
            items = next((v for v in data.values() if isinstance(v, list)), [data])
        if query:
            qs = query.lower()
            items = [i for i in items if qs in json.dumps(i, ensure_ascii=False).lower()]
        return {**f.meta(), "source": "SIR Toscana", "total_matching": len(items), "items": items[: int(limit)]}

    def sir_daily(self, station_id: str, year: int | None = None, offset: int = 0, max_chars: int = DEFAULT_CHARS) -> dict:
        if not re.fullmatch(r"TOS\d{8}", station_id):
            raise ValueError("station_id nel formato TOS01004965 (vedi sir_stations)")
        year = int(year or dt.date.today().year)
        key = f"sir:daily:{station_id}:{year}"
        url = None
        last = None
        for scheme in ("https", "http"):
            url = f"{scheme}://www.sir.toscana.it/monitoraggio/stazioni_giornaliere.php"
            try:
                f = self.fetch(url, source="sir", key=key, ttl=1 * H, params={"id": station_id, "current": year}, ext="csv")
                break
            except Exception as e:
                last = e
        else:
            raise last
        text = re.sub(r"(?<=\d),(?=\d)", ".", f.text)       # virgola decimale -> punto
        return page({**f.meta(), "source": "SIR Toscana", "station": station_id, "year": year, "delimiter": ";",
                     "note": "Valori giornalieri non validati; decimali normalizzati a punto. "
                             "Colonne tipiche: Data;Tmin;Tmax;Tmed;Umin;Umax;Umed;Ptot;Vvel;Vdir;Rmed"},
                    text, key, offset, max_chars)

    def sir_network(self, kind: str = "pluviometri", query: str | None = None, limit: int = 50) -> dict:
        if kind not in SIR_LAYERS:
            raise ValueError(f"kind: {list(SIR_LAYERS)}")
        f = self.fetch(SIR_WFS, source="sir", key=f"sir:wfs:{kind}", ttl=D, ext="json", compact_json=True,
                       params={"service": "WFS", "version": "1.0.0", "request": "GetFeature",
                               "typeName": SIR_LAYERS[kind], "maxFeatures": 300000, "outputFormat": "application/json"})
        feats = json.loads(f.text).get("features", [])
        if query:
            qs = query.lower()
            feats = [x for x in feats if qs in json.dumps(x.get("properties", {}), ensure_ascii=False).lower()]
        slim = [{"properties": x.get("properties"), "coordinates": (x.get("geometry") or {}).get("coordinates")}
                for x in feats[: int(limit)]]
        return {**f.meta(), "source": "SIR Toscana (WFS)", "kind": kind, "total_matching": len(feats), "features": slim}

    # ---- CFR Toscana --------------------------------------------------------
    def cfr_bulletin(self, force: bool = False) -> dict:
        url = "https://www.cfr.toscana.it/"
        f = self.fetch(url, source="cfr", key="cfr:home", ttl=10 * M, ext="html", force=force)
        text, links = html_to_text(f.text, url)
        keep = [l for l in links if re.search(r"bollettin|avvis|vigilanz|criticit|allert|previs", l["href"] + l["text"], re.I)]
        return {**f.meta(), "source": "CFR Toscana", "url": url, "text": text[:12000], "links": keep[:40],
                "note": "Usa cfr_read(url) per leggere i bollettini collegati."}

    def cfr_read(self, url: str, offset: int = 0, max_chars: int = DEFAULT_CHARS) -> dict:
        h = urllib.parse.urlparse(url).hostname or ""
        if not (h.endswith("cfr.toscana.it") or h.endswith("centrofunzionale.toscana.it") or h.endswith("sir.toscana.it")):
            raise ValueError("cfr_read accetta solo URL di cfr.toscana.it / centrofunzionale.toscana.it / sir.toscana.it")
        key = "cfr:page:" + url
        if url.lower().split("?")[0].endswith(".pdf"):
            f = self.fetch(url, source="cfr", key=key, ttl=1 * H, ext="pdf")
            return {**f.meta(), "url": url, "note": "PDF salvato su disco; contenuto non convertito in testo."}
        f = self.fetch(url, source="cfr", key=key, ttl=10 * M, ext="html")
        text, _ = html_to_text(f.text, url)
        return page({**f.meta(), "url": url, "format": "text"}, text, key, offset, max_chars)

    # ---- Stazioni per provincia (CFR Toscana: rete SIR, dati in tempo reale) ---------
    def _sir_items(self, force: bool = False) -> list:
        f = self.fetch(SIR_STATIONS, source="sir", key="sir:stations", ttl=0 if force else D, ext="json",
                       compact_json=True, force=force)
        data = json.loads(f.text)
        return next((v for v in data.values() if isinstance(v, list)), [data]) if isinstance(data, dict) else data

    def province_stations(self, province: str | None = None, kinds: list[str] | None = None, force: bool = False,
                          include_registry: bool = False, offset: int = 0, max_chars: int = DEFAULT_CHARS) -> dict:
        """Ultimi dati di TUTTE le stazioni della provincia (idro, termo, pluvio, anemo, igro...) letti dalle
        tabelle pubbliche del CFR. Le pagine collegate vengono scoperte dai link. Snapshot salvato su disco."""
        prov = norm_province(self.province if province is None else province)
        discover = not kinds
        queue = [f"{CFR_STATIONS}?type={k}" for k in (kinds or CFR_TYPES_DEFAULT)]
        seen: set[str] = set()
        pages: list[dict] = []
        errors: dict[str, str] = {}
        while queue and len(seen) < 30:
            canon = _canon_cfr(queue.pop(0))
            if not canon or canon in seen:
                continue
            seen.add(canon)
            try:
                f = self.fetch(canon, source="cfr", key=f"cfr:stations:{canon}", ttl=10 * M, ext="html", force=force)
            except Exception as e:
                errors[canon] = f"{type(e).__name__}: {str(e)[:120]}"
                continue
            html = f.text
            text, links = html_to_text(html, canon)
            ref = next((ln.strip() for ln in text.splitlines() if "riferit" in ln.lower()), None)
            title = re.search(r"<title>(.*?)</title>", html, re.I | re.S)
            kind = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(canon).query)).get("type", "?")
            pages.append({"url": canon, "kind": kind, "title": re.sub(r"\s+", " ", title.group(1)).strip() if title else "",
                          "reference": ref, "stale": f.stale, "tables": parse_tables(html)})
            if discover:
                queue += [l["href"] for l in links if re.search(r"stazion\w*\.php\?.*type=", l["href"])]
        code_prov: dict[str, str] = {}
        for pg in pages:
            for t in pg["tables"]:
                pc, cc = province_col(t["header"], t["rows"]), code_col(t["header"], t["rows"])
                if pc is not None and cc is not None:
                    for r in t["rows"]:
                        if pc < len(r) and cc < len(r):
                            code_prov[r[cc].strip()] = r[pc].strip().upper()
        out_tables, codes = [], set()
        for pg in pages:
            for t in pg["tables"]:
                pc, cc = province_col(t["header"], t["rows"]), code_col(t["header"], t["rows"])
                rows, mode = t["rows"], "nessun filtro"
                if prov:
                    if pc is not None:
                        rows, mode = [r for r in rows if pc < len(r) and r[pc].strip().upper() == prov], "colonna provincia"
                    elif cc is not None:
                        rows, mode = [r for r in rows if cc < len(r) and code_prov.get(r[cc].strip()) == prov], "codice stazione"
                    else:
                        mode = "filtro non possibile (tabella senza provincia/codice)"
                if cc is not None:
                    codes.update(r[cc].strip() for r in rows if cc < len(r))
                out_tables.append({"kind": pg["kind"], "title": pg["title"], "reference": pg["reference"], "filter": mode,
                                   "rows_total": len(t["rows"]), "rows": rows, "header": t["header"]})
        full: dict[str, Any] = {"province": prov or "tutte", "generated": now_iso(), "stations_distinct": len(codes),
                                "source": "CFR Toscana - rete SIR, dati in tempo reale NON validati",
                                "tables": out_tables, "errors": errors}
        if include_registry and codes:
            try:
                full["sir_registry"] = [i for i in self._sir_items(force)
                                        if codes & set(re.findall(r"TOS\d{8}", json.dumps(i, ensure_ascii=False)))][:600]
            except Exception as e:
                full["sir_registry_error"] = f"{type(e).__name__}: {e}"
        text = json.dumps(full, ensure_ascii=False, separators=(",", ":"))
        key = f"province:{prov or 'ALL'}"
        path = self.s.cache_save(key, "province", text.encode("utf-8"), "json")
        meta = {"province": prov or "tutte", "stations_distinct": len(codes), "saved_as": str(path),
                "tables": [{"kind": t["kind"], "rows": len(t["rows"]), "reference": t["reference"], "filter": t["filter"]}
                           for t in out_tables], "errors": errors, "format": "json"}
        if not out_tables:
            meta["warning"] = "Nessuna tabella trovata: il CFR potrebbe aver cambiato pagina/struttura."
        return page(meta, text, key, offset, max_chars)

    def full_update(self, place: str | None = None, province: str | None = None, progress=None) -> dict:
        """Aggiornamento SINCRONO di tutto (forza la rilettura). progress(i, n, etichetta, stato, dettaglio)."""
        prov = norm_province(self.province if province is None else province)
        place = (place or "").strip() or default_place(prov)
        steps = [
            (f"LaMMA - previsione {place}", lambda: self.lamma_forecast(place, force=True, max_chars=1000)),
            ("LaMMA - bollettino regionale", lambda: self.lamma_bulletin(force=True, max_chars=1000)),
            (f"meteoAM - {place}", lambda: self.meteoam_forecast(place=place, force=True, max_chars=1000)),
            ("METAR/TAF aeroporti toscani", lambda: self.metar(force=True)),
            ("CFR - stato allerte", lambda: self.cfr_bulletin(force=True)),
            (f"CFR/SIR - stazioni {prov or 'tutta la Toscana'}", lambda: self.province_stations(prov, force=True, max_chars=1000)),
            ("SIR - registro stazioni", lambda: self._sir_items(force=True)),
        ]
        t0, res = time.time(), []
        for i, (label, fn) in enumerate(steps, 1):
            if progress:
                progress(i, len(steps), label, "in corso", "")
            try:
                r = fn()
                if isinstance(r, dict) and "stations_distinct" in r:
                    det = f'{r["stations_distinct"]} stazioni; ' + ", ".join(f'{t["kind"]}:{t["rows"]}' for t in r["tables"])
                    if r["errors"]:
                        det += f' (errori su {len(r["errors"])} pagine)'
                elif isinstance(r, list):
                    det = f"{len(r)} stazioni in anagrafica"
                else:
                    det = "copia salvata (fonte offline)" if isinstance(r, dict) and r.get("stale") else "aggiornato"
                ok = True
            except Exception as e:
                ok, det = False, f"{type(e).__name__}: {str(e)[:160]}"
            res.append({"step": label, "ok": ok, "detail": det})
            if progress:
                progress(i, len(steps), label, "OK" if ok else "ERRORE", det)
        return {"province": prov or "tutte", "place": place, "ok": sum(r["ok"] for r in res), "total": len(res),
                "seconds": round(time.time() - t0, 1), "steps": res}

    # ---- Catalogo fonti e scarico guidato dagli agenti ------------------------------
    def _last_fetch(self, prefix: str) -> str | None:
        r = self.s.q("SELECT max(fetched_at) t FROM cache WHERE key LIKE ?", (prefix + "%",))
        t = r[0]["t"] if r else None
        return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if t else None

    def resolve_location(self, place: str) -> dict:
        slug = slugify(place)
        out: dict[str, Any] = {"query": place, "slug": slug}
        try:
            g = self.geocode(place)
            out["coordinates"] = {"lat": g["lat"], "lon": g["lon"], "name": g.get("name"), "region": g.get("admin1"),
                                  "province_raw": g.get("admin2"), "elevation": g.get("elevation"), "via": g.get("source")}
        except Exception as e:
            out["coordinates_error"] = f"{type(e).__name__}: {e}"
        prov = PLACE_PROV.get(slug)
        raw = (out.get("coordinates") or {}).get("province_raw")
        if not prov and raw:
            try:
                prov = norm_province(re.sub(r"^(Provincia|Citt[aà] Metropolitana|Province|Metropolitan City)\s+(di|of)\s+", "", raw, flags=re.I))
            except ValueError:
                prov = None
        out["province_guess"] = prov
        out["province_note"] = ("dedotta dal geocoder: verifica se e' critico" if prov and not PLACE_PROV.get(slug)
                                else None if prov else "non determinata: passa province esplicitamente")
        try:
            m = self.lamma_locations(place)["locations"]
            out["lamma_matches"] = m[:10]
            out["lamma_available"] = any(l["slug"] == slug for l in m)
        except Exception as e:
            out["lamma_matches_error"] = f"{type(e).__name__}: {e}"
        out["configured_province"] = self.province
        return out

    def sources_catalog(self, place: str | None = None) -> dict:
        slug = slugify(place) if place else None
        srcs = []
        for sid, (portal, title, desc, need, opt, ttl, prefix) in SOURCES.items():
            pre = prefix.format(slug=slug) if "{slug}" in prefix and slug else prefix.replace("{slug}", "")
            srcs.append({"id": sid, "portal": portal, "title": title, "description": desc, "required": need,
                         "optional": opt, "cache_ttl": ttl, "last_downloaded": self._last_fetch(pre)})
        cat: dict[str, Any] = {
            "portals": PORTALS, "sources": srcs, "sources_count": len(srcs),
            "defaults": {"province": self.province, "place": default_place(self.province)},
            "provinces": PROVINCES,
            "how_to": ["1) resolve_location(place) per coordinate, provincia e localita' LaMMA corrispondenti;",
                       "2) scegli gli id da sources_catalog;",
                       "3) download_location_data(place, sources=[...], province?, lat/lon?, station_ids?, refresh?);",
                       "4) leggi i dettagli con weather_snapshot_get(key, offset) oppure con i tool specifici;",
                       "5) per dataset non elencati: lamma_catalog_search + download_resource(url)."]}
        if place:
            cat["place"] = place
            try:
                cat["resolved"] = self.resolve_location(place)
            except Exception as e:
                cat["resolved_error"] = str(e)
        return cat

    @staticmethod
    def _brief(r: Any, limit: int) -> Any:
        if isinstance(r, dict) and "content" in r:
            c = r["content"]
            o = {k: v for k, v in r.items() if k != "content"}
            o.update(preview=c[:limit], preview_truncated=len(c) > limit)
            return o
        t = json.dumps(r, ensure_ascii=False, separators=(",", ":"), default=str)
        return r if len(t) <= limit else {"preview": t[:limit], "preview_truncated": True, "total_chars": len(t)}

    def download_location_data(self, place: str | None = None, sources: list[str] | None = None, province: str | None = None,
                               lat: float | None = None, lon: float | None = None, station_ids: list[str] | None = None,
                               kinds: list[str] | None = None, icao: str | None = None, year: int | None = None,
                               network_kinds: list[str] | None = None, refresh: bool = False, max_chars_each: int = 4000) -> dict:
        """Scarica e salva le fonti scelte dall'agente per un luogo. Ogni fonte e' indipendente: un errore non ferma le altre."""
        ids = list(SOURCES) if not sources or [x.lower() for x in sources] == ["all"] else [x.strip() for x in sources]
        unknown = [i for i in ids if i not in SOURCES]
        if unknown:
            raise ValueError(f"Fonti sconosciute {unknown}. Valide: {list(SOURCES)} oppure ['all']")
        prov = norm_province(self.province if province is None else province)
        place = (place or "").strip() or None
        lim = max(500, min(int(max_chars_each), 60_000))
        have_geo = bool(place) or (lat is not None and lon is not None)
        cap = default_place(prov)

        def need(cond: bool, msg: str):
            if not cond:
                raise LookupError(msg)

        jobs = {
            "lamma_forecast": lambda: (need(bool(place), "serve place"), self.lamma_forecast(place, max_chars=lim, force=refresh))[1],
            "lamma_bulletin": lambda: self.lamma_bulletin(max_chars=lim, force=refresh),
            "lamma_stations": lambda: self.lamma_stations_dump(place, 60),
            "lamma_catalog": lambda: {"lamma": self.ckan_search(place or cap, 10, "lamma"),
                                      "toscana": self.ckan_search(place or cap, 10, "toscana")},
            "meteoam_atmosphere": lambda: (need(have_geo, "serve place oppure lat+lon"),
                                           self.meteoam_forecast(place, lat, lon, "preset1", max_chars=lim, force=refresh))[1],
            "meteoam_marine": lambda: (need(have_geo, "serve place oppure lat+lon"),
                                       self.meteoam_forecast(place, lat, lon, "preset2", max_chars=lim, force=refresh))[1],
            "metar": lambda: self.metar(icao or TOSCANA_ICAO, "metar", force=refresh),
            "taf": lambda: self.metar(icao or TOSCANA_ICAO, "taf", force=refresh),
            "cfr_alerts": lambda: self.cfr_bulletin(force=refresh),
            "cfr_stations": lambda: self.province_stations(prov, kinds, refresh, False, 0, lim),
            "sir_registry": lambda: self.province_stations(prov, kinds, refresh, True, 0, lim),
            "sir_daily": lambda: (need(bool(station_ids), "servono station_ids (es. TOS01004683, vedi cfr_stations)"),
                                  {sid: self.sir_daily(sid, year, 0, lim) for sid in station_ids})[1],
            "sir_network": lambda: {k: self.sir_network(k, place, 40) for k in (network_kinds or ["pluviometri", "idrometri"])},
        }
        results: dict[str, Any] = {}

        def run(i: str):
            try:
                return i, {"status": "ok", "data": self._brief(jobs[i](), lim)}
            except LookupError as e:
                return i, {"status": "skipped", "reason": str(e)}
            except Exception as e:
                return i, {"status": "error", "reason": f"{type(e).__name__}: {str(e)[:200]}"}

        with ThreadPoolExecutor(max_workers=5) as ex:
            for i, r in ex.map(run, ids):
                results[i] = r
        ok = sum(r["status"] == "ok" for r in results.values())
        return {"place": place, "province": prov or "tutte", "generated": now_iso(), "requested": ids, "ok": ok,
                "skipped": sum(r["status"] == "skipped" for r in results.values()),
                "errors": sum(r["status"] == "error" for r in results.values()), "results": results,
                "tip": "Tutto e' stato salvato su disco. Per il testo completo: weather_snapshot_get(key, offset) con la 'key' "
                       "della fonte, oppure il tool specifico con offset/max_chars."}

    # ---- viste aggregate ----------------------------------------------------
    def overview(self, place: str = "Firenze", max_chars_each: int = 8000) -> dict:
        jobs = {
            "lamma_forecast": lambda: self.lamma_forecast(place, max_chars=max_chars_each),
            "lamma_bulletin": lambda: self.lamma_bulletin(max_chars=max_chars_each),
            "meteoam": lambda: self.meteoam_forecast(place=place, max_chars=max_chars_each),
            "cfr": lambda: self.cfr_bulletin(),
            "metar_toscana": lambda: self.metar(),
        }
        out: dict[str, Any] = {"place": place, "generated": now_iso()}
        with ThreadPoolExecutor(max_workers=5) as ex:
            futs = {k: ex.submit(fn) for k, fn in jobs.items()}
            for k, fu in futs.items():
                try:
                    out[k] = fu.result()
                except Exception as e:
                    out[k] = {"error": f"{type(e).__name__}: {e}"}
        return out

    def snapshot(self, key: str, offset: int = 0, max_chars: int = DEFAULT_CHARS, history_index: int = 0) -> dict:
        hist = self.s.cache_history(key)
        if not hist:
            raise KeyError(f"Nessuno snapshot per la chiave '{key}' (usa weather_cache_list)")
        p = hist[min(int(history_index), len(hist) - 1)]
        return page({"saved_as": str(p), "snapshots_available": len(hist)}, decode_bytes(p.read_bytes()),
                    key, offset, max_chars)

    def cache_list(self, source: str | None = None, limit: int = 100) -> list[dict]:
        sql = "SELECT key,source,fetched_at,size,path FROM cache {w} ORDER BY fetched_at DESC LIMIT ?"
        rows = self.s.q(sql.format(w="WHERE source=?"), (source, int(limit))) if source else \
            self.s.q(sql.format(w=""), (int(limit),))
        for r in rows:
            r["fetched_at"] = dt.datetime.fromtimestamp(r["fetched_at"], dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return rows


class _Text(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "head"}
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "table", "section", "article"}

    def __init__(self, base: str):
        super().__init__(convert_charrefs=True)
        self.base, self.buf, self.links, self._skip, self._a = base, [], [], 0, None

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        if tag in self.BLOCK:
            self.buf.append("\n")
        if tag == "a":
            href = dict(attrs).get("href")
            self._a = {"href": urllib.parse.urljoin(self.base, href), "text": ""} if href else None

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        if tag in self.BLOCK:
            self.buf.append("\n")
        if tag == "a" and self._a:
            self._a["text"] = re.sub(r"\s+", " ", self._a["text"]).strip()
            self.links.append(self._a)
            self._a = None

    def handle_data(self, data):
        if self._skip:
            return
        self.buf.append(data)
        if self._a is not None:
            self._a["text"] += data


def html_to_text(html: str, base: str) -> tuple[str, list[dict]]:
    p = _Text(base)
    p.feed(html)
    txt = re.sub(r"[ \t\r\f\v]+", " ", "".join(p.buf))
    txt = re.sub(r"\n\s*\n+", "\n", txt).strip()
    seen, links = set(), []
    for l in p.links:
        if l["href"] not in seen:
            seen.add(l["href"])
            links.append(l)
    return txt, links


class _Tables(HTMLParser):
    """Estrae le <table> di primo livello (celle con colspan espanse)."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables: list[dict] = []
        self.depth, self._skip = 0, 0
        self._t = self._row = self._cell = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("script", "style"):
            self._skip += 1
        elif tag == "table":
            self.depth += 1
            if self.depth == 1:
                self._t = {"rows": []}
        elif self._t is not None and self.depth == 1:
            if tag == "tr":
                self._row = {"cells": [], "th_only": True}
            elif tag in ("td", "th") and self._row is not None:
                try:
                    span = max(1, min(int(a.get("colspan") or 1), 30))
                except ValueError:
                    span = 1
                self._cell = {"text": "", "span": span, "th": tag == "th"}

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1
        elif tag in ("td", "th") and self._cell is not None and self._row is not None:
            txt = re.sub(r"\s+", " ", self._cell["text"]).strip()
            self._row["cells"].extend([txt] * self._cell["span"])
            if not self._cell["th"]:
                self._row["th_only"] = False
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._row["cells"] and self._t is not None:
                self._t["rows"].append(self._row)
            self._row = None
        elif tag == "table":
            if self.depth == 1 and self._t is not None:
                self.tables.append(self._t)
                self._t = None
            self.depth = max(0, self.depth - 1)

    def handle_data(self, data):
        if self._cell is not None and not self._skip:
            self._cell["text"] += data


def parse_tables(html: str) -> list[dict]:
    p = _Tables()
    p.feed(html)
    out = []
    for t in p.tables:
        hdr = [r["cells"] for r in t["rows"] if r["th_only"]]
        data = [r["cells"] for r in t["rows"] if not r["th_only"]]
        if not data:
            continue
        width = max(len(r) for r in data)
        header = []
        for i in range(width):
            parts: list[str] = []
            for hr in hdr:
                if i < len(hr) and hr[i] and hr[i] not in parts:
                    parts.append(hr[i])
            header.append(" / ".join(parts) or f"col{i + 1}")
        out.append({"header": header, "rows": data})
    return out


def _col_by_values(header: list[str], rows: list[list[str]], pred, min_ratio: float = 0.6) -> int | None:
    best, idx = 0, None
    for i in range(len(header)):
        vals = [r[i] for r in rows if i < len(r) and r[i]]
        hit = sum(1 for v in vals if pred(v))
        if vals and hit / len(vals) >= min_ratio and hit > best:
            best, idx = hit, i
    return idx


def province_col(header, rows) -> int | None:
    for i, h in enumerate(header):
        if re.search(r"^prov", h.strip(), re.I) or "provinc" in h.lower():
            return i
    return _col_by_values(header, rows, lambda v: v.strip().upper() in PROVINCES)


def code_col(header, rows) -> int | None:
    return _col_by_values(header, rows, lambda v: re.fullmatch(r"TOS\d{8}", v.strip()) is not None, 0.5)


def _canon_cfr(url: str) -> str | None:
    u = urllib.parse.urlparse(url)
    if not (u.hostname or "").endswith("cfr.toscana.it"):
        return None
    path = u.path
    if re.search(r"/monitoraggio/stazion\w*\.php$", path):
        path = "/monitoraggio/stazioni.php"
    q = urllib.parse.urlencode(sorted(urllib.parse.parse_qsl(u.query)))
    return f"https://www.cfr.toscana.it{path}" + (f"?{q}" if q else "")


# =============================================================================
# Server MCP (compatibile con mcp 1.x FastMCP e mcp 2.x MCPServer)
# =============================================================================
STORE: Store
FIT: FitService
WX: Weather

INSTRUCTIONS = (
    "Server locale: (1) file .fit di allenamento convertiti in XML completo + riepiloghi + TCX; "
    "(2) meteo Toscana: previsioni LaMMA (xml), meteoAM (json orario), stazioni LaMMA/SIR, bollettini CFR, "
    "METAR/TAF. FLUSSO CONSIGLIATO: sources_catalog -> resolve_location -> download_location_data(sources=[...]) "
    "per scegliere quali dati scaricare da quali portali. Le risposte lunghe sono paginate: usa next_offset (o weather_snapshot_get) per proseguire. "
    "Tutti i dati letti vengono salvati su disco e riusati se la fonte e' offline (campo 'stale').")


def t_fit_import_file(path: str) -> dict:
    """Import a local .fit file by absolute path; converts it to XML and stores it. Returns id + summary."""
    return FIT.import_file(path)


def t_fit_import_base64(filename: str, data_base64: str) -> dict:
    """Import a .fit file sent as base64 (use when the file is not on this machine)."""
    return FIT.import_bytes(base64.b64decode(data_base64), filename)


def t_fit_list(limit: int = 50, sport: str | None = None) -> dict:
    """List imported FIT files (newest first). Optional sport filter (running, cycling...)."""
    return {"files": FIT.list(limit, sport)}


def t_fit_summary(fit_id: int) -> dict:
    """Session summary of a FIT file: sport, start, duration, distance, HR, power, device, message counts."""
    return FIT.summary(fit_id)


def t_fit_get_xml(fit_id: int, message: str | None = None, every_n: int = 1,
                  offset: int = 0, max_chars: int = DEFAULT_CHARS) -> dict:
    """Get the FIT file as XML (one <message name=...> per line). Filter with message='record'|'lap'|'session'|'event'...;
    every_n thins the lines (e.g. 10 = every 10th record). Paginated via offset/next_offset."""
    txt = FIT.xml_text(fit_id, message, every_n)
    return page({"fit_id": fit_id, "message": message, "every_n": every_n, "format": "xml"}, txt, f"fit:{fit_id}", offset, max_chars)


def t_fit_export_tcx(fit_id: int, offset: int = 0, max_chars: int = DEFAULT_CHARS) -> dict:
    """Convert the activity to TCX (Garmin Training Center), save it on disk and return its text (paginated)."""
    p = FIT.tcx(fit_id)
    return page({"fit_id": fit_id, "saved_as": str(p), "format": "tcx"}, p.read_text(encoding="utf-8"), f"tcx:{fit_id}", offset, max_chars)


def t_fit_delete(fit_id: int) -> dict:
    """Delete an imported FIT file with its XML/TCX."""
    return FIT.delete(fit_id)


def t_storage_info() -> dict:
    """Where data is stored and how much is stored."""
    return {"data_dir": str(STORE.root), "fit_files": STORE.q("SELECT count(*) n FROM fit")[0]["n"],
            "weather_snapshots": STORE.q("SELECT count(*) n FROM cache")[0]["n"], "inbox": str(STORE.root / "inbox"),
            "version": VERSION}


def t_lamma_locations(query: str | None = None) -> dict:
    """List the ~287 Tuscan places with a LaMMA forecast (filter with query)."""
    return WX.lamma_locations(query)


def t_lamma_forecast(location: str, offset: int = 0, max_chars: int = DEFAULT_CHARS, refresh: bool = False) -> dict:
    """LaMMA municipal forecast XML for a Tuscan place (updated twice a day)."""
    return WX.lamma_forecast(location, offset, max_chars, refresh)


def t_lamma_bulletin(offset: int = 0, max_chars: int = DEFAULT_CHARS, refresh: bool = False) -> dict:
    """LaMMA regional weather bulletin for Tuscany (XML, 5 days)."""
    return WX.lamma_bulletin(offset, max_chars, refresh)


def t_lamma_stations(station: str | None = None, limit: int = 200) -> dict:
    """LaMMA weather stations 30-min data dump (CSV from Open Data Toscana); filter rows by text."""
    return WX.lamma_stations_dump(station, limit)


def t_lamma_catalog_search(q: str, rows: int = 20, portal: str = "lamma") -> dict:
    """Search the LaMMA (portal='lamma') or Regione Toscana (portal='toscana') open data CKAN catalogs."""
    return WX.ckan_search(q, rows, portal)


def t_lamma_catalog_dataset(dataset_id: str, portal: str = "lamma", offset: int = 0, max_chars: int = DEFAULT_CHARS) -> dict:
    """Full metadata (all resources/URLs) of a CKAN dataset."""
    return WX.ckan_dataset(dataset_id, portal, offset, max_chars)


def t_download_resource(url: str, offset: int = 0, max_chars: int = DEFAULT_CHARS, refresh: bool = False) -> dict:
    """Download a data resource (csv/xml/json/pdf) from an allowed Tuscan/meteo host; saved on disk, text paginated."""
    return WX.download_resource(url, offset, max_chars, refresh)


def t_lamma_sync_all(workers: int = 6) -> dict:
    """Download and store ALL LaMMA municipal forecasts + the bulletin (slow: a few hundred requests)."""
    return WX.lamma_sync_all(workers)


def t_meteoam_forecast(place: str | None = None, lat: float | None = None, lon: float | None = None,
                       preset: str = "preset1", offset: int = 0, max_chars: int = DEFAULT_CHARS, refresh: bool = False) -> dict:
    """meteoAM (Aeronautica Militare) hourly meteogram JSON. preset1 = atmosphere, preset2 = marine. Give place or lat+lon."""
    return WX.meteoam_forecast(place, lat, lon, preset, offset, max_chars, refresh)


def t_meteoam_sync(places: list[str] | None = None) -> dict:
    """Download and store meteoAM meteograms (both presets) for many places (default: main Tuscan towns)."""
    return WX.meteoam_sync(places)


def t_metar(icao: str = TOSCANA_ICAO, kind: str = "metar", hours: int = 6) -> dict:
    """Aviation observations/forecasts (METAR or TAF) for ICAO codes, default Pisa/Firenze/Grosseto (NOAA AviationWeather)."""
    return WX.metar(icao, kind, hours)


def t_sources_catalog(place: str | None = None) -> dict:
    """START HERE. Lists every portal and downloadable data source (id, what it contains, required/optional parameters,
    cache TTL, when it was last downloaded) and the recommended workflow. With place, also resolves the location."""
    return WX.sources_catalog(place)


def t_resolve_location(place: str) -> dict:
    """Resolve a place name to coordinates, likely province (sigla) and matching LaMMA localities."""
    return WX.resolve_location(place)


def t_download_location_data(place: str | None = None, sources: list[str] | None = None, province: str | None = None,
                             lat: float | None = None, lon: float | None = None, station_ids: list[str] | None = None,
                             kinds: list[str] | None = None, icao: str | None = None, year: int | None = None,
                             network_kinds: list[str] | None = None, refresh: bool = False, max_chars_each: int = 4000) -> dict:
    """Download from the web (and store locally) the data sources YOU choose for a location. sources = list of ids from
    sources_catalog, or ['all']. Sources run in parallel and fail independently. Returns status + short preview for each;
    read full content with weather_snapshot_get. refresh=true forces re-download, otherwise recent cache is reused."""
    return WX.download_location_data(place, sources, province, lat, lon, station_ids, kinds, icao, year, network_kinds, refresh, max_chars_each)


def t_province_stations(province: str | None = None, kinds: list[str] | None = None, refresh: bool = False,
                        include_sir_registry: bool = False, offset: int = 0, max_chars: int = DEFAULT_CHARS) -> dict:
    """Latest data of ALL monitoring stations of a Tuscan province (CFR/SIR network: hydrometers, thermometers,
    rain gauges, anemometers, hygrometers). province = sigla (FI, PI...) or name; omitted = configured province;
    'tutte' = whole region. Data as of the last refresh (cache 10 min; refresh=true forces a read)."""
    return WX.province_stations(province, kinds, refresh, include_sir_registry, offset, max_chars)


def t_province_update(province: str | None = None, place: str | None = None) -> dict:
    """Full synchronous refresh: LaMMA forecast+bulletin, meteoAM, METAR, CFR alerts, all province stations, SIR registry."""
    return WX.full_update(place, province)


def t_sir_stations(query: str | None = None, limit: int = 50) -> dict:
    """SIR Toscana hydro-meteo station registry (ids like TOS01004965); filter by text."""
    return WX.sir_stations(query, limit)


def t_sir_daily(station_id: str, year: int | None = None, offset: int = 0, max_chars: int = DEFAULT_CHARS) -> dict:
    """SIR Toscana daily series for a station/year (CSV: Tmin,Tmax,Tmed,Umin,Umax,Umed,Ptot,Vvel,Vdir,Rmed)."""
    return WX.sir_daily(station_id, year, offset, max_chars)


def t_sir_network(kind: str = "pluviometri", query: str | None = None, limit: int = 50) -> dict:
    """SIR Toscana monitoring network layers via WFS: pluviometri | idrometri | termometri."""
    return WX.sir_network(kind, query, limit)


def t_cfr_bulletin(refresh: bool = False) -> dict:
    """CFR Toscana (Centro Funzionale Regionale) home: alert colour codes, latest bulletins, links."""
    return WX.cfr_bulletin(refresh)


def t_cfr_read(url: str, offset: int = 0, max_chars: int = DEFAULT_CHARS) -> dict:
    """Read a CFR/SIR page linked from cfr_bulletin (vigilanza meteo, valutazione criticita', avvisi) as text."""
    return WX.cfr_read(url, offset, max_chars)


def t_weather_overview(place: str = "Firenze", max_chars_each: int = 8000) -> dict:
    """One-shot: LaMMA forecast+bulletin, meteoAM, CFR alerts and METAR for a Tuscan place (parallel)."""
    return WX.overview(place, max_chars_each)


def t_weather_snapshot_get(key: str, offset: int = 0, max_chars: int = DEFAULT_CHARS, history_index: int = 0) -> dict:
    """Read a stored weather snapshot by key (see weather_cache_list); history_index=1 is the previous snapshot."""
    return WX.snapshot(key, offset, max_chars, history_index)


def t_weather_cache_list(source: str | None = None, limit: int = 100) -> dict:
    """List stored weather data (key, source, timestamp, size)."""
    return {"items": WX.cache_list(source, limit)}


TOOLS = [v for k, v in sorted(globals().items()) if k.startswith("t_") and callable(v)]


try:
    from mcp.server.fastmcp.exceptions import ToolError          # mcp 1.x
except ImportError:
    try:
        from mcp.server.mcpserver.exceptions import ToolError    # mcp 2.x
    except ImportError:                                          # SDK assente (solo uso come libreria)
        ToolError = RuntimeError


def _aio(fn):
    """Esegue il tool in un thread (I/O bloccante) e rende leggibili gli errori al client."""
    @functools.wraps(fn)
    async def w(*a, **k):
        try:
            return await asyncio.to_thread(fn, *a, **k)
        except ToolError:
            raise
        except httpx.HTTPStatusError as e:
            raise ToolError(f"{fn.__name__[2:]}: la fonte ha risposto HTTP {e.response.status_code} per {e.request.url}") from None
        except httpx.RequestError as e:
            raise ToolError(f"{fn.__name__[2:]}: fonte non raggiungibile ({type(e).__name__}: {e}) e nessuna copia salvata") from None
        except (ValueError, KeyError, LookupError) as e:          # errori d'uso: niente traceback nel log
            log.warning("Tool %s: %s", fn.__name__, e)
            raise ToolError(f"{fn.__name__[2:]}: {e}") from None
        except Exception as e:
            log.exception("Errore nel tool %s", fn.__name__)
            raise ToolError(f"{fn.__name__[2:]}: {type(e).__name__}: {e}") from None
    return w


def build_mcp(host: str = "127.0.0.1", port: int = DEFAULT_PORT):
    """Costruisce il server con la classe giusta per la versione di SDK installata."""
    try:
        from mcp.server.fastmcp import FastMCP as Srv          # mcp 1.x
        v2 = False
    except ImportError:
        from mcp.server.mcpserver import MCPServer as Srv      # mcp 2.x
        v2 = True
    srv = Srv("fitwx-mcp", instructions=INSTRUCTIONS) if v2 else \
        Srv("fitwx-mcp", instructions=INSTRUCTIONS, host=host, port=port, stateless_http=True, json_response=True)
    for fn in TOOLS:
        srv.tool(name=fn.__name__[2:])(_aio(fn))

    @srv.resource("fit://list", mime_type="application/json")
    def res_list() -> str:
        return json.dumps(FIT.list(200), ensure_ascii=False)

    @srv.resource("fit://{fit_id}/xml", mime_type="application/xml")
    def res_xml(fit_id: str) -> str:
        return FIT.xml_text(int(fit_id))

    @srv.prompt()
    def analizza_allenamento(fit_id: int, localita: str = "Firenze") -> str:
        """Analizza un allenamento alla luce del meteo del giorno."""
        return (f"Usa fit_summary({fit_id}) e fit_get_xml({fit_id}, message='lap'), poi weather_overview('{localita}') "
                "e (se utile) sir_daily per la stazione SIR piu' vicina. Descrivi l'allenamento, l'effetto di "
                "temperatura/vento/pioggia e dai 3 suggerimenti pratici.")
    return srv, v2


class TokenMiddleware:
    """ASGI puro: richiede 'Authorization: Bearer <token>' se configurato."""
    def __init__(self, app, token: str):
        self.app, self.token = app, token

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            auth = dict(scope["headers"]).get(b"authorization", b"").decode()
            if auth != f"Bearer {self.token}":
                await send({"type": "http.response.start", "status": 401, "headers": [(b"content-type", b"text/plain")]})
                await send({"type": "http.response.body", "body": b"Unauthorized"})
                return
        await self.app(scope, receive, send)


class McpHttpServer:
    def __init__(self, port: int, token: str = ""):
        self.port, self.token = port, token
        self.thread: threading.Thread | None = None
        self.server = None
        self.error: str | None = None

    @property
    def running(self) -> bool:
        return bool(self.thread and self.thread.is_alive())

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    def start(self) -> None:
        if self.running:
            return
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
            if s.connect_ex(("127.0.0.1", self.port)) == 0:
                raise OSError(f"Porta {self.port} gia' in uso")
        import uvicorn
        srv, v2 = build_mcp("127.0.0.1", self.port)
        app = srv.streamable_http_app(stateless_http=True, json_response=True, host="127.0.0.1") if v2 \
            else srv.streamable_http_app()
        if self.token:
            app.add_middleware(TokenMiddleware, token=self.token)
        cfg = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_config=None, log_level="warning", access_log=False)
        self.server = uvicorn.Server(cfg)
        self.server.install_signal_handlers = lambda: None
        self.error = None

        def run():
            try:
                asyncio.run(self.server.serve())
            except BaseException as e:  # SystemExit su bind fallito
                self.error = f"{type(e).__name__}: {e}"
                log.error("Server MCP terminato: %s", self.error)
        self.thread = threading.Thread(target=run, name="mcp-http", daemon=True)
        self.thread.start()
        for _ in range(50):              # attende l'avvio (max 5 s)
            time.sleep(0.1)
            if getattr(self.server, "started", False) or not self.thread.is_alive():
                break
        if not self.running:
            raise RuntimeError(self.error or "avvio fallito")
        log.info("Server MCP attivo su %s", self.url)

    def stop(self) -> None:
        if self.server:
            self.server.should_exit = True
        if self.thread:
            self.thread.join(timeout=8)
        log.info("Server MCP fermato")


class InboxWatcher(threading.Thread):
    """Importa automaticamente i .fit copiati in <dati>\\inbox."""
    def __init__(self, fit: FitService, on_change=None):
        super().__init__(daemon=True, name="inbox")
        self.fit, self.on_change, self.stop_ev = fit, on_change, threading.Event()
        self.dir = fit.s.root / "inbox"
        (self.dir / "_done").mkdir(exist_ok=True)

    def run(self):
        while not self.stop_ev.wait(3):
            changed = False
            for p in sorted(self.dir.glob("*.fit")) + sorted(self.dir.glob("*.FIT")):
                try:
                    time.sleep(0.3)                       # file in copia?
                    r = self.fit.import_file(str(p))
                    log.info("Inbox: %s -> id %s%s", p.name, r["id"], " (duplicato)" if r.get("duplicate") else "")
                    shutil.move(str(p), str(self.dir / "_done" / p.name))
                    changed = True
                except Exception as e:
                    log.error("Inbox: %s non importato: %s", p.name, e)
                    try:
                        shutil.move(str(p), str(self.dir / "_done" / (p.name + ".errore")))
                    except OSError:
                        pass
            if changed and self.on_change:
                self.on_change()


# =============================================================================
# Config + UI (tkinter, minima)
# =============================================================================
class Config:
    def __init__(self, path: Path):
        self.path = path
        self.d = {"port": DEFAULT_PORT, "place": "", "province": "FI", "autostart": True, "update_on_start": False, "token": "",
                  "win_w": 1500, "win_h": 965, "win_outer": True}
        try:
            self.d.update(json.loads(path.read_text(encoding="utf-8")))
        except Exception:
            pass

    def save(self):
        self.path.write_text(json.dumps(self.d, indent=2), encoding="utf-8")


class QueueHandler(logging.Handler):
    def __init__(self, q: queue.Queue):
        super().__init__()
        self.q = q

    def emit(self, record):
        self.q.put(self.format(record))


def _dpi_aware() -> None:
    """Windows: il processo diventa DPI-aware, cosi' 1 unita' di geometry = 1 pixel FISICO (come PowerToys Screen Ruler)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)      # per-monitor
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def _outer_size(root) -> tuple[int, int]:
    """Dimensione VISIBILE della finestra intera (barra del titolo e bordi inclusi), in pixel fisici."""
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes
            hwnd = ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
            r = wintypes.RECT()
            if ctypes.windll.dwmapi.DwmGetWindowAttribute(wintypes.HWND(hwnd), 9, ctypes.byref(r), ctypes.sizeof(r)) != 0:
                ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(r))
            return r.right - r.left, r.bottom - r.top
        except Exception:
            pass
    dx, dy = root.winfo_rootx() - root.winfo_x(), root.winfo_rooty() - root.winfo_y()
    return root.winfo_width() + 2 * dx, root.winfo_height() + dy + dx


def apply_window_size(root, w: int, h: int, outer: bool = True) -> dict:
    """Porta la finestra a w x h pixel fisici: 'outer' = finestra intera (come la misura il righello), altrimenti area interna."""
    root.geometry(f"{w}x{h}")
    root.update()
    if outer:
        for _ in range(3):
            ow, oh = _outer_size(root)
            if (ow, oh) == (w, h):
                break
            root.geometry(f"{root.winfo_width() + (w - ow)}x{root.winfo_height() + (h - oh)}")
            root.update()
    root.minsize(root.winfo_width(), root.winfo_height())
    ow, oh = _outer_size(root)
    return {"client": (root.winfo_width(), root.winfo_height()), "outer": (ow, oh),
            "scale_pct": round(root.winfo_fpixels("1i") / 96 * 100)}


def run_ui(cfg: Config, inbox_cb_holder: list) -> None:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    _dpi_aware()
    root = tk.Tk()
    root.title(f"{APP} {VERSION}")
    sc = root.winfo_fpixels("1i") / 96.0             # fattore di scala di Windows (1.0 = 100%)
    st = ttk.Style()
    st.configure("Big.TButton", padding=(int(14 * sc), int(8 * sc)), font=("Segoe UI", 10))
    st.configure("Side.TButton", padding=(int(8 * sc), int(5 * sc)))
    st.configure("Treeview", rowheight=int(22 * sc))
    logq: queue.Queue = queue.Queue()
    qh = QueueHandler(logq)
    qh.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))
    log.addHandler(qh)
    server = McpHttpServer(int(cfg.d["port"]), cfg.d.get("token", ""))

    def cur_prov() -> str | None:
        try:
            return norm_province(cfg.d.get("province"))
        except ValueError:
            return "FI"

    def prov_label() -> str:
        p = cur_prov()
        return "Tutte le province" if p is None else f"{p} — {PROVINCES[p]}"

    def bg(fn, label):
        def run():
            try:
                log.info("%s ...", label)
                res = fn()
                log.info("%s: completato %s", label, json.dumps(res, ensure_ascii=False)[:300] if isinstance(res, dict) else "")
            except Exception as e:
                log.error("%s: errore %s: %s", label, type(e).__name__, e)
            finally:
                root.after(0, refresh)
        threading.Thread(target=run, daemon=True).start()

    # ---------------- barra server ----------------
    top = ttk.LabelFrame(root, text="Server MCP (solo localhost)")
    top.pack(fill="x", padx=10, pady=(8, 4))
    top.columnconfigure(0, weight=1)
    status = tk.StringVar()
    ttk.Label(top, textvariable=status, font=("Segoe UI", 10, "bold")).grid(row=0, column=0, padx=8, pady=6, sticky="w")
    btn_srv = ttk.Button(top, text="Avvia", style="Side.TButton", width=12)
    btn_srv.grid(row=0, column=1, padx=4, pady=6)
    btn_cfg = ttk.Button(top, text="Copia config Claude", style="Side.TButton", width=20)
    btn_cfg.grid(row=0, column=2, padx=(4, 8), pady=6)

    def set_status():
        status.set(f"● ATTIVO   {server.url}" if server.running else "○ FERMO")
        btn_srv.config(text="Ferma" if server.running else "Avvia")

    def toggle():
        try:
            if server.running:
                server.stop()
            else:
                server.port, server.token = int(cfg.d["port"]), cfg.d.get("token", "")
                server.start()
        except Exception as e:
            messagebox.showerror(APP, str(e))
        set_status()
    btn_srv.config(command=toggle)

    def copy_cfg():
        tok = cfg.d.get("token", "")
        args = ["-y", "mcp-remote", server.url] + (["--header", f"Authorization:Bearer {tok}"] if tok else [])
        root.clipboard_clear()
        root.clipboard_append(json.dumps({"mcpServers": {"fit-meteo": {"command": "npx", "args": args}}}, indent=2))
        log.info("Configurazione Claude Desktop copiata negli appunti")
    btn_cfg.config(command=copy_cfg)

    # ---------------- FIT ----------------
    mid = ttk.LabelFrame(root, text="File FIT importati (XML esposto via MCP)")
    mid.pack(fill="both", expand=True, padx=10, pady=4)
    cols = ("id", "nome", "sport", "data", "dist_km", "durata", "record")
    tv = ttk.Treeview(mid, columns=cols, show="headings", height=8, selectmode="extended")
    for c, w, a in zip(cols, (45, 230, 90, 150, 75, 85, 70), ("e", "w", "w", "w", "e", "e", "e")):
        tv.heading(c, text=c)
        tv.column(c, width=int(w * sc), anchor=a)
    sb = ttk.Scrollbar(mid, command=tv.yview)
    tv.config(yscrollcommand=sb.set)

    def refresh():
        tv.delete(*tv.get_children())
        for r in FIT.list(500):
            s = int(r["duration_s"] or 0)
            tv.insert("", "end", values=(r["id"], r["name"], r["sport"] or "", (r["start_time"] or "")[:16],
                                         f'{(r["distance_m"] or 0) / 1000:.2f}',
                                         f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}", r["records"]))
        set_status()

    def sel_ids():
        return [int(tv.item(i)["values"][0]) for i in tv.selection()]

    def add():
        for p in filedialog.askopenfilenames(title="Seleziona file .fit", filetypes=[("FIT", "*.fit *.FIT")]):
            bg(lambda p=p: FIT.import_file(p), f"Import {Path(p).name}")

    def open_xml():
        for i in sel_ids():
            if hasattr(os, "startfile"):
                os.startfile(FIT.row(i)["xml_path"])

    def exp_tcx():
        for i in sel_ids():
            bg(lambda i=i: {"tcx": str(FIT.tcx(i))}, f"TCX id {i}")

    def delete():
        ids = sel_ids()
        if ids and messagebox.askyesno(APP, f"Eliminare {len(ids)} file (FIT+XML)?"):
            for i in ids:
                FIT.delete(i)
            refresh()

    def open_dir():
        if hasattr(os, "startfile"):
            os.startfile(str(STORE.root))
    bar = ttk.Frame(mid)
    # ordine di impaginazione: bottoni e scrollbar PRIMA della tabella, cosi' non vengono spinti fuori a scale alte
    bar.pack(side="right", fill="y", padx=8, pady=6)
    sb.pack(side="right", fill="y", pady=6)
    tv.pack(side="left", fill="both", expand=True, padx=(6, 0), pady=6)
    for t, c in (("Aggiungi .fit…", add), ("Apri XML", open_xml), ("Esporta TCX", exp_tcx),
                 ("Elimina", delete), ("Cartella dati", open_dir)):
        ttk.Button(bar, text=t, command=c, width=16, style="Side.TButton").pack(pady=3)

    # ---------------- Meteo ----------------
    wx = ttk.LabelFrame(root, text="Meteo e stazioni (LaMMA · meteoAM · SIR · CFR) — tutto salvato in locale")
    wx.pack(fill="x", padx=10, pady=4)
    for c in range(4):
        wx.columnconfigure(c, weight=1, uniform="b")
    prov_txt = tk.StringVar(value=f"Provincia: {prov_label()}")
    place_v = tk.StringVar(value=cfg.d.get("place", ""))
    info = ttk.Frame(wx)
    info.grid(row=0, column=0, columnspan=4, sticky="ew", padx=8, pady=(6, 2))
    ttk.Label(info, textvariable=prov_txt, font=("Segoe UI", 10, "bold")).pack(side="left")
    ttk.Label(info, text="     Località meteo (vuoto = capoluogo):").pack(side="left")
    ttk.Entry(info, textvariable=place_v, width=22).pack(side="left", padx=4)
    ttk.Button(info, text="Impostazioni…", style="Side.TButton", command=lambda: open_settings()).pack(side="right")

    def eff_place() -> str:
        return place_v.get().strip() or default_place(cur_prov())

    def save_place():
        cfg.d["place"] = place_v.get().strip()
        cfg.save()

    def update_now():
        """Aggiornamento SINCRONO: la finestra resta in primo piano finche' non finisce."""
        save_place()
        dlg = tk.Toplevel(root)
        dlg.title("Aggiornamento in corso")
        dlg.transient(root)
        dlg.protocol("WM_DELETE_WINDOW", lambda: None)
        ttk.Label(dlg, text=f"Provincia {prov_label()}  ·  località {eff_place()}",
                  font=("Segoe UI", 11, "bold")).pack(padx=14, pady=(12, 4), anchor="w")
        pb = ttk.Progressbar(dlg, length=700, maximum=7)
        pb.pack(padx=14, pady=4, fill="x")
        box = tk.Text(dlg, width=100, height=14, state="disabled", wrap="word")
        box.pack(padx=14, pady=6, fill="both", expand=True)
        btn = ttk.Button(dlg, text="Chiudi", state="disabled", style="Big.TButton", command=dlg.destroy)
        btn.pack(pady=(2, 12))
        root.update_idletasks()
        dlg.geometry(f"+{root.winfo_rootx() + 80}+{root.winfo_rooty() + 80}")
        dlg.grab_set()

        def write(line):
            box.config(state="normal")
            box.insert("end", line + "\n")
            box.see("end")
            box.config(state="disabled")

        def prog(i, n, label, state, det):
            pb.config(maximum=n)
            if state == "in corso":
                write(f"[{i}/{n}] {label} …")
                pb["value"] = i - 1
            else:
                write(f"        → {state}: {det}")
                pb["value"] = i
            dlg.update()

        root.config(cursor="watch")
        dlg.update()
        try:
            res = WX.full_update(eff_place(), cur_prov(), prog)
            write(f"\nCompletato: {res['ok']}/{res['total']} passaggi in {res['seconds']} s. Dati salvati in locale.")
            log.info("Aggiornamento completo: %s/%s ok (%s s)", res["ok"], res["total"], res["seconds"])
        except Exception as e:
            write(f"\nERRORE: {type(e).__name__}: {e}")
            log.error("Aggiornamento completo fallito: %s", e)
        finally:
            root.config(cursor="")
            btn.config(state="normal")
            dlg.protocol("WM_DELETE_WINDOW", dlg.destroy)
        dlg.wait_window()
        refresh()

    def update_bg():
        save_place()
        bg(lambda: WX.full_update(eff_place(), cur_prov()), f"Aggiornamento {eff_place()} / {prov_label()}")

    B = dict(style="Big.TButton")
    ttk.Button(wx, text="Aggiorna ora (attendi)", command=update_now, **B).grid(row=1, column=0, sticky="ew", padx=8, pady=8)
    ttk.Button(wx, text="Aggiorna in background", command=update_bg, **B).grid(row=1, column=1, sticky="ew", padx=8, pady=8)
    ttk.Button(wx, text="Scarica tutto LaMMA", command=lambda: bg(WX.lamma_sync_all, "Sync LaMMA"), **B).grid(row=1, column=2, sticky="ew", padx=8, pady=8)
    ttk.Button(wx, text="Scarica meteoAM Toscana", command=lambda: bg(WX.meteoam_sync, "Sync meteoAM"), **B).grid(row=1, column=3, sticky="ew", padx=8, pady=8)

    # ---------------- Impostazioni ----------------
    def open_settings():
        dlg = tk.Toplevel(root)
        dlg.title("Impostazioni")
        dlg.transient(root)
        dlg.resizable(False, False)
        dlg.grab_set()
        frm = ttk.Frame(dlg, padding=16)
        frm.pack(fill="both", expand=True)
        all_lbl = "Tutte le province"
        prov_v = tk.StringVar(value=prov_label())
        port_v = tk.StringVar(value=str(cfg.d["port"]))
        token_v = tk.StringVar(value=cfg.d.get("token", ""))
        auto_v = tk.BooleanVar(value=bool(cfg.d.get("autostart", True)))
        upd_v = tk.BooleanVar(value=bool(cfg.d.get("update_on_start", False)))
        rows = [("Provincia (stazioni CFR/SIR)", ttk.Combobox(frm, textvariable=prov_v, state="readonly", width=28,
                                                           values=[all_lbl] + [f"{k} — {v}" for k, v in PROVINCES.items()])),
                ("Porta server MCP", ttk.Entry(frm, textvariable=port_v, width=10)),
                ("Token Bearer (opzionale)", ttk.Entry(frm, textvariable=token_v, width=30, show="*"))]
        for r, (lbl, w) in enumerate(rows):
            ttk.Label(frm, text=lbl).grid(row=r, column=0, sticky="w", pady=6, padx=(0, 14))
            w.grid(row=r, column=1, sticky="w", pady=6)
        ttk.Checkbutton(frm, text="Avvia il server MCP all'apertura", variable=auto_v).grid(row=3, column=0, columnspan=2, sticky="w", pady=2)
        ttk.Checkbutton(frm, text="Esegui l'aggiornamento completo all'apertura", variable=upd_v).grid(row=4, column=0, columnspan=2, sticky="w", pady=2)
        win_w, win_h = tk.StringVar(value=str(cfg.d.get("win_w", 1500))), tk.StringVar(value=str(cfg.d.get("win_h", 965)))
        mode_lbl = ("Finestra intera (come il righello PowerToys)", "Solo area contenuto")
        mode_v = tk.StringVar(value=mode_lbl[0] if cfg.d.get("win_outer", True) else mode_lbl[1])
        sz = ttk.Frame(frm)
        sz.grid(row=5, column=0, columnspan=2, sticky="w", pady=(10, 2))
        ttk.Label(sz, text="Dimensione finestra (pixel fisici):").pack(side="left")
        ttk.Entry(sz, textvariable=win_w, width=6).pack(side="left", padx=(8, 2))
        ttk.Label(sz, text="×").pack(side="left")
        ttk.Entry(sz, textvariable=win_h, width=6).pack(side="left", padx=(2, 8))
        ttk.Combobox(sz, textvariable=mode_v, values=mode_lbl, state="readonly", width=40).pack(side="left")
        ttk.Label(frm, foreground="#666", justify="left",
                  text="La provincia è il filtro predefinito di province_stations / province_update\ne dell'aggiornamento. La località meteo vuota = capoluogo."
                  ).grid(row=6, column=0, columnspan=2, sticky="w", pady=(10, 2))

        def save():
            try:
                port = int(port_v.get())
                if not 1024 <= port <= 65535:
                    raise ValueError
            except ValueError:
                messagebox.showerror(APP, "La porta deve essere un numero tra 1024 e 65535", parent=dlg)
                return
            try:
                ww, hh = int(win_w.get()), int(win_h.get())
                if not (900 <= ww <= 7680 and 600 <= hh <= 4320):
                    raise ValueError
            except ValueError:
                messagebox.showerror(APP, "Dimensione finestra non valida (minimo 900×600 pixel)", parent=dlg)
                return
            cfg.d.update(win_w=ww, win_h=hh, win_outer=(mode_v.get() == mode_lbl[0]))
            sel = prov_v.get()
            prov = None if sel.startswith("Tutte") else sel.split(" ")[0]
            changed_prov = prov != cur_prov()
            net_changed = port != int(cfg.d["port"]) or token_v.get().strip() != cfg.d.get("token", "")
            cfg.d.update(province=prov or "", port=port, token=token_v.get().strip(),
                         autostart=bool(auto_v.get()), update_on_start=bool(upd_v.get()))
            if changed_prov:
                cfg.d["place"] = ""
                place_v.set("")
            cfg.save()
            WX.province = prov
            prov_txt.set(f"Provincia: {prov_label()}")
            log.info("Impostazioni salvate (provincia %s)", prov_label())
            dlg.destroy()
            root.minsize(1, 1)
            log.info("Finestra: %s", apply_window_size(root, ww, hh, cfg.d.get("win_outer", True)))
            if net_changed and server.running:
                server.stop()
                toggle()
        bb = ttk.Frame(frm)
        bb.grid(row=7, column=0, columnspan=2, sticky="e", pady=(14, 0))
        ttk.Button(bb, text="Annulla", command=dlg.destroy, style="Big.TButton").pack(side="right", padx=4)
        ttk.Button(bb, text="Salva", command=save, style="Big.TButton").pack(side="right", padx=4)
        dlg.geometry(f"+{root.winfo_rootx() + 160}+{root.winfo_rooty() + 120}")

    # ---------------- Log ----------------
    lf = ttk.LabelFrame(root, text="Log")
    lf.pack(fill="both", expand=True, padx=10, pady=(4, 10))
    txt = tk.Text(lf, height=8, state="disabled", wrap="word")
    txt.pack(fill="both", expand=True, padx=4, pady=4)

    def poll():
        try:
            while True:
                line = logq.get_nowait()
                txt.config(state="normal")
                txt.insert("end", line + "\n")
                txt.see("end")
                txt.config(state="disabled")
        except queue.Empty:
            pass
        root.after(250, poll)

    def closing():
        try:
            server.stop()
        finally:
            root.destroy()

    # ---------------- Menu ----------------
    menubar = tk.Menu(root, tearoff=0)
    m_file = tk.Menu(menubar, tearoff=0)
    m_file.add_command(label="Aggiungi file .fit…", command=add)
    m_file.add_command(label="Apri cartella dati", command=open_dir)
    m_file.add_separator()
    m_file.add_command(label="Esci", command=closing)
    menubar.add_cascade(label="File", menu=m_file)
    m_set = tk.Menu(menubar, tearoff=0)
    m_set.add_command(label="Impostazioni…", accelerator="Ctrl+,", command=open_settings)
    menubar.add_cascade(label="Impostazioni", menu=m_set)
    m_help = tk.Menu(menubar, tearoff=0)
    m_help.add_command(label="Copia configurazione Claude Desktop", command=copy_cfg)
    def about():
        o = _outer_size(root)
        messagebox.showinfo(APP, f"{APP} {VERSION}\nServer MCP locale: file FIT + meteo/stazioni Toscana.\nDati: {STORE.root}\n\n"
                                 f"Scala schermo: {round(sc * 100)}%\nFinestra intera: {o[0]} × {o[1]} px fisici\n"
                                 f"Area contenuto: {root.winfo_width()} × {root.winfo_height()} px")
    m_help.add_command(label="Informazioni", command=about)
    menubar.add_cascade(label="Aiuto", menu=m_help)
    root.config(menu=menubar)
    root.bind("<Control-comma>", lambda e: open_settings())

    inbox_cb_holder.append(lambda: root.after(0, refresh))
    root.protocol("WM_DELETE_WINDOW", closing)
    refresh()
    poll()
    log.info("Finestra: %s (dimensioni richieste %sx%s, %s)", apply_window_size(
        root, int(cfg.d.get("win_w", 1500)), int(cfg.d.get("win_h", 965)), bool(cfg.d.get("win_outer", True))),
        cfg.d.get("win_w", 1500), cfg.d.get("win_h", 965), "intera" if cfg.d.get("win_outer", True) else "contenuto")
    log.info("Dati in %s | cartella inbox: %s", STORE.root, STORE.root / "inbox")
    if cfg.d.get("autostart", True):
        root.after(300, toggle)
    if cfg.d.get("update_on_start"):
        root.after(900, update_now)
    root.mainloop()


# =============================================================================
# main
# =============================================================================
def setup_logging(root: Path, to_stderr: bool) -> None:
    log.setLevel(logging.INFO)
    (root / "logs").mkdir(parents=True, exist_ok=True)
    fh = logging.handlers.RotatingFileHandler(root / "logs" / "app.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(fh)
    if to_stderr and sys.stderr:
        sh = logging.StreamHandler(sys.stderr)       # mai stdout: in stdio e' il canale MCP
        sh.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
        log.addHandler(sh)


def main() -> int:
    global STORE, FIT, WX
    ap = argparse.ArgumentParser(description="Server MCP locale: file FIT + meteo Toscana")
    ap.add_argument("--headless", action="store_true", help="solo server HTTP, senza UI")
    ap.add_argument("--stdio", action="store_true", help="server MCP su stdio (Claude Desktop/Code)")
    ap.add_argument("--port", type=int, help=f"porta HTTP (default {DEFAULT_PORT})")
    ap.add_argument("--token", help="Bearer token richiesto dal server HTTP")
    ap.add_argument("--data", help="cartella dati (default %%LOCALAPPDATA%%\\FitWxMCP)")
    a = ap.parse_args()

    root = data_root(a.data)
    root.mkdir(parents=True, exist_ok=True)
    setup_logging(root, to_stderr=True)
    STORE = Store(root)
    FIT, WX = FitService(STORE), Weather(STORE)
    cfg = Config(root / "config.json")
    if a.port:
        cfg.d["port"] = a.port
    if a.token is not None:
        cfg.d["token"] = a.token

    try:
        WX.province = norm_province(cfg.d.get("province"))
    except ValueError:
        WX.province = "FI"
    holder: list = []
    watcher = InboxWatcher(FIT, on_change=lambda: [f() for f in holder])
    watcher.start()

    if a.stdio:
        srv, _ = build_mcp()
        srv.run(transport="stdio")
        return 0
    if a.headless:
        s = McpHttpServer(int(cfg.d["port"]), cfg.d.get("token", ""))
        s.start()
        print(f"Server MCP su {s.url}  (Ctrl+C per uscire)  dati: {root}", file=sys.stderr)
        try:
            while s.running:
                time.sleep(1)
        except KeyboardInterrupt:
            s.stop()
        return 0
    run_ui(cfg, holder)
    return 0


if __name__ == "__main__":
    sys.exit(main())
