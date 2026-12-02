# Audit tecnico della migrazione FitWxMCP

## Componenti rilevati nel file originale

- Server MCP FastMCP con tool registrati dinamicamente dalla lista `TOOLS`.
- Due risorse MCP: `fit://list` e `fit://{fit_id}/xml`.
- Prompt MCP `analizza_allenamento`.
- Servizio FIT: importazione, deduplicazione SHA-256, conversione XML, riepilogo,
  estrazione XML filtrata/paginata, esportazione TCX ed eliminazione.
- Servizio meteo: LaMMA, cataloghi CKAN, meteoAM, SIR Toscana, CFR Toscana,
  METAR/TAF NOAA e cache con TTL/fallback stale.
- UI Tkinter, configurazione JSON locale, log su file e watcher inbox.

## Dipendenze infrastrutturali non trasferibili direttamente

`Store` usa SQLite con WAL e file locali. `FitService` salva FIT/XML/TCX in
percorsi locali e memorizza tali percorsi nel DB. `Weather.fetch` legge e scrive
snapshot tramite `Path`. Il watcher controlla una directory locale ogni tre
secondi. Questi comportamenti non sono persistenti né affidabili su Vercel
Functions.

## Decisione database

Neon PostgreSQL è la scelta raccomandata per Vercel. SQLite locale non offre
persistenza condivisa tra istanze serverless. Neon deve usare connessioni pooled
per ridurre il costo di connessione. I dati binari voluminosi non vanno conservati
come file nel filesystem temporaneo; è preferibile object storage con chiavi
persistite in Neon.

## Rischi e verifiche

- `t_download_resource` e `t_cfr_read` accettano URL: mantenere la protezione SSRF
  originale e verificare ogni redirect/host.
- `t_fit_import_base64` richiede limiti severi di dimensione e validazione del FIT.
- `lamma_sync_all`, `meteoam_sync` e `province_update` possono superare la durata
  massima di una singola funzione: non esporli come job lunghi sincroni senza
  una strategia asincrona.
- Isolare i dati per utente/tenant se il servizio viene condiviso.
- Il token bearer va confrontato in modo sicuro e mai registrato nei log.
- Verificare compatibilità della versione FastMCP scelta con Streamable HTTP su
  Vercel prima di dichiarare Claude supportato.

## Stato

Questo audit e lo scaffold sono la prima tranche. Nessun tool viene dichiarato
operativo sulla nuova infrastruttura finché non supera test d'integrazione.
