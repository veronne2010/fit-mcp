"""Serverless persistence adapters: Neon PostgreSQL + S3-compatible Object Storage."""
from __future__ import annotations
import os, json, time, hashlib, threading, tempfile, re
from pathlib import Path
from urllib.parse import urlparse
import boto3
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from botocore.config import Config as BotoConfig
import logging
import fitwx_core as core

ROOT = Path(tempfile.gettempdir()) / "fitwxmcp"
ROOT.mkdir(parents=True, exist_ok=True)
BUCKET = os.environ.get("FITWX_STORAGE_BUCKET", "")


def _db():
    url = os.environ.get("DATABASE_URL", "")
    if not url:
        raise RuntimeError("DATABASE_URL non configurata")
    return psycopg.connect(url, row_factory=dict_row, connect_timeout=10)


def _s3():
    required = ("AWS_ENDPOINT_URL_S3", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_REGION")
    missing = [k for k in required if not os.getenv(k)]
    if missing or not BUCKET:
        raise RuntimeError("Configurazione Object Storage incompleta: " + ", ".join(missing + ([] if BUCKET else ["FITWX_STORAGE_BUCKET"])))
    return boto3.client("s3", endpoint_url=os.environ["AWS_ENDPOINT_URL_S3"],
        aws_access_key_id=os.environ["AWS_ACCESS_KEY_ID"], aws_secret_access_key=os.environ["AWS_SECRET_ACCESS_KEY"],
        region_name=os.environ["AWS_REGION"], config=BotoConfig(signature_version="s3v4", s3={"addressing_style": "path"}))


_init_lock = threading.Lock()
_initialized = False
def _init():
    global _initialized
    if _initialized: return
    with _init_lock:
        if _initialized: return
        with _db() as c:
            # Serializza l'inizializzazione anche tra diverse Function Vercel:
            # il lock Python locale non protegge processi/istanze differenti.
            c.execute("SELECT pg_advisory_xact_lock(%s)", (734829105,))
            c.execute("CREATE TABLE IF NOT EXISTS fitwx_fit (id BIGSERIAL PRIMARY KEY, sha256 TEXT UNIQUE NOT NULL, name TEXT NOT NULL, size BIGINT NOT NULL, imported_at TEXT NOT NULL, sport TEXT, sub_sport TEXT, start_time TEXT, duration_s DOUBLE PRECISION, distance_m DOUBLE PRECISION, records BIGINT, summary JSONB NOT NULL, fit_path TEXT NOT NULL, xml_path TEXT NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS fitwx_cache (key TEXT PRIMARY KEY, source TEXT NOT NULL, fetched_at DOUBLE PRECISION NOT NULL, path TEXT NOT NULL, ext TEXT NOT NULL, size BIGINT NOT NULL)")
            c.execute("CREATE INDEX IF NOT EXISTS fitwx_cache_fetched_idx ON fitwx_cache(fetched_at DESC)")
            c.execute("CREATE TABLE IF NOT EXISTS fitwx_cache_history (id BIGSERIAL PRIMARY KEY, key TEXT NOT NULL, source TEXT NOT NULL, fetched_at DOUBLE PRECISION NOT NULL, path TEXT NOT NULL, ext TEXT NOT NULL, size BIGINT NOT NULL)")
            c.execute("CREATE INDEX IF NOT EXISTS fitwx_cache_history_key_idx ON fitwx_cache_history(key, fetched_at DESC)")
            c.execute("CREATE TABLE IF NOT EXISTS fitwx_settings (key TEXT PRIMARY KEY, value JSONB NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS fitwx_logs (id BIGSERIAL PRIMARY KEY, created_at TIMESTAMPTZ NOT NULL DEFAULT now(), level TEXT NOT NULL, message TEXT NOT NULL)")
        _initialized = True


def _key(path: str) -> str:
    return path.removeprefix("s3://" + BUCKET + "/")

def _download(uri: str, suffix: str = "") -> Path:
    if not uri.startswith("s3://"):
        return Path(uri)
    key = _key(uri)
    target = ROOT / (hashlib.sha256(key.encode()).hexdigest() + suffix)
    if not target.exists():
        _s3().download_file(BUCKET, key, str(target))
    return target

def _upload(local: Path, key: str, content_type: str = "application/octet-stream") -> str:
    _s3().upload_file(str(local), BUCKET, key, ExtraArgs={"ContentType": content_type})
    return f"s3://{BUCKET}/{key}"


class VercelStore:
    def __init__(self, root: Path):
        _init(); self.root = ROOT
        for d in ("fit", "xml", "tcx", "weather", "inbox", "logs"):
            (ROOT / d).mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock(); self.db = None
    def q(self, sql, args=()):
        _init(); sql = sql.replace("?", "%s")
        sql = re.sub(r"\bFROM\s+fit\b", "FROM fitwx_fit", sql, flags=re.I)
        sql = re.sub(r"\bFROM\s+cache\b", "FROM fitwx_cache", sql, flags=re.I)
        sql = re.sub(r"\bDELETE\s+FROM\s+fit\b", "DELETE FROM fitwx_fit", sql, flags=re.I)
        with _db() as c: return list(c.execute(sql, args).fetchall())
    def x(self, sql, args=()):
        _init(); sql = sql.replace("?", "%s")
        sql = re.sub(r"\bINSERT\s+INTO\s+fit\s*\(", "INSERT INTO fitwx_fit(", sql, flags=re.I)
        sql = re.sub(r"\bINSERT\s+INTO\s+cache\s*\(", "INSERT INTO fitwx_cache(", sql, flags=re.I)
        sql = re.sub(r"\bDELETE\s+FROM\s+fit\b", "DELETE FROM fitwx_fit", sql, flags=re.I)
        if sql.lstrip().upper().startswith("INSERT INTO FITWX_FIT"):
            sql += " RETURNING id"
            with _db() as c: return c.execute(sql, args).fetchone()["id"]
        with _db() as c: c.execute(sql, args)
        return 0
    def cache_lookup(self, key):
        rows = self.q("SELECT * FROM cache WHERE key=?", (key,))
        if not rows: return None
        row = rows[0]; local = _download(row["path"], "." + row["ext"])
        row["path"] = str(local); return row
    def cache_save(self, key, source, content, ext, keep=30):
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + f"_{time.time_ns() % 1_000_000_000:09d}"
        obj = f"weather/{core.safe_name(source)}/{hashlib.sha256(key.encode()).hexdigest()}/{stamp}.{ext}"
        local = ROOT / (hashlib.sha256((obj + str(time.time_ns())).encode()).hexdigest() + "." + ext)
        local.write_bytes(content); uri = _upload(local, obj, "application/json" if ext == "json" else "application/octet-stream")
        fetched = time.time()
        self.x("INSERT INTO cache(key,source,fetched_at,path,ext,size) VALUES(?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET source=excluded.source,fetched_at=excluded.fetched_at,path=excluded.path,ext=excluded.ext,size=excluded.size",
               (key, source, fetched, uri, ext, len(content)))
        with _db() as c:
            c.execute("INSERT INTO fitwx_cache_history(key,source,fetched_at,path,ext,size) VALUES(%s,%s,%s,%s,%s,%s)", (key,source,fetched,uri,ext,len(content)))
        return local
    def cache_history(self, key):
        _init()
        with _db() as c:
            rows = c.execute("SELECT path,ext FROM fitwx_cache_history WHERE key=%s ORDER BY fetched_at DESC", (key,)).fetchall()
        return [_download(r["path"], "." + r["ext"]) for r in rows]
    def log_lines(self, limit=500):
        _init()
        with _db() as c:
            rows=c.execute("SELECT level || ' ' || to_char(created_at AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS') || ' ' || message AS line FROM fitwx_logs ORDER BY id DESC LIMIT %s",(int(limit),)).fetchall()
        return [r["line"] for r in reversed(rows)]
    def clear_logs(self):
        with _db() as c: c.execute("TRUNCATE fitwx_logs RESTART IDENTITY")


class VercelFitService:
    def __init__(self, store): self.s = store
    def import_bytes(self, data, name):
        core.check_fit_header(data); sha = hashlib.sha256(data).hexdigest()
        old = self.s.q("SELECT id,name FROM fit WHERE sha256=?", (sha,))
        if old: return {"duplicate": True, "id": old[0]["id"], "name": old[0]["name"]}
        base = core.safe_name(Path(name).stem); suffix = str(time.time_ns())
        local_fit = ROOT / f"{sha[:12]}_{base}_{suffix}.fit"; local_xml = ROOT / f"{sha[:12]}_{base}_{suffix}.xml"
        local_fit.write_bytes(data)
        try: sm = core.convert_fit_to_xml(local_fit, local_xml, name, sha)
        except Exception:
            local_fit.unlink(missing_ok=True); local_xml.unlink(missing_ok=True); raise
        fit_uri = _upload(local_fit, f"fit/{sha[:2]}/{sha}.fit")
        xml_uri = _upload(local_xml, f"xml/{sha[:2]}/{sha}.xml", "application/xml")
        fid = self.s.x("INSERT INTO fit(sha256,name,size,imported_at,sport,sub_sport,start_time,duration_s,distance_m,records,summary,fit_path,xml_path) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sha,name,len(data),core.now_iso(),sm["sport"],sm["sub_sport"],sm["start_time"],sm["duration_s"],sm["distance_m"],sm["records"],Jsonb(sm),fit_uri,xml_uri))
        return {"duplicate":False,"id":fid,"name":name,"xml_chars":local_xml.stat().st_size,**{k:sm[k] for k in ("sport","start_time","duration_s","distance_m","records")}}
    def import_file(self, path):
        p=Path(path).expanduser()
        if p.suffix.lower()!=".fit" or not p.is_file(): raise ValueError("Serve un file .FIT valido")
        return self.import_bytes(p.read_bytes(),p.name)
    def row(self,fid):
        r=self.s.q("SELECT * FROM fit WHERE id=?",(int(fid),))
        if not r: raise KeyError(f"Nessun file FIT con id={fid}")
        return r[0]
    def list(self,limit=50,sport=None):
        sql="SELECT id,name,sport,sub_sport,start_time,duration_s,distance_m,records,imported_at FROM fit {w} ORDER BY COALESCE(start_time,imported_at) DESC LIMIT ?"
        return self.s.q(sql.format(w="WHERE lower(sport)=lower(?)" if sport else ""), (sport,int(limit)) if sport else (int(limit),))
    def summary(self,fid):
        r=self.row(fid); summary=r["summary"] if isinstance(r["summary"],dict) else json.loads(r["summary"])
        return {"id":r["id"],"name":r["name"],"imported_at":r["imported_at"],**summary}
    def xml_text(self,fid,message=None,every_n=1):
        r=self.row(fid); p=_download(r["xml_path"],".xml")
        if not message and every_n<=1: return p.read_text(encoding="utf-8")
        pref=f'<message name="{core._esc(message)}"' if message else "<message "; n=max(1,int(every_n)); out=[]; i=0
        with p.open(encoding="utf-8") as f:
            for line in f:
                if line.startswith(pref):
                    if i%n==0: out.append(line)
                    i+=1
        return "".join(out)
    def tcx(self,fid):
        r=self.row(fid); key=hashlib.sha256(str(r["fit_path"]).encode()).hexdigest(); uri=f"s3://{BUCKET}/tcx/{key}.tcx"
        local=ROOT/f"{key}.fit"; out=ROOT/f"{key}.tcx"
        try:
            _s3().download_file(BUCKET,_key(uri),str(out)); return out
        except Exception: pass
        fit=_download(r["fit_path"],".fit"); core.convert_fit_to_tcx(fit,out); _upload(out,f"tcx/{key}.tcx","application/xml"); return out
    def delete(self,fid):
        r=self.row(fid)
        for field in ("fit_path","xml_path"):
            try: _s3().delete_object(Bucket=BUCKET,Key=_key(r[field]))
            except Exception: pass
        key=hashlib.sha256(str(r["fit_path"]).encode()).hexdigest()
        try: _s3().delete_object(Bucket=BUCKET,Key=f"tcx/{key}.tcx")
        except Exception: pass
        self.s.x("DELETE FROM fit WHERE id=?",(int(fid),)); return {"deleted":int(fid),"name":r["name"]}


class VercelConfig:
    def __init__(self,path):
        self.path=path; self.d={"port":8765,"place":"","province":"FI","autostart":True,"update_on_start":False,"token":""}
        rows=VercelStore(ROOT).q("SELECT value FROM fitwx_settings WHERE key=?",("main",))
        if rows and rows[0]["value"]: self.d.update(rows[0]["value"])
    def save(self):
        with _db() as c: c.execute("INSERT INTO fitwx_settings(key,value) VALUES('main',%s) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(Jsonb(self.d),))

class VercelLogHandler(logging.Handler):
    def emit(self, record):
        try:
            with _db() as c:
                c.execute("INSERT INTO fitwx_logs(level,message) VALUES(%s,%s)", (record.levelname, self.format(record)))
        except Exception:
            pass

core.Store=VercelStore
core.FitService=VercelFitService
core.Config=VercelConfig
core.VercelLogHandler=VercelLogHandler
