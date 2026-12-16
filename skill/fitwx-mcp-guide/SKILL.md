---
name: fitwx-mcp-guide
description: Come usare il connettore MCP "FitWx" (fit-meteo) per organizzare uscite sportive in base al meteo, partendo dalle attività FIT già archiviate. Usa questa skill quando l'utente chiede che tempo fa o farà (oggi, domani, weekend) in una località italiana, quale giorno o ora è meglio per correre, pedalare o uscire, di confrontare giorni, se pioverà durante un'uscita, previsioni lungo il percorso di un'attività, di analizzare le sue ultime attività, oppure allerte, stazioni e livelli dei fiumi in Toscana. Vale anche in inglese (plan a run or ride around the weather, my last activities, Tuscany weather alerts), anche se il connettore non è nominato. Evita di chiedere di nuovo file FIT già archiviati e limita il consumo di token.
---

# FitWx: uscite sportive + meteo

Il connettore archivia le attività dell'utente (FIT → riepilogo, XML, TCX) e scarica il meteo. Serve a **non ricaricare i FIT** e a **non sprecare token**: usa sempre i risultati sintetici.

I nomi dei tool possono avere un prefisso (es. `fit-meteo:fit_list`). Elenco reale in `references/tools.md`; flussi per le richieste tipiche in `references/recipes.md`; affidabilità delle fonti in `references/sources-and-caveats.md`.

## Regole d'oro

1. **Attività prima di tutto.** Per qualunque domanda sulle attività: `fit_list` (filtri `sport`, `since`, `until`) → `fit_summary(id)`. Non chiedere di nuovo un FIT: sono già archiviati. Se `fit_list` è vuoto, chiedi all'utente di caricarlo dal sito del connettore (URL in `storage_info`).
2. **Meteo = `weather_forecast`.** È la vista compatta (oraria + giornaliera, ora locale, qualunque località italiana o lat/lon). Non usare `meteoam_forecast`/`lamma_forecast` (testo grezzo enorme) se non per debug o per il bollettino LaMMA.
3. **Pochi dati, mirati.** Mai `fit_get_xml` intero: serve solo per dettagli (`message="lap"`, oppure `record` con `every_n` alto). Non riportare l'intera traccia GPS né coordinate precise dell'utente (casa/partenza) se non richiesto.
4. **Previsione ≠ osservazione.** meteoAM/LaMMA sono previsioni (campo `kind`); CFR/SIR/METAR sono osservazioni; il CFR è *non validato*. Dillo, con fonte e orario (`fetched_at`, `reference`). `stale: true` = ultima copia salvata, non lettura nuova.
5. **Dato mancante ≠ zero.** `null` significa "non fornito". Il servizio meteo **non dà raffiche, millimetri di pioggia, temperatura percepita né copertura nuvolosa in %** (la condizione viene dall'icona; la probabilità di pioggia non è una quantità). Non inventarli e dichiaralo quando servono alla decisione.
6. **`status: "empty"` non è un errore.** `province_stations` o l'aggiornamento possono riuscire tecnicamente senza dati: riferiscilo come "nessun dato disponibile", mai come "0 pioggia/nessuna stazione attiva".
7. **Sicurezza.** Allerte e livelli dei fiumi: dati non validati, solo orientativi; per decisioni di sicurezza rimanda ai canali ufficiali (Protezione Civile / CFR).
8. **Azioni pesanti solo se richieste:** `province_update`, `lamma_sync_all`, `meteoam_sync`, `fit_delete` (irreversibile: chiedi conferma).

## Flusso standard per "esco domani/nel weekend?"

1. `fit_list(limit=10)` (+ `fit_summary` di 1–3 attività) per capire sport, distanze, durate e ritmi abituali dell'utente.
2. `weather_forecast(place, hours=…)` oppure `from_time`/`to_time` (ISO, ora locale se senza offset). Per più giorni una sola chiamata (`hours` fino a 240) e confronta `daily`.
3. Valuta con i criteri dell'utente; in assenza usa le soglie orientative di `references/recipes.md` e dichiarale come tali.
4. Rispondi: **consiglio** (giorno/fascia) → motivi con numeri chiave → limiti (dati assenti, incertezza) → eventuale allerta CFR (`cfr_bulletin`, solo Toscana).

## Meteo lungo un percorso

`fit_summary(id).route` contiene inizio, fine, riquadro e ≤ 8 waypoint con orario. Scegli 2–3 punti (inizio, metà, fine) e chiama `weather_forecast(lat, lon, from_time, to_time)` per la finestra in cui l'utente intende uscire. È la **previsione sullo stesso percorso nel futuro**, non il meteo che c'era durante l'attività passata (vedi caveat).

## Copertura

`weather_forecast` e `metar` accettano località/coordinate italiane qualunque. LaMMA, CFR, SIR e province sono **solo Toscana** (`province_stations`, `cfr_bulletin`, `lamma_*`). Fuori Toscana non esistono allerte né stazioni in questo connettore: dillo, non estrapolare. Se `location.ambiguous` è vero, mostra i `candidates` o chiedi la provincia.

## Errori frequenti

| Sintomo | Cosa fare |
|---|---|
| `fit_summary` id inesistente | rifai `fit_list` e usa un id valido |
| `weather_forecast` → `available: false` | nessuna serie per quelle coordinate: prova località vicina o lat/lon; dillo |
| `warning` / `stale` | riporta che la fonte era irraggiungibile e i dati sono di `fetched_at` |
| Risposta con `next_offset` | contenuto troncato: leggi oltre solo se serve; altrimenti dichiaralo |
| Storage non disponibile (502) | problema temporaneo del connettore: riprova una volta, poi riferiscilo |
