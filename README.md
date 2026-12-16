# FitWx MCP per Vercel — connettore remoto + sito web (storage: Backblaze B2)

Un progetto Vercel che offre: un **sito web** (caricamento FIT, impostazioni, aggiornamento meteo/stazioni), un **server MCP** pubblico (`/mcp`, protetto da token) da collegare a Claude, e la **persistenza permanente su Backblaze B2** (bucket privato, API S3).

Finalità: un assistente IA organizza le uscite sportive in base al meteo usando le **attività già archiviate** (senza ricaricare i FIT) e **risposte sintetiche** (meno token). La Skill `skill/fitwx-mcp-guide` insegna all'assistente a farlo.

```
Claude ──HTTPS──► https://TUO-PROGETTO.vercel.app/mcp/<TOKEN> ┐
Browser ─HTTPS──► https://TUO-PROGETTO.vercel.app/            ├─ Funzione Python (FastAPI + MCP stateless)
                                                              └─► Backblaze B2 (S3, privato) + LaMMA / meteoAM / SIR / CFR / NOAA
```

## 1. Configurazione Backblaze B2

1. **Bucket**: *Buckets → Create a Bucket* → **Private**. Lascia l'impostazione *Keep all versions* (nessuna scadenza dei file); non attivare cifratura/Object Lock se non ti servono.
2. **Application Key** limitata a *quel* bucket, con permessi di **lettura, scrittura, elenco ed eliminazione** (`readFiles`, `writeFiles`, `listFiles`, `deleteFiles`). Copia subito `keyID` e `applicationKey` (la seconda si vede una volta sola).
3. Dai dettagli del bucket annota l'**Endpoint S3** (es. `s3.eu-central-003.backblazeb2.com`): la **regione** è la parte centrale (`eu-central-003`).
4. Variabili d'ambiente (mai nel repository):

| Variabile | Esempio |
|---|---|
| `B2_S3_ENDPOINT` | `https://s3.eu-central-003.backblazeb2.com` |
| `B2_REGION` | `eu-central-003` |
| `B2_BUCKET` | `fitwx-dati` |
| `B2_KEY_ID` | keyID della Application Key |
| `B2_APPLICATION_KEY` | applicationKey |
| `MCP_TOKEN` | stringa casuale ≥ 32 caratteri (`python -c "import secrets;print(secrets.token_urlsafe(32))"`) |

5. **Prova il collegamento** prima del deploy (crea e rimuove solo oggetti `_selftest/`):
```bash
pip install -r requirements.txt
B2_S3_ENDPOINT=… B2_REGION=… B2_BUCKET=… B2_KEY_ID=… B2_APPLICATION_KEY=… python scripts/check_b2.py
```
Atteso: `B2 OK`. Se fallisce, il messaggio indica codice e causa (credenziali, bucket, permessi, endpoint).

**Versioni e costi.** B2 conserva le vecchie versioni degli oggetti sovrascritti (la cache meteo viene riscritta spesso). Non occupano né eliminano dati correnti: se vuoi contenerne lo spazio, nelle impostazioni del bucket puoi usare la regola di ciclo di vita *Keep only the last version of the file* (agisce solo sulle versioni **sostituite**, mai sul file corrente). Le eliminazioni fatte dall'app (`fit_delete`) rimuovono **tutte** le versioni.

## 2. Deploy su Vercel

1. Importa il progetto (GitHub) o usa la CLI (`vercel`, poi `vercel --prod`).
2. *Settings → Environment Variables*: inserisci le 6 variabili sopra (Production). **Non** serve più alcuno store Vercel Blob.
3. Rifai il deploy di produzione (le variabili valgono dal deploy successivo).
4. Verifica `https://TUO-PROGETTO.vercel.app/health` (da finestra anonima) → `token_configured: true, storage_configured: true` (se manca qualcosa elenca i *nomi* delle variabili mancanti). Poi apri la home, entra con il token: l'etichetta in alto deve dire `storage: backblaze-b2` (se compare «NON RAGGIUNGIBILE», controlla le credenziali con `check_b2.py`).

## 3. Migrazione da Vercel Blob (solo se hai già dati)

I percorsi restano **identici** (`fit/…`, `xml/…`, `tcx/…`, `meta/fit-index.json`, `meta/settings.json`, `cache/…`), quindi id delle attività e riferimenti non cambiano.

```bash
pip install -r scripts/requirements-migrate.txt
# variabili: BLOB_READ_WRITE_TOKEN (e BLOB_ACCESS) per la sorgente + le B2_* per la destinazione
python scripts/migrate_vercel_blob_to_b2.py --dry-run          # elenca e confronta, non scrive
python scripts/migrate_vercel_blob_to_b2.py --report migrazione.json
```
Lo script non cancella né modifica mai il sorgente; è idempotente (rieseguirlo non duplica); non sovrascrive oggetti B2 diversi (li segnala come *conflitto*); rilegge ogni oggetto da B2 e confronta lo **SHA-256**; termina con codice 0 solo se tutto è verificato. `--skip-cache` omette la cache meteo (rigenerabile). L'orario di aggiornamento della cache ripartirà dalla data di migrazione.
**Non eliminare lo store Vercel Blob finché il report non dice `MIGRAZIONE VERIFICATA` e hai controllato il sito su B2** (elenco attività, riepilogo e download di un FIT).

## 4. Collegare Claude

| Client | Come |
|---|---|
| Claude (web/app) | *Impostazioni → Connettori → Aggiungi connettore personalizzato* → `https://TUO-PROGETTO.vercel.app/mcp/<TOKEN>` (campi OAuth vuoti) |
| Claude Code | `claude mcp add --transport http fit-meteo https://TUO-PROGETTO.vercel.app/mcp --header "Authorization: Bearer <TOKEN>"` |

L'URL con il token è equivalente a una password. Carica poi la Skill `skill/fitwx-mcp-guide.skill` (*Impostazioni → Skills*).

## 5. Strumenti MCP (32) — per l'uso quotidiano

| Scopo | Tool |
|---|---|
| Attività archiviate | `fit_list(sport, since, until)`, `fit_summary` (con `route`), `fit_get_xml`, `fit_export_tcx`, `fit_import_base64`, `fit_delete`, `storage_info` |
| Meteo sintetico (Italia) | **`weather_forecast`** (oraria + giornaliera, ora locale), `resolve_location`, `metar` |
| Toscana | `cfr_bulletin`, `cfr_read`, `province_stations`, `province_update`, `lamma_*`, `sir_*` |
| Catalogo / dati grezzi | `sources_catalog`, `download_location_data`, `weather_overview`, `meteoam_forecast` (JSON grezzo), `download_resource`, snapshot e cache |

Dati meteo: distinzione tra **previsioni** (meteoAM, LaMMA), **osservazioni** (CFR/SIR/METAR), **non validati** (CFR/SIR). `null` = dato non fornito (mai zero). meteoAM **non** fornisce raffiche, millimetri di pioggia, temperatura percepita, nuvolosità in %: `weather_forecast` lo dichiara nelle note.

### Aggiornamento a 7 passaggi
LaMMA previsione → LaMMA bollettino → meteoAM → METAR/TAF → CFR allerte → CFR/SIR stazioni della provincia → anagrafica SIR. Ogni passaggio ha uno stato: **ok** (dati), **empty** (acquisizione riuscita ma nessun dato: *non* è un errore) o **error** (errore tecnico). Per le stazioni, se il CFR non restituisce righe si ottengono `status: empty`, una diagnostica (`diagnostics`) e l'elenco delle stazioni della provincia dall'anagrafica SIR (senza valori misurati).

### Copertura geografica
`weather_forecast`/`resolve_location` usano il geocoder (Open-Meteo) e meteoAM: qualunque località italiana o coordinate; i nomi omonimi sono segnalati (`ambiguous`, `candidates`). `metar` accetta altri ICAO italiani. LaMMA, CFR, SIR, province: **solo Toscana**. Fuori Toscana non esistono qui allerte né stazioni. Estendere le allerte/stazioni al resto d'Italia richiederebbe nuovi provider e non è stato implementato.

## 6. Limiti Vercel
Upload ~4,4 MB per file dal sito (limite del corpo richiesta); `fit_import_base64` ~3 MB. Durata massima 300 s. Funzione senza stato: niente aggiornamenti in background; «Aggiorna ora» è sincrono con avanzamento in diretta.

## 7. Sicurezza
Tutto richiede il token (`/api/*`, `/mcp`); senza `MCP_TOKEN` il progetto risponde 503. Le credenziali B2 stanno solo nelle variabili d'ambiente e non compaiono in nessuna risposta (né `/health`, né strumenti MCP). Bucket privato: nessun URL pubblico. Richieste in uscita limitate a una lista di host. Integrità: ogni oggetto porta lo SHA-256 nei metadati ed è verificato a ogni lettura. Ruota `MCP_TOKEN` / la Application Key se sospetti una fuga.

## 8. Prove
```bash
python tests/test_storage_b2.py     # B2Blobs contro S3 emulato (moto)
python tests/test_local.py          # sito + REST + MCP reale + fonti simulate (storage B2 emulato)
python tests/test_scripts.py        # check_b2.py e migrazione contro S3 emulato
```
**Importante:** queste prove usano un S3 **emulato** e fonti meteo **simulate**: verificano la logica, non Backblaze reale né i servizi meteo reali. Vedi `REPORT_FIX_FITWX.md` per ciò che è e non è stato verificato.

## 9. Risoluzione problemi
| Sintomo | Rimedio |
|---|---|
| `/health` → `storage_configured: false` | manca una variabile `B2_*` (elencata in `storage_missing_vars`); redeploy |
| `NON RAGGIUNGIBILE` / errori `B2 … AccessDenied` | permessi della Application Key o bucket errato: `scripts/check_b2.py` |
| Errori su `x-amz-checksum…` / `Unsupported header` | boto3 ≥ 1.36 con B2: il codice disattiva già i checksum automatici; verifica di usare il codice originale |
| Stazioni provincia `status: empty` | il CFR non ha restituito dati: leggi `diagnostics`; i dati reali dipendono dal sito CFR |
| Il deploy fallisce su `maxDuration` | metti `60` in `vercel.json` |
