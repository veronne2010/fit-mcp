"""Prova del backend B2Blobs contro un server S3 EMULATO (moto). Verifica l'uso corretto delle API S3,
NON la compatibilita' con Backblaze reale (vedi scripts/check_b2.py per quella). Uso: python tests/test_storage_b2.py"""
import hashlib, os, sys, threading
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import boto3
from moto.server import ThreadedMotoServer
from fitwx import core

srv = ThreadedMotoServer(port=5077, verbose=False); srv.start()
EP = "http://127.0.0.1:5077"
raw = boto3.client("s3", endpoint_url=EP, region_name="eu-central-003", aws_access_key_id="k", aws_secret_access_key="s")
raw.create_bucket(Bucket="fitwx-test", CreateBucketConfiguration={"LocationConstraint": "eu-central-003"})
raw.put_bucket_versioning(Bucket="fitwx-test", VersioningConfiguration={"Status": "Enabled"})   # come B2: tutte le versioni
ok = lambda c, m: print(("OK   " if c else "FAIL ") + m) or (c or sys.exit(1))

b = core.B2Blobs(EP, "eu-central-003", "fitwx-test", "k", "s")
b.ping(); ok(True, "ping bucket")
b.put("fit/a.fit", b"\x00\x01FIT-bytes" * 1000, "application/octet-stream")
data, ts = b.get("fit/a.fit"); ok(data == b"\x00\x01FIT-bytes" * 1000 and ts, "put/get binario + LastModified")
ok(b.get("non/esiste") is None, "get di chiave inesistente -> None")
b.put("cache/x", b"v1"); b.put("cache/x", b"v2"); ok(b.get("cache/x")[0] == b"v2", "sovrascrittura")
ok(len(raw.list_object_versions(Bucket="fitwx-test", Prefix="cache/x")["Versions"]) == 2, "bucket versionato: 2 versioni presenti prima della delete")
ok(sorted(i["pathname"] for i in b.list("cache/")) == ["cache/x"], "list con prefisso")
for i in range(1205): b.put(f"many/{i:04d}", b"1")
ok(len(b.list("many/")) == 1205, "list paginata (>1000 oggetti)")
b.delete(["cache/x"])
v = raw.list_object_versions(Bucket="fitwx-test", Prefix="cache/x")
ok(not v.get("Versions") and not v.get("DeleteMarkers") and b.get("cache/x") is None, "delete elimina TUTTE le versioni (non solo nasconde)")
# integrita': oggetto alterato fuori dall'app -> errore esplicito
raw.put_object(Bucket="fitwx-test", Key="fit/b.fit", Body=b"originale", Metadata={"sha256": hashlib.sha256(b"originale").hexdigest()})
raw.put_object(Bucket="fitwx-test", Key="fit/b.fit", Body=b"manomesso", Metadata={"sha256": hashlib.sha256(b"originale").hexdigest()})
try: b.get("fit/b.fit"); ok(False, "checksum")
except core.StorageError as e: ok("SHA-256" in str(e), "alterazione rilevata dal checksum SHA-256: " + str(e)[:60])
# concorrenza: 20 scritture parallele su chiavi diverse e sulla stessa
errs = []
def w(i):
    try: b.put(f"conc/{i}", f"{i}".encode()); b.put("conc/same", f"{i}".encode()); b.get(f"conc/{i}")
    except Exception as e: errs.append(e)
th = [threading.Thread(target=w, args=(i,)) for i in range(20)]; [t.start() for t in th]; [t.join() for t in th]
ok(not errs and len(b.list("conc/")) == 21, "20 thread in parallelo senza errori")
# errori leggibili
bad = core.B2Blobs(EP, "eu-central-003", "bucket-inesistente", "k", "s")
try: bad.ping(); ok(False, "bucket errato")
except core.StorageError as e: ok("NoSuchBucket" in str(e), "bucket errato -> StorageError leggibile: " + str(e)[:70])
dead = core.B2Blobs("http://127.0.0.1:9", "eu-central-003", "x", "k", "s")
import time; t0 = time.time()
try: dead.get("a"); ok(False, "endpoint morto")
except core.StorageError as e: ok(time.time() - t0 < 40, f"endpoint irraggiungibile -> StorageError in {time.time()-t0:.1f}s (timeout+retry)")
# Store sopra B2: cache con storico, snapshot, sovrascrittura
S = core.Store(b)
S.cache_save("province:PI", "province", b"{}", "json"); S.cache_save("province:PI", "province", b'{"a":1}', "json")
ok(len(S.cache_history("province:PI")) >= 2 and S.cache_get("province:PI")["content"] == b'{"a":1}', "Store: ultima copia + storico su B2")
print("\nSTORAGE OK (emulato)"); srv.stop()
