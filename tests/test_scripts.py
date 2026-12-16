"""Prova di check_b2.py e migrate_vercel_blob_to_b2.py contro S3 EMULATO (moto)."""
import json, os, subprocess, sys, tempfile, hashlib
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from moto.server import ThreadedMotoServer
import boto3
ms = ThreadedMotoServer(port=5079, verbose=False); ms.start(); EP = "http://127.0.0.1:5079"
boto3.client("s3", endpoint_url=EP, region_name="r", aws_access_key_id="k", aws_secret_access_key="s").create_bucket(Bucket="mig", CreateBucketConfiguration={"LocationConstraint": "r"})
env = {**os.environ, "B2_S3_ENDPOINT": EP, "B2_REGION": "r", "B2_BUCKET": "mig", "B2_KEY_ID": "k", "B2_APPLICATION_KEY": "s"}
run = lambda *a: subprocess.run([sys.executable, *a], env=env, capture_output=True, text=True, cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ok = lambda c, m: print(("OK   " if c else "FAIL ") + m) or (c or sys.exit(1))
r = run("scripts/check_b2.py"); ok(r.returncode == 0 and "B2 OK" in r.stdout, "check_b2.py contro S3 emulato:\n" + "\n".join("      " + l for l in r.stdout.splitlines()))
src = tempfile.mkdtemp(); os.makedirs(src + "/fit"); os.makedirs(src + "/meta"); os.makedirs(src + "/cache")
files = {"fit/a_giro.fit": os.urandom(5000), "meta/fit-index.json": b'{"next_id":2,"files":[{"id":1}]}', "cache/x": b"cache"}
for k, v in files.items(): open(f"{src}/{k}", "wb").write(v)
rep = tempfile.mktemp(suffix=".json")
r = run("scripts/migrate_vercel_blob_to_b2.py", "--source", f"dir:{src}", "--dry-run", "--report", rep); ok(r.returncode == 0 and "DRY-RUN" in r.stdout and json.load(open(rep))["counts"] == {"would_migrate": 3}, "dry-run: 3 oggetti da migrare, nessuna scrittura")
ok(not boto3.client("s3", endpoint_url=EP, region_name="r", aws_access_key_id="k", aws_secret_access_key="s").list_objects_v2(Bucket="mig").get("Contents"), "dry-run non ha scritto nulla in B2")
r = run("scripts/migrate_vercel_blob_to_b2.py", "--source", f"dir:{src}", "--report", rep); ok(r.returncode == 0 and "VERIFICATA" in r.stdout, "migrazione eseguita e verificata: " + r.stdout.splitlines()[-2])
s3 = boto3.client("s3", endpoint_url=EP, region_name="r", aws_access_key_id="k", aws_secret_access_key="s")
ok(all(hashlib.sha256(s3.get_object(Bucket="mig", Key=k)["Body"].read()).hexdigest() == hashlib.sha256(v).hexdigest() for k, v in files.items()), "SHA-256 in B2 identico agli originali (stessi percorsi = stessi riferimenti)")
ok(all(os.path.exists(f"{src}/{k}") and open(f"{src}/{k}", "rb").read() == v for k, v in files.items()), "sorgente intatto")
r = run("scripts/migrate_vercel_blob_to_b2.py", "--source", f"dir:{src}", "--report", rep); c = json.load(open(rep))["counts"]; ok(r.returncode == 0 and c == {"skipped_identical": 3}, "seconda esecuzione idempotente: nessuna duplicazione " + str(c))
s3.put_object(Bucket="mig", Key="fit/a_giro.fit", Body=b"diverso", Metadata={"sha256": "00"})
r = run("scripts/migrate_vercel_blob_to_b2.py", "--source", f"dir:{src}", "--report", rep); ok(r.returncode == 1 and json.load(open(rep))["counts"].get("conflict") == 1 and s3.get_object(Bucket="mig", Key="fit/a_giro.fit")["Body"].read() == b"diverso", "oggetto B2 diverso: conflitto segnalato, NON sovrascritto, exit code 1")
print("\nSCRIPT OK (contro S3 emulato; la lettura da Vercel Blob reale non e' stata eseguita)"); ms.stop()
