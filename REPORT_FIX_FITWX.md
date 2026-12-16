# REPORT_FIX_FITWX

Correzione mirata del progetto esistente (`fitwx-vercel`): storage da Vercel Blob a Backblaze B2, bug, Skill, documentazione. Architettura e stack invariati (FastAPI + MCP stateless su Vercel); dipendenze: `vercel` → `boto3` (necessario per le API S3 di B2) e `tzdata` (fusi orari su Linux serverless).

> **Lettura obbligatoria.** Il collaudo è stato eseguito su **S3 emulato (moto)** e **fonti meteo simulate**. Non ho potuto: fare il deploy su Vercel, collegarmi a un vero bucket B2 (nessuna credenziale, rete dell'ambiente limitata), leggere un vero store Vercel Blob, interrogare i servizi meteo reali, né provare il collegamento da claude.ai. Dove una funzione dipende da quelle cose lo dico esplicitamente.

## 1. Bug individuati, causa e correzione

| # | Problema | Causa | Correzione | Stato |
|---|---|---|---|---|
| 1 | Passo 6/7: `OK: 0 stazioni` per PI, senza distinguere "nessun dato" da "fatto". Nessun dato live. | La pagina CFR `stazioni.php?type=…` restituisce nell'HTML statico solo il titolo («Idrometria – Livelli… riferiti al …»): verificato con un lettore senza JavaScript su `type=idro`. Il parser non trovava tabelle → 0 righe. Il passo restituiva "ok" perché non c'era un'eccezione. | (a) Tre stati per passaggio: `ok` (dati) / `empty` (acquisizione riuscita, nessun dato) / `error`. (b) `province_stations` restituisce `status`, `data_available`, `warning`, `diagnostics` (dimensione HTML, script, endpoint provati). (c) Ricerca automatica nell'HTML di URL dati dello stesso sito. (d) Fallback: elenco stazioni della provincia dall'anagrafica SIR (senza valori). (e) UI: riga «VUOTO» evidenziata. | **Parziale.** Lo stato e la diagnostica sono corretti e provati. **La fonte reale dei dati live CFR non è stata individuata** (c) è tentativo non verificato; (d) assume nomi di stazione con «(PI)» come nelle pagine pubbliche SIR, schema JSON reale non verificato. Il primo «Aggiorna ora» sul sito dirà cosa trova (`diagnostics`): inviatemi quell'output per chiudere il punto. |
| 2 | La Skill era incompleta | `SKILL.md` citava `references/*` inesistenti, tool desktop (`fit_import_file`, inbox) e non era nel progetto Vercel | Skill riscritta nel formato Agent Skills (valida, 46 righe + 3 riferimenti), solo tool reali (controllo automatico dei nomi), pacchetto `.skill`. Rimossa la vecchia cartella incompleta in `FitWxMCP/skill` | Risolto |
| 3 | Copertura geografica falsata dal geocoder | Veniva preferito **qualunque** risultato toscano anche con nome diverso; "Roma" poteva finire in Toscana | Primo risultato nazionale; omonimi esatti segnalati (`ambiguous`, `candidates`) | Risolto (provato con geocoder simulato) |
| 4 | Aggiornamenti persi dell'indice FIT | Read-modify-write di `meta/fit-index.json` senza protezione | Lock in-process + rilettura di verifica con 4 tentativi | Mitigato. Fra istanze Vercel diverse resta una finestra di race (B2 non offre qui scritture condizionali verificate). |
| 5 | Aggiornamento lento (56 s nel tuo log) | Ogni operazione Blob era serializzata da un lock globale | Rimosso: boto3 è thread-safe, 24 connessioni | Non misurabile senza B2 reale |
| 6 | `/health` e UI parlavano di Blob; errori storage come 500 | Residuo della versione precedente | `/health` mostra solo *nomi* di variabili mancanti, mai valori; errori storage → 502 leggibile; `storage_ok` in `/api/status` | Risolto |
| 7 | Mancavano funzioni indispensabili alla finalità (adeguamenti, non bug) | `fit_list` senza periodo; `fit_summary` senza percorso; i tool meteo restituivano JSON/XML grezzo da decine di migliaia di caratteri | `fit_list(since, until)`; `fit_summary.route` (≤ 8 waypoint, ricostruito una sola volta per i file già archiviati); **un** nuovo tool `weather_forecast` (compatto: 1,9 k caratteri contro 3,5 k grezzi nel test) | Realizzato e provato; vedi limiti §4 |

Già corretto nell'iterazione precedente: elenco «Dati salvati» della UI (data trattata come numero).

## 2. File

**Modificati:** `fitwx/core.py`, `fitwx/webapp.py`, `fitwx/webui.py`, `requirements.txt`, `.env.example`, `README.md`, `tests/test_local.py`.
**Creati:** `scripts/check_b2.py`, `scripts/migrate_vercel_blob_to_b2.py`, `scripts/requirements-migrate.txt`, `tests/test_storage_b2.py`, `tests/test_scripts.py`, `skill/fitwx-mcp-guide/{SKILL.md, references/tools.md, references/recipes.md, references/sources-and-caveats.md}`, `skill/fitwx-mcp-guide.skill`, questo report.
**Rimossi:** classe `VercelBlobs` (codice), `FitWxMCP/skill/` (vecchia Skill incompleta). L'app desktop `FitWxMCP` **non è stata modificata** (contiene ancora il difetto del punto 1).

## 3. Migrazione dello storage

- **B2** (API S3, bucket privato, credenziali solo da variabili d'ambiente): `put/get/list/delete` con timeout (5 s connessione, 45 s lettura), 4 tentativi, errori leggibili (`StorageError`), SHA-256 nei metadati verificato a ogni lettura, eliminazione di **tutte** le versioni (senza, B2 si limita a nascondere). Nessuna scadenza né cancellazione automatica. Compatibilità B2: checksum automatici di boto3 ≥ 1.36 disattivati e niente `delete_objects` (richiede un checksum); **non verificato su B2 reale** → usare `scripts/check_b2.py`.
- **Percorsi invariati**: id FIT, indice e riferimenti restano validi.
- **Dati esistenti su Vercel Blob**: non posso sapere se ce ne siano (nessun accesso). `scripts/migrate_vercel_blob_to_b2.py` è pronto: dry-run, non modifica/cancella il sorgente, idempotente, nessun conflitto sovrascritto, verifica SHA-256 e report, exit 0 solo se tutto verificato. Provato con sorgente su cartella verso S3 emulato; **la lettura dal vero Vercel Blob non è stata eseguita**. Non spegnere Vercel Blob prima del report «MIGRAZIONE VERIFICATA».

## 4. Funzioni meteo

| Fonte | Stato |
|---|---|
| LaMMA previsione e bollettino | Funzionano nel tuo log (passi 1–2 OK). Codice invariato. Output XML grezzo: nessuna vista compatta (schema non verificato). |
| meteoAM | Passo 3 OK nel tuo log. La normalizzazione di `weather_forecast` si basa sullo schema documentato da un client pubblico (non ufficiale) e su una risposta **simulata**: la prima risposta reale può rivelare differenze. |
| METAR/TAF | Passo 4 OK. Un risultato vuoto ora è `empty`. |
| CFR allerte (home) | Passo 5 OK (testo della pagina). |
| CFR/SIR stazioni | **Non funzionante per i dati live** (punto 1). |
| Registro SIR | Passo 7 OK (1405 stazioni): codice e dati **preservati**, non modificati. |

`weather_forecast`: previsione oraria (passo 1 h poi 3 h) e giornaliera in ora locale; temperatura, umidità, pressione, probabilità di pioggia, vento medio e direzione, condizione da icona; `kind` = previsione, `validated: false`; mancanti = `null` (provato: mai zero); marino vuoto = «non disponibile», non mare calmo. **Non disponibili alla fonte** (dichiarati nelle note): raffiche, millimetri di pioggia, temperatura percepita, nuvolosità in %.

**Copertura**: `weather_forecast`, `resolve_location`, `metar` accettano qualunque località/coordinate italiana (logica provata con geocoder simulato; **nessuna chiamata reale fuori Toscana**). LaMMA, CFR, SIR, province: solo Toscana, per natura delle fonti. Allerte e stazioni nazionali richiederebbero nuovi provider: **non implementato, attività separata**. Meteo **osservato** storico di un'attività passata: non disponibile (solo snapshot salvati o `sir_daily` giornaliero in Toscana).

## 5. I sette passaggi

Sequenza e integrazioni **invariate**. Novità: stato per passaggio (`ok`/`empty`/`error`), contatori `ok`, `empty`, `errors` nel riepilogo, `diagnostics` nel passo 6. Nota di compatibilità: `ok` ora conta i passaggi *con dati*; gli errori tecnici sono in `errors` (il booleano `ok` del singolo passaggio resta `true` per `ok` ed `empty`). Provato: 7/7 con dati; con CFR privo di tabelle → passo 6 `empty`, 0 errori, 6 ok.

## 6. Skill

Valida (`quick_validate`), descrizione 732 caratteri, tutti i tool citati esistono (controllo automatico), esempi di richieste coperti in `references/recipes.md`. **Non eseguita una valutazione di attivazione** (trigger) con un assistente reale.

## 7. Test

| Test | Esito |
|---|---|
| `tests/test_storage_b2.py` — 13 verifiche su S3 emulato (binari, paginazione >1000, versioni, alterazione rilevata, 20 thread, bucket errato, endpoint irraggiungibile) | ✅ |
| `tests/test_local.py` — 43 verifiche: sito, REST, auth, upload/duplicati/validità FIT, persistenza fra istanze, integrità SHA-256, percorso/backfill, periodo, `weather_forecast`, null≠0, 7 passaggi a 3 stati, diagnostica, MCP reale (token nel percorso e Bearer), errori leggibili, eliminazione | ✅ con mcp **2.3.0** e **1.30.0** |
| `tests/test_scripts.py` — `check_b2.py` e migrazione (dry-run, esecuzione, idempotenza, conflitto, sorgente intatto) su S3 emulato | ✅ |
| Interfaccia web pilotata con jsdom contro il server di prova (login, upload, aggiornamento in streaming con stato VUOTO, stazioni filtrate, snapshot) | ✅ |
| Deploy Vercel · connessione B2 reale · lettura Vercel Blob reale · fonti meteo reali (incl. non Toscana) · browser reale · collegamento da claude.ai · attivazione Skill | ❌ **non eseguiti** |

Regressioni nei test eseguiti: nessuna. Cambiamenti di comportamento da conoscere: geocoder senza preferenza toscana; semantica del contatore `ok`; `BLOB_*` non più letti.

## 8. Problemi non risolti

1. Dati live CFR/SIR per provincia (punto 1): serve l'output di `diagnostics` da un'esecuzione reale (oppure l'HTML grezzo della pagina) per individuare la fonte dei dati.
2. Compatibilità con B2 reale non verificata (usare `scripts/check_b2.py`).
3. Race dell'indice FIT fra istanze concorrenti (mitigata, non eliminata).
4. `fit_get_xml` rilegge l'intero XML a ogni pagina (costo di rete, non di token).
5. LaMMA non ha vista compatta; nessun meteo osservato storico; nessuna copertura nazionale per allerte/stazioni.
6. App desktop `FitWxMCP` non allineata.

## 9. Configurazione ancora necessaria

**Backblaze B2:** bucket privato; Application Key limitata al bucket (`readFiles`, `writeFiles`, `listFiles`, `deleteFiles`); endpoint e regione; opzionale: regola *Keep only the last version* per contenere lo spazio.
**Vercel:** variabili `MCP_TOKEN`, `B2_S3_ENDPOINT`, `B2_REGION`, `B2_BUCKET`, `B2_KEY_ID`, `B2_APPLICATION_KEY`; redeploy di produzione; (se il deploy rifiuta `maxDuration: 300`, usare 60); poi `/health`, login, `check_b2.py`, «Aggiorna ora».
**Migrazione (se hai dati):** `BLOB_READ_WRITE_TOKEN` + `--dry-run`, poi migrazione e controllo del report.
**Claude:** connettore con URL `…/mcp/<TOKEN>` e Skill `fitwx-mcp-guide.skill`.
