# Fonti, validità e limiti

| Fonte | Tipo | Copertura | Note |
|---|---|---|---|
| meteoAM (via `weather_forecast`) | **Previsione** di modello, non validata | Italia (coordinate qualsiasi) | Passo orario poi 3 h. Niente raffiche, mm, temperatura percepita, nuvolosità %. `rain_prob_pct` = probabilità, periodo non specificato. Endpoint non ufficiale: può cambiare. |
| LaMMA (`lamma_*`) | Previsione / bollettino | Toscana | Output XML grezzo: nessuna vista compatta disponibile. |
| METAR/TAF (`metar`) | Osservazione / previsione aeroportuale | ICAO italiani | Solo aeroporti; poche ore di storico. |
| CFR (`cfr_*`, `province_stations`) | Osservazioni/allerte **non validate** | Toscana | Pagine web, struttura soggetta a cambiamenti: se `status="empty"` non c'è dato (non zero). |
| SIR (`sir_*`) | Anagrafica + serie **giornaliere** | Toscana | `sir_daily` dà aggregati giornalieri, non orari. |

## Meteo di un'attività passata
Il connettore **non conserva uno storico orario** del meteo osservato. Opzioni oneste, dalla migliore:
1. `weather_cache_list` / `weather_snapshot_get(key, history_index)` se esistono snapshot salvati attorno alla data (province, bollettini, meteoAM).
2. `sir_daily` per la stazione più vicina (Toscana): min/max/pioggia **del giorno**.
3. Altrimenti di' che il meteo di quel momento non è recuperabile; non ricostruirlo dal ricordo o dalla previsione attuale.

## Qualità del dato nelle risposte
Indica sempre: fonte, tipo (previsione/osservazione), orario di acquisizione o di riferimento, e se non validato. Distingui "dato non disponibile" (`null`, `status: empty`, `available: false`) da "valore zero".
