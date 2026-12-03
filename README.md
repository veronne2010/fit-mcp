# FitWxMCP Web 1.1.0 — Vercel + Neon + Object Storage

Conversione web del progetto FitWxMCP 1.0.0. Mantiene la UI e il motore originale (FIT → XML/TCX; LaMMA, meteoAM, SIR, CFR, NOAA/METAR/TAF e cataloghi CKAN) e sostituisce la persistenza locale con:

- **Neon PostgreSQL**: indice FIT, riepiloghi, cache meteo, storico snapshot, impostazioni e log.
- **Neon Object Storage compatibile S3**: file FIT, XML, TCX e contenuti grezzi della cache meteo.
- **Vercel Python ASGI**: interfaccia web, API e trasporto MCP Streamable HTTP sulla stessa origine.

Il filesystem locale è usato esclusivamente come area temporanea durante l'elaborazione. Non è considerato persistente.

## File del pacchetto

- `index.html`: interfaccia web originale.
- `webapp.py`: API web, autenticazione, endpoint meteo/FIT e server MCP.
- `fitwx_core.py`: motore FitWxMCP originale.
- `fitwx_platform.py`: adattatori PostgreSQL e S3.
- `api/router.py` + `api/index.py`: router ASGI e entrypoint Python convenzionale Vercel.
- `pyproject.toml`, `requirements.txt`, `vercel.json`: runtime e deploy.

## Deploy su Vercel

1. Estrai il contenuto dello ZIP **direttamente nella root** della repository `veronne2010/fit-mcp` (l’archivio non crea una sottocartella wrapper). Segui anche `MIGRATION.md`: indica i file da sostituire/aggiungere e i due vecchi entrypoint da eliminare (`api/ui.py` e `api/mcp.py`).
2. Prima di confermare le modifiche, conserva i valori delle variabili già impostate nel progetto Vercel. Il pacchetto usa gli stessi nomi: `DATABASE_URL`, `FITWX_STORAGE_BUCKET`, `AWS_ENDPOINT_URL_S3`, `AWS_REGION`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `UI_USERNAME`, `UI_PASSWORD_HASH`, `UI_SESSION_SECRET`, `FITWX_MCP_TOKEN`.
3. Verifica che `FITWX_STORAGE_BUCKET` sia il bucket privato già creato (`fitmcp-files`) e che le credenziali S3 abbiano accesso a quel bucket.
4. Fai commit e push su `main` da GitHub Desktop. Vercel avvierà il deploy.
5. L’entrypoint usa `api/index.py`, il percorso standard delle Python Functions Vercel; non è richiesto un entrypoint personalizzato in `pyproject.toml`. La creazione dello schema Neon è protetta da un advisory lock PostgreSQL, così le istanze serverless non tentano di creare contemporaneamente gli stessi tipi/tabella.

Al primo avvio, il backend crea automaticamente le tabelle `fitwx_fit`, `fitwx_cache`, `fitwx_cache_history`, `fitwx_settings` e `fitwx_logs` in Neon. Non serve eseguire SQL manualmente.

**Non inserire segreti nel repository** e non sostituire i valori Vercel con quelli segnaposto di `.env.example`.

## Limite upload su Vercel Hobby

L'importazione dal browser è limitata a **4 MB per file** per restare sotto il limite di payload delle funzioni Vercel. I file FIT e i relativi XML/TCX vengono poi archiviati in Object Storage. Il limite riguarda il trasferimento browser → funzione, non la capacità del bucket.

## Endpoint

- Dashboard: `/`
- Stato/login/logout: `/api/ui/`
- API FIT: `/api/fit`, `/api/fit/{id}`, `/api/fit/{id}/xml`, `/api/fit/{id}/tcx`
- API meteo: `/api/weather/...`
- Impostazioni: `/api/settings`
- Log persistenti: `/api/logs`
- MCP Streamable HTTP: `/mcp`

Il login web usa `UI_USERNAME`, `UI_PASSWORD_HASH` e `UI_SESSION_SECRET`. MCP usa separatamente `FITWX_MCP_TOKEN` come Bearer token. Non sono credenziali intercambiabili.

## Verifiche dopo il deploy

1. Apri `/` e accedi.
2. Controlla che la dashboard carichi i contatori senza errori.
3. Importa un file `.FIT` di dimensioni inferiori a 4 MB; verifica riepilogo, XML e download TCX.
4. Ricarica la pagina e controlla che il file sia ancora presente: i metadati sono su Neon e gli oggetti nel bucket.
5. Prova una fonte meteo; poi verifica la cache e lo storico snapshot.
6. Verifica `/mcp` con un client MCP che invii `Authorization: Bearer <FITWX_MCP_TOKEN>`.

## Note operative

- Il backend non usa SQLite né dipende dalla persistenza di `/tmp`.
- Le impostazioni e i log applicativi sono persistiti in PostgreSQL.
- Le richieste meteo continuano a dipendere dalla disponibilità dei portali esterni; i dati già scaricati restano nella cache Object Storage.
- Vercel può sospendere o ricreare le istanze: non vengono avviati watcher permanenti o processi in background.
