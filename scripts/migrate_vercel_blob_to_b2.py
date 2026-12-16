#!/usr/bin/env python3
"""Migrazione sicura da Vercel Blob a Backblaze B2 (stessi percorsi = stessi riferimenti: id FIT, indice, cache).

  Sorgente  : --source vercel   (variabili BLOB_READ_WRITE_TOKEN, BLOB_ACCESS=private|public)  oppure  --source dir:PERCORSO
  Destinazione: B2 (variabili B2_S3_ENDPOINT, B2_REGION, B2_BUCKET, B2_KEY_ID, B2_APPLICATION_KEY)

Garanzie: il sorgente NON viene mai modificato ne' cancellato (lo script non contiene operazioni di delete);
non sovrascrive oggetti diversi gia' presenti in B2 (li segnala come conflitto, a meno di --overwrite); e' idempotente
(rieseguirlo salta cio' che e' gia' identico: nessuna duplicazione); ogni oggetto viene riletto da B2 e confrontato
per SHA-256 con l'originale. Scrive un report JSON. Exit code 0 solo se TUTTO e' verificato.

  python scripts/migrate_vercel_blob_to_b2.py --dry-run
  python scripts/migrate_vercel_blob_to_b2.py --report migrazione.json
Richiede:  pip install -r scripts/requirements-migrate.txt   (solo per --source vercel)
"""
import argparse, hashlib, json, os, sys, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from fitwx import core  # noqa: E402


def open_source(spec: str, prefix: str):
    """-> (elenco [(pathname, size)], funzione read(pathname) -> bytes)"""
    if spec == "vercel":
        from vercel.blob import sync as blob
        access = os.environ.get("BLOB_ACCESS", "private")
        items = [(i.pathname, i.size) for i in blob.query_blobs(prefix=prefix or None)]
        return items, lambda p: blob.get_blob(p, access=access).body
    if spec.startswith("dir:"):
        d = core.DirBlobs(spec[4:])
        items = [(i["pathname"], i["size"]) for i in d.list(prefix)]
        return items, lambda p: d.get(p)[0]
    sys.exit("--source deve essere 'vercel' oppure 'dir:PERCORSO'")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", default="vercel")
    ap.add_argument("--prefix", default="", help="migra solo i percorsi con questo prefisso (es. 'fit/')")
    ap.add_argument("--skip-cache", action="store_true", help="non migrare cache/ e cachehist/ (rigenerabili dalle fonti)")
    ap.add_argument("--dry-run", action="store_true", help="elenca e confronta senza scrivere")
    ap.add_argument("--overwrite", action="store_true", help="sovrascrive anche oggetti B2 diversi (sconsigliato)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--report", default="migration_report.json")
    a = ap.parse_args()
    if not core.b2_configured():
        sys.exit("Variabili B2 mancanti: " + ", ".join(v for v in core.B2_VARS if not os.environ.get(v)))
    dest, _ = core.make_blobs()
    dest.ping()
    items, read = open_source(a.source, a.prefix)
    if a.skip_cache:
        items = [i for i in items if not i[0].startswith(("cache/", "cachehist/"))]
    print(f"Sorgente: {len(items)} oggetti, {sum(s for _, s in items) / 1e6:.2f} MB. Destinazione: bucket {os.environ['B2_BUCKET']}"
          + (" (DRY-RUN)" if a.dry_run else ""))

    def one(it):
        path, size = it
        rec = {"path": path, "size": size}
        try:
            data = read(path)
            rec["sha256"] = hashlib.sha256(data).hexdigest()
            if size is not None and len(data) != size:
                return {**rec, "status": "error", "detail": f"dimensione letta {len(data)} != elenco {size}"}
            try:
                h = dest.c.head_object(Bucket=dest.bucket, Key=path)
                same = (h.get("Metadata") or {}).get("sha256") == rec["sha256"] and h["ContentLength"] == len(data)
            except dest._ClientError as e:
                if e.response.get("Error", {}).get("Code") not in ("404", "NoSuchKey", "NotFound"):
                    raise
                h, same = None, False
            if same:
                return {**rec, "status": "skipped_identical"}
            if h is not None and not a.overwrite:
                return {**rec, "status": "conflict", "detail": "esiste in B2 con contenuto diverso: non sovrascritto"}
            if a.dry_run:
                return {**rec, "status": "would_migrate"}
            dest.put(path, data)
            back = dest.get(path)
            if back is None or hashlib.sha256(back[0]).hexdigest() != rec["sha256"]:
                return {**rec, "status": "error", "detail": "verifica SHA-256 dopo la scrittura FALLITA"}
            return {**rec, "status": "migrated"}
        except Exception as e:
            return {**rec, "status": "error", "detail": f"{type(e).__name__}: {e}"}

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=max(1, a.workers)) as ex:
        results = list(ex.map(one, items))
    counts: dict[str, int] = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    missing = []
    if not a.dry_run:                                   # controllo finale: tutto cio' che e' nel sorgente esiste in B2
        present = {i["pathname"] for i in dest.list(a.prefix)}
        missing = [p for p, _ in items if p not in present]
    verified = not a.dry_run and not missing and set(counts) <= {"migrated", "skipped_identical"}
    report = {"source": a.source, "dry_run": a.dry_run, "seconds": round(time.time() - t0, 1), "objects": len(items),
              "counts": counts, "missing_in_destination": missing, "verified": verified, "results": results,
              "note": "Il sorgente non e' stato modificato. Non disattivare Vercel Blob prima di aver controllato questo report e l'app su B2."}
    Path(a.report).write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(counts), f"-> report: {a.report}")
    for r in results:
        if r["status"] in ("error", "conflict"):
            print(f"  [{r['status']}] {r['path']}: {r.get('detail')}")
    print("MIGRAZIONE VERIFICATA: tutti gli oggetti sono in B2 con SHA-256 identico." if verified else
          ("DRY-RUN completato." if a.dry_run else "MIGRAZIONE NON VERIFICATA: controlla errori/conflitti nel report."))
    return 0 if (verified or a.dry_run and not counts.get("error")) else 1


if __name__ == "__main__":
    sys.exit(main())
