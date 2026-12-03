# Aggiornamento correttivo 1.1.2

Questa versione corregge il routing della 1.1.1. La rewrite globale verso `/api/index` faceva arrivare a Starlette il percorso di destinazione e poteva inviare le richieste web al mount MCP, che risponde `Unauthorized` senza Bearer token.

## Modifiche
- Aggiunto `index.py` nella root come entrypoint ASGI riconosciuto da Vercel.
- Rimossa la funzione `api/index.py`.
- Rimossa la rewrite globale da `vercel.json`: l'applicazione riceve il percorso originale (`/`, `/api/ui/`, `/api/dashboard`, `/mcp`).
- Impostato il limite `maxDuration` sulla funzione root.
- Versione web aggiornata a 1.1.2.

## Installazione
Estrai il pacchetto direttamente nella root del repository `fit-mcp`, sovrascrivendo i file. Verifica che `api/index.py` non esista più e che `index.py` sia nella root accanto a `webapp.py`. Non modificare le variabili d'ambiente. Esegui commit e push su `main`, quindi controlla i Runtime Logs del nuovo deployment.
