# Aggiornamento correttivo 1.1.1

Questa versione corregge i due errori emersi nei log Vercel:

- Il lifespan MCP viene eseguito sull'app Starlette originale, prima del wrapper `TokenMiddleware`. Il wrapper ASGI non possiede `.router`.
- La creazione delle tabelle Neon è serializzata con `pg_advisory_xact_lock`, anche tra istanze/serverless processi differenti.
- L'entrypoint Vercel è `api/index.py`, convenzionale; rimosso `tool.vercel.entrypoint` personalizzato dal `pyproject.toml`.

## Sostituire

- `webapp.py`
- `fitwx_platform.py`
- `pyproject.toml`
- `vercel.json`
- `README.md`

## Aggiungere

- `api/index.py`

Non cambiare le variabili d'ambiente. Mantieni gli altri file già presenti.

## Rimozione entrypoint precedenti

Se sono ancora presenti, elimina `api/ui.py` e `api/mcp.py` (erano gli endpoint provvisori precedenti). Non eliminare `api/router.py` né `api/__init__.py`.
