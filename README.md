# FitWxMCP — Vercel + Neon

> **Stato: scaffold con autenticazione UI implementata; server MCP ancora in migrazione.** `/api/mcp` continua a restituire HTTP 501 fino al completamento del repository persistente e del trasporto MCP. Non configurarlo ancora in Claude come servizio operativo.

## Componenti

- Vercel: hosting della UI statica e delle Python Functions.
- Neon PostgreSQL: database persistente (schema applicativo da migrare).
- UI: login amministratore singolo con password PBKDF2-HMAC-SHA256 e sessione firmata HMAC in cookie `HttpOnly`, `Secure`, `SameSite=Strict`, durata 8 ore.
- MCP: endpoint separato, protetto dal token Bearer `FITWX_MCP_TOKEN`.

L'autenticazione UI **non** autentica né abilita l'endpoint MCP. Non condividere `FITWX_MCP_TOKEN` con gli utenti della dashboard.

## Configurare Neon

1. Apri [Neon Console](https://console.neon.tech/) e crea un progetto, ad esempio `fitwx-mcp`.
2. Scegli una regione vicina al deployment Vercel (per esempio una regione europea, se disponibile per il tuo account) e crea il progetto con database e ruolo predefiniti.
3. Nel progetto premi **Connect**. Seleziona branch `main`, database e ruolo.
4. Lascia attivo **Connection pooling** e copia la stringa: l'hostname deve contenere `-pooler`. È la stringa da usare per il traffico delle Vercel Functions.
5. In Vercel, apri il progetto → **Settings → Environment Variables** e aggiungi `DATABASE_URL` con la stringa copiata, per gli ambienti Production e Preview (e Development se necessario).
6. Conserva la stringa diretta (senza `-pooler`) solo se in futuro servirà per migrazioni o operazioni amministrative che richiedono una connessione diretta. Non inserirla nel frontend.
7. Non eseguire ancora migrazioni SQL: lo schema definitivo verrà prodotto quando sarà completata la conversione di `Store` e dei servizi originali.

La connessione contiene la password del ruolo PostgreSQL: trattala come un segreto, non inserirla nel repository e non incollarla in chat. Se viene esposta, reimposta la password del ruolo da Neon e aggiorna Vercel.

## Configurare il login UI

Genera un hash password localmente dalla root del progetto:

```bash
python scripts/hash_password.py
```

Lo script chiede la password due volte e stampa `UI_PASSWORD_HASH=...`. Non salva la password in un file. Scegli una password lunga almeno 14 caratteri.

Genera un segreto sessione indipendente:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

In Vercel → **Settings → Environment Variables**, imposta:

- `UI_USERNAME`: nome utente amministratore (ad esempio `admin`)
- `UI_PASSWORD_HASH`: valore completo generato dallo script
- `UI_SESSION_SECRET`: segreto appena generato
- `FITWX_MCP_TOKEN`: token Bearer MCP casuale e distinto
- `DATABASE_URL`: stringa pooled Neon

Per generare il token MCP:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Dopo aver salvato le variabili, fai un nuovo deploy. Aprendo il dominio Vercel vedrai la pagina di login. La sessione dura 8 ore e il cookie è inviato solo via HTTPS. Per cambiare password, rigenera `UI_PASSWORD_HASH` e ridistribuisci.

## API UI

- `GET /api/ui`: restituisce lo stato della sessione.
- `POST /api/ui` con `{"action":"login","username":"...","password":"..."}`: autentica e imposta il cookie.
- `POST /api/ui` con `{"action":"logout"}`: elimina il cookie.

La UI è attualmente un guscio autenticato, non una dashboard meteo completa. Non contiene ancora rate limiting distribuito: per pubblicarla su larga scala va aggiunto un limite tentativi persistente (ad esempio su Neon o un servizio dedicato) e, se necessario, autenticazione multiutente.

## File originale

`fitwx_mcp_original.py` conserva il server desktop di partenza. La UI Tkinter, il watcher della cartella inbox e le operazioni basate su percorsi locali non possono essere trasferiti direttamente in una funzione serverless.

## Neon Object Storage (private bucket)

The project includes a server-side S3 adapter for the private Neon bucket
`fitmcp-files` in `app/storage/neon_object_storage.py`. It uses path-style S3
addressing and short-lived presigned download URLs. The adapter is not exposed
to browser JavaScript.

Configure these Vercel Environment Variables from Neon Console → Connect →
Storage (S3 client / Parameters):

- `FITWX_STORAGE_BUCKET=fitmcp-files`
- `AWS_ENDPOINT_URL_S3` = branch-specific storage endpoint copied from Neon
- `AWS_REGION=eu-central-1` for AWS Europe Central 1 (Frankfurt)
- `AWS_ACCESS_KEY_ID` = Neon token ID (`nak_live_...`)
- `AWS_SECRET_ACCESS_KEY` = Neon S3 secret (`nsk_live_...`)

Create a Neon credential with both `storage:read` and `storage:write` scopes.
The secret is shown once; store it in Vercel and do not commit it to Git. The
endpoint and credentials must belong to the same Neon project/branch. After
adding or changing variables, redeploy the Vercel project.

Adapter API: `upload_bytes`, `upload_fileobj`, `download_bytes`, `delete_object`,
`object_exists`, and `presigned_download_url`. The original FIT/weather services
still require the remaining persistence migration before all tools use this
adapter end-to-end.
