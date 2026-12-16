# -*- coding: utf-8 -*-
"""
FitWx MCP per Vercel - logica condivisa: file FIT -> XML, fonti meteo Toscana, tool MCP, storage su Backblaze B2.
(Derivato dalla versione desktop; storage su Backblaze B2 via API S3.)
"""
import asyncio
import base64
import csv
import datetime as dt
import functools
import hashlib
import io
import json
import logging
import math
import os
import re
import tempfile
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

APP = "FitWxMCP-Vercel"
VERSION = "2.0.0"
DEFAULT_CHARS = 60_000          # dimensione pagina per le risposte lunghe
log = logging.getLogger("fitwx")

# =============================================================================
# Utilita'
# =============================================================================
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
# Persistenza su Backblaze B2 (bucket PRIVATO, API S3). In locale/test: cartella su disco.
# =============================================================================
class Blobs:
    """Interfaccia minima di object storage."""
    def put(self, path: str, data: bytes, content_type: str = "application/octet-stream") -> None: ...
    def get(self, path: str):                       # -> (bytes, last_modified_ts | None) | None
        ...
    def list(self, prefix: str) -> list[dict]: ...  # [{pathname,size,uploaded_at}]
    def delete(self, paths: "list[str]") -> None: ...


class StorageError(Exception):
    """Errore del backend di storage (rete, credenziali, bucket, integrita')."""


class B2Blobs(Blobs):
    """Backblaze B2 tramite API S3-compatible. Bucket PRIVATO; credenziali solo da variabili d'ambiente.

    Note di compatibilita' B2: checksum automatici di boto3>=1.36 disattivati (B2 li rifiuta) e nessun uso di
    delete_objects (richiede un checksum): si usano solo operazioni su singolo oggetto.
    Integrita': ogni oggetto porta nei metadati lo SHA-256 del contenuto, verificato a ogni lettura.
    """
    def __init__(self, endpoint: str, region: str, bucket: str, key_id: str, app_key: str):
        import boto3
        from botocore.config import Config
        from botocore import exceptions as bex
        self.bucket = bucket
        self._ClientError, self._BotoError = bex.ClientError, bex.BotoCoreError
        self.c = boto3.client(
            "s3", endpoint_url=endpoint, region_name=region, aws_access_key_id=key_id, aws_secret_access_key=app_key,
            config=Config(signature_version="s3v4", s3={"addressing_style": "path"}, connect_timeout=5, read_timeout=45,
                          retries={"max_attempts": 4, "mode": "standard"}, max_pool_connections=24,
                          request_checksum_calculation="when_required", response_checksum_validation="when_required"))

    def _err(self, op: str, key: str, e: Exception) -> "StorageError":
        if isinstance(e, self._ClientError):
            c = e.response.get("Error", {})
            return StorageError(f"B2 {op} '{key}': {c.get('Code')} - {c.get('Message')}")
        return StorageError(f"B2 {op} '{key}': {type(e).__name__}: {e}")

    def put(self, path, data, content_type="application/octet-stream"):
        try:
            self.c.put_object(Bucket=self.bucket, Key=path, Body=data, ContentType=content_type,
                              Metadata={"sha256": hashlib.sha256(data).hexdigest()})
        except (self._ClientError, self._BotoError) as e:
            raise self._err("put", path, e) from None

    def get(self, path):
        try:
            r = self.c.get_object(Bucket=self.bucket, Key=path)
            body = r["Body"].read()
        except self._ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404", "NotFound"):
                return None
            raise self._err("get", path, e) from None
        except self._BotoError as e:
            raise self._err("get", path, e) from None
        want = (r.get("Metadata") or {}).get("sha256")
        if want and hashlib.sha256(body).hexdigest() != want:
            raise StorageError(f"B2 get '{path}': SHA-256 non corrispondente (oggetto corrotto o modificato)")
        lm = r.get("LastModified")
        return body, (lm.timestamp() if lm else None)

    def list(self, prefix):
        out = []
        try:
            for pg in self.c.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=prefix):
                for o in pg.get("Contents", []):
                    out.append({"pathname": o["Key"], "size": o["Size"], "uploaded_at": o["LastModified"].timestamp()})
        except (self._ClientError, self._BotoError) as e:
            raise self._err("list", prefix, e) from None
        return out

    def delete(self, paths):
        """Elimina DAVVERO (tutte le versioni): senza VersionId B2 si limiterebbe a nascondere il file."""
        for key in paths:
            try:
                n = 0
                for pg in self.c.get_paginator("list_object_versions").paginate(Bucket=self.bucket, Prefix=key):
                    for v in list(pg.get("Versions", [])) + list(pg.get("DeleteMarkers", [])):
                        if v["Key"] == key:
                            kw = {} if v.get("VersionId") in (None, "null") else {"VersionId": v["VersionId"]}
                            self.c.delete_object(Bucket=self.bucket, Key=key, **kw)
                            n += 1
                if n == 0:
                    self.c.delete_object(Bucket=self.bucket, Key=key)
            except (self._ClientError, self._BotoError) as e:
                raise self._err("delete", key, e) from None

    def ping(self) -> None:
        try:
            self.c.list_objects_v2(Bucket=self.bucket, MaxKeys=1)
        except (self._ClientError, self._BotoError) as e:
            raise self._err("ping", self.bucket, e) from None


class DirBlobs(Blobs):
    """Sviluppo locale e test: stessa interfaccia su cartella. NON persistente su Vercel."""
    def __init__(self, root: str):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _p(self, path: str) -> Path:
        return self.root / path

    def put(self, path, data, content_type="application/octet-stream"):
        p = self._p(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    def get(self, path):
        p = self._p(path)
        return (p.read_bytes(), p.stat().st_mtime) if p.is_file() else None

    def list(self, prefix):
        out = []
        for p in self.root.rglob("*"):
            rel = p.relative_to(self.root).as_posix()
            if p.is_file() and rel.startswith(prefix):
                st = p.stat()
                out.append({"pathname": rel, "size": st.st_size, "uploaded_at": st.st_mtime})
        return out

    def delete(self, paths):
        for x in paths:
            self._p(x).unlink(missing_ok=True)


B2_VARS = ("B2_S3_ENDPOINT", "B2_REGION", "B2_BUCKET", "B2_KEY_ID", "B2_APPLICATION_KEY")


def b2_configured() -> bool:
    return all(os.environ.get(v) for v in B2_VARS)


def make_blobs() -> tuple[Blobs, str]:
    if b2_configured():
        return B2Blobs(os.environ["B2_S3_ENDPOINT"], os.environ["B2_REGION"], os.environ["B2_BUCKET"],
                       os.environ["B2_KEY_ID"], os.environ["B2_APPLICATION_KEY"]), "backblaze-b2"
    if os.environ.get("FWM_DATA"):
        return DirBlobs(os.environ["FWM_DATA"]), "cartella locale (solo sviluppo)"
    return DirBlobs(str(Path(tempfile.gettempdir()) / "fitwx-data")), "TEMPORANEO (/tmp): configura le variabili B2_*"


HISTORY_PREFIXES = ("province:", "lamma:bulletin", "cfr:home", "meteoam:", "avwx:", "sir:daily:")
CTYPES = {"xml": "application/xml", "json": "application/json", "csv": "text/csv", "html": "text/html",
          "txt": "text/plain", "pdf": "application/pdf"}


class Store:
    """Cache meteo + indice dei FIT + impostazioni, tutto su B2."""
    def __init__(self, blobs: Blobs, backend: str = ""):
        self.b, self.backend = blobs, backend
        self._settings: tuple[float, dict] | None = None

    # ---- cache meteo -------------------------------------------------------
    @staticmethod
    def _cname(key: str) -> str:
        n = urllib.parse.quote(key, safe="")
        return n if len(n) <= 180 else "h_" + hashlib.sha1(key.encode()).hexdigest() + "_" + n[:60]

    def cache_get(self, key: str) -> dict | None:
        path = f"cache/{self._cname(key)}"
        r = self.b.get(path)
        return None if r is None else {"content": r[0], "fetched_at": r[1] or 0.0, "path": path}

    def cache_save(self, key: str, source: str, content: bytes, ext: str, keep: int = 30) -> str:
        name = self._cname(key)
        path = f"cache/{name}"
        self.b.put(path, content, CTYPES.get(ext, "application/octet-stream"))
        if key.startswith(HISTORY_PREFIXES):
            ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S")
            self.b.put(f"cachehist/{name}/{ts}", content, CTYPES.get(ext, "application/octet-stream"))
            old = sorted(self.b.list(f"cachehist/{name}/"), key=lambda x: x["pathname"], reverse=True)[keep:]
            if old:
                self.b.delete([o["pathname"] for o in old])
        return path

    def cache_history(self, key: str) -> list[str]:
        name = self._cname(key)
        hist = sorted((x["pathname"] for x in self.b.list(f"cachehist/{name}/")), reverse=True)
        latest = [f"cache/{name}"] if self.b.get(f"cache/{name}") is not None else []
        return latest + hist

    def read(self, path: str) -> bytes:
        r = self.b.get(path)
        if r is None:
            raise KeyError(f"Oggetto non trovato: {path}")
        return r[0]

    def cache_last(self, prefix: str) -> float | None:
        items = self.b.list("cache/" + urllib.parse.quote(prefix, safe=""))
        return max((i["uploaded_at"] for i in items), default=None)

    def cache_list(self, source: str | None, limit: int) -> list[dict]:
        rows = []
        for i in self.b.list("cache/"):
            key = urllib.parse.unquote(i["pathname"][len("cache/"):])
            src = key.split(":")[0]
            if source and src != source:
                continue
            rows.append({"key": key, "source": src, "fetched_at": i["uploaded_at"], "size": i["size"], "path": i["pathname"]})
        return sorted(rows, key=lambda r: r["fetched_at"], reverse=True)[: int(limit)]

    # ---- indice FIT e impostazioni -----------------------------------------
    def json_get(self, path: str, default: Any) -> Any:
        r = self.b.get(path)
        return json.loads(r[0]) if r else default

    def json_put(self, path: str, obj: Any) -> None:
        self.b.put(path, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json")

    def settings(self, max_age: float = 15.0) -> dict:
        if self._settings and time.time() - self._settings[0] < max_age:
            return self._settings[1]
        s = {"province": "FI", "place": ""}
        s.update(self.json_get("meta/settings.json", {}))
        self._settings = (time.time(), s)
        return s

    def save_settings(self, new: dict) -> dict:
        s = {**self.settings(0), **new}
        self.json_put("meta/settings.json", s)
        self._settings = (time.time(), s)
        return s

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


class _RouteAcc:
    """Percorso compatto (inizio, fine, riquadro, <=8 punti con orario) per chiedere il meteo lungo il tragitto
    senza trasmettere la traccia GPS completa."""
    def __init__(self, stride: int = 10):
        self.stride, self.n, self.pts = stride, 0, []
        self.first = self.last = None
        self.bb = [90.0, 180.0, -90.0, -180.0]

    def add(self, lat, lon, ts) -> None:
        if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)) or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return
        p = (round(lat, 4), round(lon, 4), ts.isoformat() if hasattr(ts, "isoformat") else None)
        self.first = self.first or p
        self.last = p
        self.bb = [min(self.bb[0], lat), min(self.bb[1], lon), max(self.bb[2], lat), max(self.bb[3], lon)]
        if self.n % self.stride == 0:
            self.pts.append(p)
        self.n += 1

    def result(self, wp: int = 8) -> dict | None:
        if not self.n:
            return None
        pts = self.pts + ([self.last] if self.pts and self.pts[-1] != self.last else [])
        idx = sorted({round(i * (len(pts) - 1) / (wp - 1)) for i in range(wp)}) if len(pts) > wp else range(len(pts))
        f = lambda q: {"lat": q[0], "lon": q[1], "t": q[2]}
        return {"start": f(self.first), "end": f(self.last), "bbox": [round(x, 4) for x in self.bb],
                "waypoints": [f(pts[i]) for i in idx], "gps_points": self.n}


_REC_RE = re.compile(r'<message name="record"')
_F_RE = re.compile(r'<field name="(position_lat|position_long|timestamp)"[^>]*>([^<]*)</field>')


def route_from_xml(text: str) -> dict | None:
    """Ricostruisce il percorso compatto dall'XML gia' archiviato (per i file importati prima di questa funzione)."""
    acc = _RouteAcc()
    for line in text.splitlines():
        if not line.startswith('<message name="record"'):
            continue
        d = dict(_F_RE.findall(line))
        try:
            ts = dt.datetime.fromisoformat(d["timestamp"]) if "timestamp" in d else None
            acc.add(float(d["position_lat"]), float(d["position_long"]), ts)
        except (KeyError, ValueError):
            continue
    return acc.result()


def convert_fit_to_xml(src: Path, dst: Path, display_name: str, sha: str) -> dict:
    """Scrive un XML completo (una riga per messaggio) e ritorna il riepilogo."""
    counts: dict[str, int] = {}
    sess: dict[str, Any] = {}
    dur = dist = 0.0
    sessions = 0
    first_ts = last_ts = None
    dev: dict[str, Any] = {}
    rt = _RouteAcc()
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
                rt.add(vals.get("position_lat"), vals.get("position_long"), ts)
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
            "laps": counts.get("lap", 0), "sessions": sessions, "device": dev, "session": sess, "route": rt.result(),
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
    """File FIT su B2: fit/<stem>.fit, xml/<stem>.xml, tcx/<stem>.tcx + indice meta/fit-index.json."""
    _lock = threading.Lock()                      # serializza le modifiche all'indice dentro la stessa istanza

    def __init__(self, store: Store):
        self.s = store

    def _idx(self) -> dict:
        return self.s.json_get("meta/fit-index.json", {"next_id": 1, "files": []})

    def _commit(self, mutate) -> Any:
        """Read-modify-write dell'indice con verifica: rilegge e, se la modifica e' stata persa da una scrittura
        concorrente (altra istanza), ripete (max 4 tentativi). mutate(idx) -> (esito, predicato_di_verifica)."""
        for attempt in range(4):
            with self._lock:
                idx = self._idx()
                outcome, check = mutate(idx)
                self.s.json_put("meta/fit-index.json", idx)
                if check(self._idx()):
                    return outcome
            time.sleep(0.2 * (attempt + 1))
        raise StorageError("Indice FIT non aggiornato per scritture concorrenti: riprova")

    def import_bytes(self, data: bytes, name: str) -> dict:
        check_fit_header(data)
        sha = hashlib.sha256(data).hexdigest()
        for f in self._idx()["files"]:
            if f["sha256"] == sha:
                return {"duplicate": True, "id": f["id"], "name": f["name"]}
        stem = f"{sha[:12]}_{safe_name(Path(name).stem)}"
        with tempfile.TemporaryDirectory() as td:
            fit_p, xml_p = Path(td) / f"{stem}.fit", Path(td) / f"{stem}.xml"
            fit_p.write_bytes(data)
            sm = convert_fit_to_xml(fit_p, xml_p, name, sha)
            xml_bytes = xml_p.read_bytes()
        self.s.b.put(f"fit/{stem}.fit", data)
        self.s.b.put(f"xml/{stem}.xml", xml_bytes, "application/xml")

        def add(idx):
            dup = next((f for f in idx["files"] if f["sha256"] == sha), None)
            if dup:                                              # importato nel frattempo da un'altra richiesta
                return ({"duplicate": True, "id": dup["id"], "name": dup["name"]}, lambda i: True)
            fid = idx["next_id"]
            idx["files"].append({"id": fid, "sha256": sha, "name": name, "size": len(data), "imported_at": now_iso(),
                                 "sport": sm["sport"], "sub_sport": sm["sub_sport"], "start_time": sm["start_time"],
                                 "duration_s": sm["duration_s"], "distance_m": sm["distance_m"], "records": sm["records"],
                                 "stem": stem, "summary": sm})
            idx["next_id"] = fid + 1
            return ({"duplicate": False, "id": fid}, lambda i: any(f["sha256"] == sha for f in i["files"]))
        res = self._commit(add)
        if res["duplicate"]:
            return res
        log.info("FIT importato: id=%s %s (%s record)", res["id"], name, sm["records"])
        return {"duplicate": False, "id": res["id"], "name": name, "xml_bytes": len(xml_bytes),
                **{k: sm[k] for k in ("sport", "start_time", "duration_s", "distance_m", "records")}}

    def row(self, fid: int) -> dict:
        for f in self._idx()["files"]:
            if f["id"] == int(fid):
                return f
        raise KeyError(f"Nessun file FIT con id={fid}")

    def list(self, limit: int = 50, sport: str | None = None, since: str | None = None, until: str | None = None) -> list[dict]:
        """Attivita' archiviate (piu' recenti prima). since/until: date ISO (AAAA-MM-GG) sull'inizio dell'attivita', estremi inclusi."""
        keys = ("id", "name", "sport", "sub_sport", "start_time", "duration_s", "distance_m", "records", "imported_at", "size")

        def day(x: str | None) -> dt.date | None:
            try:
                return dt.date.fromisoformat((x or "")[:10])
            except ValueError:
                return None
        d0, d1 = (day(since), day(until)) if (since or until) else (None, None)
        if (since and d0 is None) or (until and d1 is None):
            raise ValueError("since/until devono essere date ISO (AAAA-MM-GG)")
        rows = [f for f in self._idx()["files"] if not sport or (f.get("sport") or "").lower() == sport.lower()]
        if d0 or d1:
            rows = [f for f in rows if (d := day(f.get("start_time"))) and (not d0 or d >= d0) and (not d1 or d <= d1)]
        rows.sort(key=lambda f: f.get("start_time") or f["imported_at"], reverse=True)
        return [{k: f.get(k) for k in keys} for f in rows[: int(limit)]]

    def summary(self, fid: int) -> dict:
        r = self.row(fid)
        sm = dict(r["summary"])
        if "route" not in sm:                                       # file importato prima: ricostruisce e salva (una sola volta)
            try:
                sm["route"] = route_from_xml(decode_bytes(self.s.read(f"xml/{r['stem']}.xml")))
                stem = r["stem"]

                def upd(idx):
                    for f in idx["files"]:
                        if f["stem"] == stem:
                            f["summary"] = {**f["summary"], "route": sm["route"]}
                    return (None, lambda i: True)
                self._commit(upd)
            except Exception as e:                                  # il riepilogo resta valido anche senza percorso
                log.warning("Percorso non ricostruibile per FIT %s: %s", fid, e)
                sm["route"] = None
        return {"id": r["id"], "name": r["name"], "imported_at": r["imported_at"], **sm}

    def xml_text(self, fid: int, message: str | None = None, every_n: int = 1) -> str:
        text = decode_bytes(self.s.read(f"xml/{self.row(fid)['stem']}.xml"))
        if not message and every_n <= 1:
            return text
        pref = f'<message name="{_esc(message)}"' if message else "<message "
        n, out, i = max(1, int(every_n)), [], 0
        for line in text.splitlines(keepends=True):
            if line.startswith(pref):
                if i % n == 0:
                    out.append(line)
                i += 1
        return "".join(out)

    def tcx(self, fid: int) -> tuple[str, str]:
        stem = self.row(fid)["stem"]
        path = f"tcx/{stem}.tcx"
        r = self.s.b.get(path)
        if r is None:
            with tempfile.TemporaryDirectory() as td:
                fit_p, out = Path(td) / "a.fit", Path(td) / "a.tcx"
                fit_p.write_bytes(self.s.read(f"fit/{stem}.fit"))
                convert_fit_to_tcx(fit_p, out)
                data = out.read_bytes()
            self.s.b.put(path, data, "application/xml")
        else:
            data = r[0]
        return path, data.decode("utf-8")

    def fit_bytes(self, fid: int) -> tuple[str, bytes]:
        r = self.row(fid)
        return r["name"], self.s.read(f"fit/{r['stem']}.fit")

    def delete(self, fid: int) -> dict:
        r = self.row(fid)
        def rm(idx):
            idx["files"] = [f for f in idx["files"] if f["id"] != int(fid)]
            return (None, lambda i: all(f["id"] != int(fid) for f in i["files"]))
        self._commit(rm)
        self.s.b.delete([f"fit/{r['stem']}.fit", f"xml/{r['stem']}.xml", f"tcx/{r['stem']}.tcx"])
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
    path: str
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
        row = self.s.cache_get(key)
        if row and not force and time.time() - row["fetched_at"] < ttl:
            return Fetched(row["content"], True, False, row["fetched_at"], row["path"])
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
                return Fetched(row["content"], True, True, row["fetched_at"], row["path"], str(e))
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
                "stored_in": "blob:cache/lamma%3Aforecast%3A*"}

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
        # Primo risultato del geocoder (ordinato per rilevanza), valido per tutta Italia, senza preferenze regionali fisse.
        # Gli omonimi esatti sono segnalati ('ambiguous') con i candidati, cosi' l'assistente puo' disambiguare o usare lat/lon.
        exact = [r for r in res if slugify(r.get("name") or "") == s]
        best = res[0]
        cands = [{"name": r.get("name"), "region": r.get("admin1"), "province_raw": r.get("admin2"),
                  "lat": r.get("latitude"), "lon": r.get("longitude")} for r in res[:5]]
        return {"name": best["name"], "admin1": best.get("admin1"), "admin2": best.get("admin2"), "lat": best["latitude"],
                "lon": best["longitude"], "elevation": best.get("elevation"), "source": "open-meteo-geocoding",
                "ambiguous": len(exact) > 1, "candidates": cands}

    def _meteoam_raw(self, place, lat, lon, preset: str, force: bool = False):
        if not re.fullmatch(r"preset\d{1,2}", preset):
            raise ValueError("preset deve essere preset1 (atmosfera) o preset2 (marino)")
        if lat is None or lon is None:
            if not place:
                raise ValueError("Indica place oppure lat+lon")
            g = self.geocode(place)
            lat, lon = g["lat"], g["lon"]
        else:
            g = {"name": place or f"{lat},{lon}", "lat": lat, "lon": lon}
        if not (-90 <= float(lat) <= 90 and -180 <= float(lon) <= 180):
            raise ValueError("Coordinate fuori intervallo")
        url = f"{METEOAM}/{preset}/{float(lat):.5f},{float(lon):.5f}"
        key = f"meteoam:{preset}:{float(lat):.3f},{float(lon):.3f}"
        f = self.fetch(url, source="meteoam", key=key, ttl=1 * H, ext="json", compact_json=True, force=force,
                       headers={"Accept": "application/json", "Origin": "https://www.meteoam.it",
                                "Referer": "https://www.meteoam.it/"})
        return f, g, url, key

    def meteoam_forecast(self, place: str | None = None, lat: float | None = None, lon: float | None = None,
                         preset: str = "preset1", offset: int = 0, max_chars: int = DEFAULT_CHARS,
                         force: bool = False) -> dict:
        """JSON GREZZO di meteoAM (molto voluminoso). Per l'uso normale preferire forecast_compact."""
        f, g, url, key = self._meteoam_raw(place, lat, lon, preset, force)
        return self._paged(f, {"source": "meteoAM", "preset": preset, "location": g, "url": url, "format": "json"},
                           key, offset, max_chars)

    def forecast_compact(self, place: str | None = None, lat: float | None = None, lon: float | None = None,
                         hours: int = 48, from_time: str | None = None, to_time: str | None = None,
                         include_marine: bool = False, refresh: bool = False) -> dict:
        """Previsione meteoAM normalizzata e sintetica (oraria + giornaliera) per qualunque localita' italiana."""
        f, g, url, key = self._meteoam_raw(place, lat, lon, "preset1", refresh)
        out = meteoam_compact(json.loads(f.text), hours, from_time, to_time)
        out.update({"location": {**{k: g.get(k) for k in ("name", "lat", "lon", "elevation")}, "timezone": out.pop("timezone")},
                    **{k: v for k, v in f.meta().items() if k != "saved_as"}, "source_url": url})
        if g.get("ambiguous"):
            out["location"]["ambiguous"] = True
            out["location"]["candidates"] = g.get("candidates")
        if include_marine:
            try:
                f2, _, _, _ = self._meteoam_raw(place, g.get("lat"), g.get("lon"), "preset2", refresh)
                out["marine"] = meteoam_marine(json.loads(f2.text), out["from_utc"], out["to_utc"])
            except Exception as e:
                out["marine"] = {"available": False, "reason": f"{type(e).__name__}: {str(e)[:120]}"}
        return out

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
                "errors": errors[:15], "stored_in": "blob:cache/meteoam%3A*"}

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

    def registry_province(self, prov: str, force: bool = False) -> list[dict]:
        """Stazioni dell'anagrafica SIR attribuite alla provincia (nome con '(XX)' o campo provincia)."""
        pat = re.compile(r"\(%s\)" % re.escape(prov))
        out = []
        for i in self._sir_items(force):
            if not isinstance(i, dict):
                continue
            if any(isinstance(v, str) and pat.search(v) for v in i.values()) or \
                    any(str(k).lower() in ("provincia", "prov", "province") and str(v).strip().upper() == prov for k, v in i.items()):
                out.append(i)
        return out

    @staticmethod
    def _json_tables(text: str) -> list[dict]:
        try:
            j = json.loads(text)
        except ValueError:
            return []
        if isinstance(j, dict):
            j = next((v for v in j.values() if isinstance(v, list) and v), [])
        if not isinstance(j, list) or not j:
            return []
        if all(isinstance(r, dict) for r in j):
            hdr = list(dict.fromkeys(k for r in j for k in r))
            return [{"header": hdr, "rows": [["" if r.get(k) is None else str(r.get(k)) for k in hdr] for r in j]}]
        if all(isinstance(r, list) for r in j):
            return [{"header": [f"col{i + 1}" for i in range(max(map(len, j)))],
                     "rows": [["" if c is None else str(c) for c in r] for r in j]}]
        return []

    def _cfr_discover(self, canon: str, html: str, force: bool) -> tuple[list[dict], list[dict]]:
        """La pagina CFR non contiene la tabella nell'HTML statico (probabile caricamento via JavaScript): cerca nella
        pagina gli URL dello stesso sito che potrebbero fornire i dati e li prova. Ritorna (tabelle, tentativi)."""
        cands: list[str] = []
        for m in re.finditer(r"""["']([^"'\s<>]{3,220})["']""", html):
            u = m.group(1)
            if u.startswith(("#", "mailto:", "javascript:", "data:")) or not re.search(r"\.(php|json|html?)(\?|$)|/api/|ajax", u, re.I):
                continue
            if re.search(r"\.(js|css|png|jpe?g|gif|svg|ico|woff2?)(\?|$)", u, re.I):
                continue
            full = urllib.parse.urljoin(canon, u).split("#")[0]
            if (urllib.parse.urlparse(full).hostname or "").endswith("cfr.toscana.it") and full != canon and full not in cands:
                cands.append(full)
        tries, found = [], []
        for u in cands[:6]:
            try:
                f = self.fetch(u, source="cfr", key=f"cfr:disc:{u}", ttl=10 * M, ext="html", force=force)
            except Exception as e:
                tries.append({"url": u, "result": f"{type(e).__name__}"})
                continue
            tbs = parse_tables(f.text) or self._json_tables(f.text)
            n = sum(len(t["rows"]) for t in tbs)
            tries.append({"url": u, "chars": len(f.content), "rows": n})
            if n:
                found = tbs
                break
        return found, tries

    def province_stations(self, province: str | None = None, kinds: list[str] | None = None, force: bool = False,
                          include_registry: bool = False, offset: int = 0, max_chars: int = DEFAULT_CHARS) -> dict:
        """Ultimi dati delle stazioni della provincia (idro, termo, pluvio, anemo, igro...) dalle pagine del CFR (rete SIR).
        Distingue: acquisizione riuscita (nessun errore tecnico) da dati disponibili (righe con valori). Se il CFR non
        espone dati, restituisce status='empty', diagnostica e l'anagrafica SIR della provincia (senza valori)."""
        prov = norm_province(self.province if province is None else province)
        discover = not kinds
        queue = [f"{CFR_STATIONS}?type={k}" for k in (kinds or CFR_TYPES_DEFAULT)]
        seen: set[str] = set()
        pages: list[dict] = []
        errors: dict[str, str] = {}
        diagnostics: list[dict] = []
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
            tbs = parse_tables(html)
            if not any(t["rows"] for t in tbs):
                tbs, tries = self._cfr_discover(canon, html, force)
                diagnostics.append({"url": canon, "html_chars": len(html), "visible_text": text[:200],
                                    "scripts": re.findall(r"<script[^>]+src=[\"']([^\"']+)", html)[:8], "endpoints_tried": tries,
                                    "found_rows": sum(len(t["rows"]) for t in tbs)})
            pages.append({"url": canon, "kind": kind, "title": re.sub(r"\s+", " ", title.group(1)).strip() if title else "",
                          "reference": ref, "stale": f.stale, "tables": tbs})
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
        live_rows = sum(len(t["rows"]) for t in out_tables)
        status = "ok" if live_rows else "empty"
        reg: list[dict] = []
        reg_err = None
        if prov and (include_registry or not live_rows):
            try:
                reg = self.registry_province(prov, force)
            except Exception as e:
                reg_err = f"{type(e).__name__}: {str(e)[:150]}"
        full: dict[str, Any] = {"province": prov or "tutte", "generated": now_iso(), "status": status, "stations_distinct": len(codes),
                                "live_rows": live_rows, "source": "CFR Toscana - rete SIR, dati in tempo reale NON validati",
                                "tables": out_tables, "errors": errors, "diagnostics": diagnostics}
        if reg or reg_err:
            full["sir_registry_province"] = {"count": len(reg), "note": "anagrafica SIR: elenco stazioni SENZA valori misurati",
                                             "stations": reg[:400], "error": reg_err}
        if include_registry and codes:
            try:
                full["sir_registry"] = [i for i in self._sir_items(force)
                                        if codes & set(re.findall(r"TOS\d{8}", json.dumps(i, ensure_ascii=False)))][:600]
            except Exception as e:
                full["sir_registry_error"] = f"{type(e).__name__}: {e}"
        text = json.dumps(full, ensure_ascii=False, separators=(",", ":"))
        key = f"province:{prov or 'ALL'}"
        path = self.s.cache_save(key, "province", text.encode("utf-8"), "json")
        meta = {"province": prov or "tutte", "status": status, "data_available": bool(live_rows), "live_rows": live_rows,
                "stations_distinct": len(codes), "registry_stations": len(reg), "saved_as": str(path),
                "tables": [{"kind": t["kind"], "rows": len(t["rows"]), "reference": t["reference"], "filter": t["filter"]}
                           for t in out_tables], "errors": errors, "format": "json"}
        if not live_rows:
            meta["warning"] = ("Acquisizione eseguita senza errori tecnici, ma il CFR non ha restituito righe di dati per "
                               f"{prov or 'la Toscana'}. Vedi 'diagnostics' nel contenuto; l'anagrafica SIR elenca le stazioni senza valori.")
        return page(meta, text, key, offset, max_chars)

    @staticmethod
    def _step_status(r: Any) -> tuple[str, str]:
        """(status, dettaglio): 'ok' = dati presenti, 'empty' = acquisizione riuscita ma senza dati, errori via eccezione."""
        if isinstance(r, dict) and "live_rows" in r:
            tb = ", ".join(f'{t["kind"]}:{t["rows"]}' for t in r["tables"])
            if r["data_available"]:
                return "ok", f'{r["stations_distinct"]} stazioni con dati; {tb}' + (f' (errori su {len(r["errors"])} pagine)' if r["errors"] else "")
            return "empty", (f'0 stazioni con dati live; {r["registry_stations"]} stazioni in anagrafica SIR per {r["province"]}'
                             + (f'; pagine con errore: {len(r["errors"])}' if r["errors"] else ""))
        if isinstance(r, list):
            return ("ok", f"{len(r)} stazioni in anagrafica") if r else ("empty", "anagrafica SIR vuota")
        if isinstance(r, dict):
            if r.get("stale"):
                return "ok", "copia salvata (fonte offline)"
            if isinstance(r.get("reports"), list) and not r["reports"]:
                return "empty", "nessun METAR/TAF nel periodo richiesto"
            if r.get("content") == "" or r.get("total_chars") == 0 or (isinstance(r.get("text"), str) and not r["text"].strip()):
                return "empty", "risposta vuota"
        return "ok", "aggiornato"

    def full_update(self, place: str | None = None, province: str | None = None, progress=None) -> dict:
        """Aggiornamento SINCRONO di tutto (forza la rilettura). progress(i, n, etichetta, stato, dettaglio).
        Stato per passaggio: ok (dati), empty (acquisizione riuscita ma nessun dato), error (errore tecnico)."""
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
                st, det = self._step_status(fn())
            except Exception as e:
                st, det = "error", f"{type(e).__name__}: {str(e)[:160]}"
            res.append({"step": label, "status": st, "ok": st != "error", "detail": det})
            if progress:
                progress(i, len(steps), label, {"ok": "OK", "empty": "VUOTO", "error": "ERRORE"}[st], det)
        n = lambda x: sum(r["status"] == x for r in res)
        return {"province": prov or "tutte", "place": place, "ok": n("ok"), "empty": n("empty"), "errors": n("error"),
                "total": len(res), "seconds": round(time.time() - t0, 1), "steps": res}

    # ---- Catalogo fonti e scarico guidato dagli agenti ------------------------------
    def _last_fetch(self, prefix: str) -> str | None:
        t = self.s.cache_last(prefix)
        return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if t else None

    def resolve_location(self, place: str) -> dict:
        slug = slugify(place)
        out: dict[str, Any] = {"query": place, "slug": slug}
        try:
            g = self.geocode(place)
            out["coordinates"] = {"lat": g["lat"], "lon": g["lon"], "name": g.get("name"), "region": g.get("admin1"),
                                  "province_raw": g.get("admin2"), "elevation": g.get("elevation"), "via": g.get("source"),
                                  "ambiguous": g.get("ambiguous", False), "candidates": g.get("candidates")}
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
        return page({"saved_as": str(p), "snapshots_available": len(hist)}, decode_bytes(self.s.read(p)),
                    key, offset, max_chars)

    def cache_list(self, source: str | None = None, limit: int = 100) -> list[dict]:
        rows = self.s.cache_list(source, limit)
        for r in rows:
            r["fetched_at"] = dt.datetime.fromtimestamp(r["fetched_at"], dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return rows


METEOAM_ICONS = {
    "01": "Sereno", "31": "Sereno (notte)", "02": "Parzialmente velato", "32": "Parzialmente velato (notte)",
    "03": "Velato", "33": "Velato (notte)", "04": "Poco nuvoloso", "34": "Poco nuvoloso (notte)",
    "05": "Molto nuvoloso", "35": "Molto nuvoloso (notte)", "06": "Coperto", "07": "Coperto", "08": "Pioggia debole",
    "09": "Pioggia forte", "10": "Temporale", "11": "Pioggia e neve", "12": "Pioggia congelantesi", "13": "Foschia",
    "36": "Foschia (notte)", "14": "Nebbia", "15": "Grandine", "16": "Neve", "17": "Tromba d'aria o marina",
    "18": "Fumo", "19": "Tempesta di sabbia"}
METEOAM_PRECIP = {"08", "09", "10", "11", "12", "15", "16"}


def _num(v: Any) -> float | None:
    """Valore numerico oppure None. Mai zero per i dati mancanti (null, '', '-', booleani, non finiti)."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v) if math.isfinite(v) else None
    if isinstance(v, str):
        t = v.strip().replace(",", ".")
        if t in ("", "-"):
            return None
        try:
            x = float(t)
            return x if math.isfinite(x) else None
        except ValueError:
            return None
    return None


def _r(x: float | None, nd: int = 1):
    return None if x is None else (int(x) if nd == 0 else round(x, nd))


def _parse_utc(t: str) -> dt.datetime | None:
    try:
        d = dt.datetime.fromisoformat(str(t).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def _tz(name: str | None):
    from zoneinfo import ZoneInfo
    for n in (name, "Europe/Rome"):
        try:
            if n:
                return ZoneInfo(n)
        except Exception:
            continue
    return dt.timezone.utc


class _Series:
    """Accesso ai valori del meteogramma: datasets["0"][indice_parametro][indice_tempo] (schema ricostruito dal client pubblico)."""
    def __init__(self, raw: dict):
        self.ts = raw.get("timeseries") or []
        self.params = list(raw.get("paramlist") or [])
        ds = raw.get("datasets") or {}
        self.ds = ds.get("0") if isinstance(ds, dict) and "0" in ds else (next(iter(ds.values()), {}) if isinstance(ds, dict) else {})
        self.extra = raw.get("extrainfo") or {}

    def v(self, name: str, i: int):
        if name not in self.params or not isinstance(self.ds, dict):
            return None
        return (self.ds.get(str(self.params.index(name))) or {}).get(str(i))


def _window(times: list[dt.datetime], tz, hours: int, from_time: str | None, to_time: str | None):
    def p(x):
        d = _parse_utc(x) if x and ("+" in x[10:] or x.endswith("Z")) else None
        if d is None and x:
            try:
                d = dt.datetime.fromisoformat(x).replace(tzinfo=tz)
            except ValueError:
                raise ValueError(f"Data/ora non valida: {x!r} (usa ISO 8601, es. 2026-12-14T08:00)")
        return d.astimezone(dt.timezone.utc) if d else None
    start = p(from_time) or (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1.5))
    end = p(to_time) or (start + dt.timedelta(hours=max(1, min(int(hours), 240))))
    return start, end


def meteoam_compact(raw: dict, hours: int = 48, from_time: str | None = None, to_time: str | None = None) -> dict:
    sr = _Series(raw)
    tzname = (sr.extra.get("timezone") if isinstance(sr.extra, dict) else None)
    tz = _tz(tzname)
    times = [_parse_utc(t) for t in sr.ts]
    if not sr.ts or not any(times):
        return {"available": False, "reason": "meteoAM non ha restituito una serie temporale per queste coordinate",
                "timezone": str(tz), "from_utc": None, "to_utc": None}
    start, end = _window(times, tz, hours, from_time, to_time)
    cols = ["local", "temp_c", "rh_pct", "pmsl_hpa", "rain_prob_pct", "wind_kmh", "wind_dir", "condition"]
    rows, byday = [], {}
    for i, t in enumerate(times):
        if t is None or not (start <= t <= end):
            continue
        temp, rh, pm, pop = _num(sr.v("2t", i)), _num(sr.v("r", i)), _num(sr.v("pmsl", i)), _num(sr.v("tpp", i))
        wk = _num(sr.v("wkmh", i))
        if wk is None and (kn := _num(sr.v("wspd", i))) is not None:
            wk = kn * 1.852                                         # nodi -> km/h
        wd = sr.v("wcar", i)
        wd = wd.strip() if isinstance(wd, str) and wd.strip() not in ("", "-") else (_r(_num(sr.v("wdir", i)), 0))
        ic = sr.v("icon", i)
        icn = _num(ic)
        code = str(int(icn)).zfill(2) if icn is not None else (str(ic).zfill(2) if isinstance(ic, str) and ic.strip() else None)
        cond = METEOAM_ICONS.get(code) if code else None
        if code and not cond:
            cond = f"codice {code}"
        lt = t.astimezone(tz)
        rows.append([lt.strftime("%Y-%m-%d %H:%M"), _r(temp), _r(rh, 0), _r(pm), _r(pop, 0), _r(wk), wd, cond])
        d = byday.setdefault(lt.strftime("%Y-%m-%d"), {"t": [], "pop": [], "w": [], "c": {}, "precip": 0, "n": 0, "first": lt, "last": lt})
        d["n"] += 1
        d["last"] = lt
        for key, val in (("t", temp), ("pop", pop), ("w", wk)):
            if val is not None:
                d[key].append(val)
        if cond:
            d["c"][cond] = d["c"].get(cond, 0) + 1
        if code in METEOAM_PRECIP:
            d["precip"] += 1
    daily = []
    for day, d in byday.items():
        daily.append({"date": day, "temp_min_c": _r(min(d["t"])) if d["t"] else None, "temp_max_c": _r(max(d["t"])) if d["t"] else None,
                      "rain_prob_max_pct": _r(max(d["pop"]), 0) if d["pop"] else None,
                      "wind_max_kmh": _r(max(d["w"])) if d["w"] else None, "wind_avg_kmh": _r(sum(d["w"]) / len(d["w"])) if d["w"] else None,
                      "conditions": [c for c, _ in sorted(d["c"].items(), key=lambda kv: -kv[1])[:3]],
                      "precip_samples": d["precip"], "samples": d["n"], "from": d["first"].strftime("%H:%M"),
                      "to": d["last"].strftime("%H:%M"), "partial": d["n"] < 8})
    models = sr.extra.get("models") if isinstance(sr.extra, dict) else None
    return {
        "available": bool(rows), "kind": "previsione (output di modello, non osservazione)", "validated": False,
        "provider": "meteoAM - Aeronautica Militare", "timezone": str(tz), "from_utc": start.strftime("%Y-%m-%dT%H:%MZ"),
        "to_utc": end.strftime("%Y-%m-%dT%H:%MZ"), "samples": len(rows), "model": models if models and len(json.dumps(models)) < 400 else None,
        "units": {"temp_c": "°C", "rh_pct": "%", "pmsl_hpa": "hPa", "rain_prob_pct": "% (probabilità, NON mm)", "wind_kmh": "km/h (medio, non raffica)"},
        "daily": daily, "hourly": {"columns": cols, "rows": rows},
        "notes": ["Passo orario che poi diventa di 3 ore: non assumere un campione ogni ora.",
                  "Valori null = dato non fornito (non zero).",
                  "Il servizio NON fornisce raffiche, millimetri di pioggia, temperatura percepita né copertura nuvolosa in %: "
                  "la condizione deriva dal codice icona.",
                  "rain_prob_pct: il periodo a cui si riferisce non è specificato dal servizio."]}


def meteoam_marine(raw: dict, from_utc: str | None, to_utc: str | None) -> dict:
    sr = _Series(raw)
    if not sr.ts:
        return {"available": False, "reason": "nessun dato marino per queste coordinate (punto a terra o non coperto): "
                                              "dato non disponibile, NON mare calmo"}
    a, b = _parse_utc(from_utc or ""), _parse_utc(to_utc or "")
    rows = []
    for i, t in enumerate(sr.ts):
        d = _parse_utc(t)
        if d and (not a or d >= a) and (not b or d <= b):
            rows.append([d.strftime("%Y-%m-%dT%H:%MZ"), _r(_num(sr.v("swh", i)), 2), _r(_num(sr.v("mwp", i))),
                         sr.v("mcar", i) or _r(_num(sr.v("mwd", i)), 0), _r(_num(sr.v("wbeauf", i)), 0)])
    return {"available": bool(rows), "columns": ["utc", "wave_height_m", "wave_period_s", "wave_dir", "beaufort"], "rows": rows}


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


def init(store: Store) -> None:
    """Collega i singleton globali usati dai tool (una volta per istanza della funzione)."""
    global STORE, FIT, WX
    STORE, FIT, WX = store, FitService(store), Weather(store)
    apply_settings()


def apply_settings() -> None:
    try:
        WX.province = norm_province(STORE.settings().get("province"))
    except Exception:
        WX.province = "FI"

INSTRUCTIONS = (
    "Server REMOTO (Vercel + Backblaze B2): (1) file .fit di allenamento caricati dal sito, convertiti in XML completo + riepiloghi + TCX; "
    "(2) meteo Toscana: previsioni LaMMA (xml), meteoAM (json orario), stazioni LaMMA/SIR, bollettini CFR, "
    "METAR/TAF. ATTIVITA': usa SEMPRE fit_list/fit_summary prima di chiedere un nuovo FIT (sono gia' archiviati). METEO COMPATTO: weather_forecast (qualunque localita' italiana). FLUSSO CONSIGLIATO per altri dati: sources_catalog -> resolve_location -> download_location_data(sources=[...]) "
    "per scegliere quali dati scaricare da quali portali. Le risposte lunghe sono paginate: usa next_offset (o weather_snapshot_get) per proseguire. "
    "Tutti i dati letti vengono salvati su Backblaze B2 e riusati se la fonte e' offline (campo 'stale'). "
    "I file FIT si caricano dal sito web (non esiste un percorso locale).")


def t_fit_import_base64(filename: str, data_base64: str) -> dict:
    """Import a .fit file sent as base64 (max ~3 MB; larger files: upload them from the website)."""
    return FIT.import_bytes(base64.b64decode(data_base64), filename)


def t_fit_list(limit: int = 50, sport: str | None = None, since: str | None = None, until: str | None = None) -> dict:
    """List already-archived activities (newest first) - use this BEFORE asking the user to upload a FIT again.
    Optional filters: sport (running, cycling...), since/until = ISO dates YYYY-MM-DD on the activity start (inclusive)."""
    return {"files": FIT.list(limit, sport, since, until)}


def t_fit_summary(fit_id: int) -> dict:
    """Compact summary of an archived activity: sport, start (UTC), duration, distance, speed, HR, cadence, ascent, device and
    'route' (start/end, bounding box, <=8 timestamped waypoints) for weather along the route. Cheap: prefer it to fit_get_xml."""
    return FIT.summary(fit_id)


def t_fit_get_xml(fit_id: int, message: str | None = None, every_n: int = 1,
                  offset: int = 0, max_chars: int = DEFAULT_CHARS) -> dict:
    """Get the FIT file as XML (one <message name=...> per line). Filter with message='record'|'lap'|'session'|'event'...;
    every_n thins the lines (e.g. 10 = every 10th record). Paginated via offset/next_offset."""
    txt = FIT.xml_text(fit_id, message, every_n)
    return page({"fit_id": fit_id, "message": message, "every_n": every_n, "format": "xml"}, txt, f"fit:{fit_id}", offset, max_chars)


def t_fit_export_tcx(fit_id: int, offset: int = 0, max_chars: int = DEFAULT_CHARS) -> dict:
    """Convert the activity to TCX (Garmin Training Center), save it on disk and return its text (paginated)."""
    path, text = FIT.tcx(fit_id)
    return page({"fit_id": fit_id, "saved_as": path, "format": "tcx"}, text, f"tcx:{fit_id}", offset, max_chars)


def t_fit_delete(fit_id: int) -> dict:
    """Delete an imported FIT file with its XML/TCX."""
    return FIT.delete(fit_id)


def t_storage_info() -> dict:
    """Storage backend, how much is stored, and where to upload FIT files (the website)."""
    host = os.environ.get("VERCEL_PROJECT_PRODUCTION_URL") or os.environ.get("VERCEL_URL") or ""
    ping = getattr(STORE.b, "ping", None)
    try:
        if ping:
            ping()
        storage_ok, storage_err = True, None
    except Exception as e:
        storage_ok, storage_err = False, str(e)[:200]
    return {"backend": STORE.backend, "storage_ok": storage_ok, "storage_error": storage_err, "fit_files": len(FIT.list(100000)), "weather_snapshots": len(WX.cache_list(None, 100000)),
            "upload_fit_at": f"https://{host}/" if host else "il sito web del progetto", "version": VERSION,
            "settings": STORE.settings(0)}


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


def t_weather_forecast(place: str | None = None, lat: float | None = None, lon: float | None = None, hours: int = 48,
                       from_time: str | None = None, to_time: str | None = None, include_marine: bool = False,
                       refresh: bool = False) -> dict:
    """COMPACT hourly + daily forecast (meteoAM) for ANY Italian place or lat/lon: temp, humidity, pressure, rain probability,
    wind, condition. Local times. Window: hours from now, or from_time/to_time (ISO 8601, local time if no offset).
    Use lat/lon of fit_summary route waypoints for weather along a route. Prefer this to meteoam_forecast (raw, huge)."""
    return WX.forecast_compact(place, lat, lon, hours, from_time, to_time, include_marine, refresh)


def t_meteoam_forecast(place: str | None = None, lat: float | None = None, lon: float | None = None,
                       preset: str = "preset1", offset: int = 0, max_chars: int = DEFAULT_CHARS, refresh: bool = False) -> dict:
    """RAW meteoAM meteogram JSON (very large, avoid unless debugging; use weather_forecast). preset1 = atmosphere, preset2 = marine."""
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


def _transport_security():
    from mcp.server.transport_security import TransportSecuritySettings
    # server pubblico dietro autenticazione (Bearer / segreto nel percorso): la protezione DNS-rebinding e' per i server localhost
    return TransportSecuritySettings(enable_dns_rebinding_protection=False)


def build_mcp():
    """Costruisce un server MCP STATELESS. Su serverless se ne crea uno per richiesta."""
    try:
        from mcp.server.fastmcp import FastMCP as Srv          # mcp 1.x
        v2 = False
    except ImportError:
        from mcp.server.mcpserver import MCPServer as Srv      # mcp 2.x
        v2 = True
    srv = Srv("fitwx-mcp", instructions=INSTRUCTIONS) if v2 else \
        Srv("fitwx-mcp", instructions=INSTRUCTIONS, stateless_http=True, json_response=True,
            transport_security=_transport_security())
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


def mcp_asgi_app():
    """App ASGI (Starlette) del server MCP, stateless e con risposte JSON."""
    srv, v2 = build_mcp()
    if v2:
        return srv.streamable_http_app(stateless_http=True, json_response=True, transport_security=_transport_security())
    return srv.streamable_http_app()

