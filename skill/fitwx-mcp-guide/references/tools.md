# Tool realmente disponibili (32)

Tutte le risposte lunghe sono paginate: `content`, `total_chars`, `next_offset` → richiama con `offset=next_offset`.

## Attività (FIT archiviati)
| Tool | Uso |
|---|---|
| `fit_list(limit, sport, since, until)` | Attività archiviate, più recenti prima. `since`/`until` = date `AAAA-MM-GG` sull'inizio, estremi inclusi. |
| `fit_summary(fit_id)` | Sport, inizio (UTC), durata, distanza, velocità, FC, cadenza, dislivello (se il dispositivo li registra), dispositivo, **`route`** (start/end, bbox, ≤ 8 waypoint con orario UTC, n. punti GPS). |
| `fit_get_xml(fit_id, message, every_n, offset, max_chars)` | XML completo, una riga per messaggio. Filtra con `message` (`lap`, `session`, `record`…); `every_n` dirada. Solo per dettagli. |
| `fit_export_tcx(fit_id)` | TCX dell'attività (generato una volta e conservato). |
| `fit_import_base64(filename, data_base64)` | Carica un FIT piccolo (≤ ~3 MB). Per file grandi l'utente usa il sito. |
| `fit_delete(fit_id)` | Elimina FIT+XML+TCX. **Irreversibile: chiedi conferma.** |
| `storage_info()` | Stato dello storage, numero di file, indirizzo del sito per caricare FIT. |

Unità nel FIT: leggi sempre `units`; velocità in m/s (km/h = ×3,6; ritmo min/km = 1000/(v·60)), distanze in m, timestamp in UTC.

## Meteo compatto e fonti
| Tool | Uso |
|---|---|
| `weather_forecast(place, lat, lon, hours, from_time, to_time, include_marine, refresh)` | **Previsione meteoAM sintetica**: `daily` (min/max, prob. pioggia max, vento, condizioni) e `hourly` (colonne `local, temp_c, rh_pct, pmsl_hpa, rain_prob_pct, wind_kmh, wind_dir, condition`) in ora locale. Qualunque località italiana. |
| `resolve_location(place)` | Coordinate, provincia probabile, località LaMMA, `candidates` in caso di omonimie. |
| `weather_overview(place)` | Panoramica multi-fonte (testi grezzi troncati): usare solo se serve un quadro generale. |
| `sources_catalog(place)` / `download_location_data(place, sources, …)` | Scelta guidata di fonti da scaricare e salvare. |
| `weather_cache_list`, `weather_snapshot_get(key, history_index)` | Cosa è salvato; rilettura di snapshot (anche precedenti). |

## Fonti toscane (solo Toscana)
| Tool | Uso |
|---|---|
| `cfr_bulletin`, `cfr_read(url)` | Allerte e bollettini del Centro Funzionale; pagine collegate. |
| `province_stations(province, kinds, refresh, include_sir_registry)` | Ultimi dati delle stazioni della provincia. **Leggi `status`**: `ok` = dati; `empty` = acquisizione riuscita ma nessun dato (`diagnostics`, anagrafica SIR senza valori). |
| `province_update(province, place)` | Aggiornamento completo a 7 passaggi (stati per passaggio: `ok` / `empty` / `error`). Solo su richiesta. |
| `lamma_forecast`, `lamma_bulletin`, `lamma_locations`, `lamma_stations` | XML/CSV LaMMA grezzi (località, bollettino regionale, stazioni 30 min). |
| `sir_stations`, `sir_daily(station_id, year)`, `sir_network` | Anagrafica SIR (ID `TOS…`), serie **giornaliere**, reti con coordinate. |
| `metar(icao, kind)` | METAR/TAF aeroportuali (default LIRP, LIRQ, LIRS; altri ICAO italiani ammessi). |
| `lamma_catalog_search/dataset`, `download_resource` | Esplorazione Open Data per dataset non previsti. |

## Grezzi / pesanti (evitare)
`meteoam_forecast` (JSON grezzo), `lamma_sync_all`, `meteoam_sync`.
