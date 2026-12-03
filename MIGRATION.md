# Sostituzione file nella repository esistente

Estrai questo archivio **direttamente nella root** di `veronne2010/fit-mcp` e accetta la sostituzione dei file omonimi.

## Sostituire

- `index.html`
- `webapp.py`
- `fitwx_core.py`
- `requirements.txt`
- `pyproject.toml`
- `vercel.json`
- `api/router.py`

## Aggiungere

- `fitwx_platform.py`
- `api/__init__.py`
- `README.md`
- `.env.example`
- `.gitignore`
- `MIGRATION.md`

## Eliminare due vecchi entrypoint

Elimina `api/ui.py` e `api/mcp.py`: erano gli endpoint provvisori della migrazione precedente. Il pacchetto nuovo gestisce login, API e MCP dalla singola applicazione ASGI `api/router.py`; lasciare i vecchi entrypoint nella cartella `api/` può creare route Vercel concorrenti.

Non eliminare le variabili d'ambiente già configurate su Vercel. Non aggiungere `.env` al repository e non inserire segreti nei file.
