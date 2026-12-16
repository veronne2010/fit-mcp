#!/usr/bin/env python3
"""Prova di collegamento a Backblaze B2 con le TUE credenziali (variabili B2_*). Crea e rimuove solo oggetti '_selftest/'.
  python scripts/check_b2.py
Controlla: credenziali e bucket, scrittura/lettura con SHA-256, oggetto da 6 MB (compatibilita' checksum di boto3),
elenco, sovrascrittura, eliminazione di TUTTE le versioni. Exit code 0 = tutto ok."""
import hashlib, os, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from fitwx import core

ok = lambda c, m: (print(("OK   " if c else "FAIL ") + m), c or sys.exit(1))
if not core.b2_configured():
    sys.exit("Variabili mancanti: " + ", ".join(v for v in core.B2_VARS if not os.environ.get(v)))
b, _ = core.make_blobs()
t = f"_selftest/{int(time.time())}"
try:
    b.ping(); ok(True, f"bucket '{os.environ['B2_BUCKET']}' raggiungibile con le credenziali fornite")
    d = os.urandom(6 * 1024 * 1024)
    b.put(t + "/big.bin", d); got = b.get(t + "/big.bin")
    ok(got and hashlib.sha256(got[0]).hexdigest() == hashlib.sha256(d).hexdigest(), "scrittura+lettura 6 MB, SHA-256 identico (nessun errore di checksum)")
    b.put(t + "/a.txt", b"v1"); b.put(t + "/a.txt", b"v2")
    ok(b.get(t + "/a.txt")[0] == b"v2", "sovrascrittura")
    ok(sorted(i["pathname"] for i in b.list(t + "/")) == [t + "/a.txt", t + "/big.bin"], "elenco per prefisso")
    vs = b.c.list_object_versions(Bucket=b.bucket, Prefix=t + "/a.txt").get("Versions", [])
    print(f"INFO {len(vs)} versione/i di a.txt (il bucket B2 conserva le versioni salvo regola di ciclo di vita)")
finally:
    try:
        b.delete([t + "/big.bin", t + "/a.txt"])
        left = b.c.list_object_versions(Bucket=b.bucket, Prefix=t).get("Versions", [])
        ok(not left and b.get(t + "/a.txt") is None, "eliminazione di tutte le versioni (nessun residuo di test)")
    except Exception as e:
        print("ATTENZIONE: pulizia non riuscita:", e)
print("\nB2 OK: l'app puo' usare questo bucket.")
