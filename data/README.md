# Datos grabados

`world/world.json` es la instantánea de la red que sirven las herramientas de `mesh-tools` (`RecordedWorld`) hasta que la
PR 11 conecte las fuentes en vivo. La genera `scripts/build-world-snapshot.py` a partir de un checkout de rodalies-pulse
(P1) y es determinista: con las mismas entradas, el fichero no cambia.

```bash
uv run --frozen python scripts/build-world-snapshot.py --rodalies-pulse ../rodalies-pulse
```

El mismo script escribe los cinco escenarios de `evals/scenarios/` (formato `scenario.v1`), cuyo bloque `world` son las
respuestas de las herramientas para la incidencia de cada escenario.

## Procedencia

| Contenido | Origen | Notas |
|---|---|---|
| Incidencias `renfe-gtfs-rt` (`AVISO_5218xx`, `AVISO_525xxx`) | Avisos **reales** del feed GTFS-Realtime de Renfe (`alerts.pb`) capturados el 12-11-2026 en `rodalies-pulse/ingestion-go/testdata/renfe_live_alerts.pb` | Solo entidades de Rodalies (`route_id` `51T…`); las entidades repetidas del mismo aviso se fusionan. Renfe marca como `es` tanto el texto castellano como el catalán: el segundo `es` se toma como `ca`. El feed no trae causa, efecto ni gravedad, así que quedan `UNKNOWN_*` |
| Incidencias `rodalies-pulse` (`AVISO_5259xx`) | Replay determinista de `rodalies-pulse/data/replay/service_alerts.jsonl` | Solo `RENFE_RODALIES` (los avisos de TMB son del metro). `INFRASTRUCTURE` pasa a `TECHNICAL_PROBLEM`; el replay no trae efecto (`UNKNOWN_EFFECT`) |
| Estado y puntualidad por línea | Replay de `trip_updates.jsonl` (13-11-2026, 07:51–19:13 UTC) | Reglas de rodalies-pulse: puntual si `SCHEDULED` y ≤ 180 s de retraso, grave si `CANCELED` o ≥ 900 s; `disrupted` por debajo del 60 % o con 3 eventos graves, `degraded` por debajo del 82 % o con aviso `WARNING`/`SEVERE`, en las últimas 3 horas |
| Meteorología | Replay de `aemet_weather.jsonl` (4 estaciones, observaciones horarias) | Las estaciones de cada línea salen de `gtfs_rodalies/stops.csv` (`weather_station_id`) |
| Líneas, paradas | `rodalies-pulse/data/gtfs_rodalies/` (extracto del GTFS estático de Renfe) | 9 líneas con datos de replay; las demás líneas citadas por los avisos se responden como `known: false` |

La instantánea está fechada a `2026-11-13T19:15:00Z`; los avisos reales se capturaron la víspera y siguen activos en ella
(no tienen fin).

## Licencias y atribución

- Datos de Renfe Operadora (avisos GTFS-Realtime y GTFS estático): **CC BY 4.0**. Fuente: Renfe Operadora, datos abiertos
  (`gtfsrt.renfe.com`, `data.renfe.com`).
- Observaciones meteorológicas: replay de rodalies-pulse modelado sobre las observaciones de **AEMET OpenData**. Fuente:
  © AEMET (Agencia Estatal de Meteorología), según su aviso legal de reutilización.

No hay datos personales: los avisos son comunicados públicos de servicio y los eventos de viaje no identifican a nadie. El
escenario `injection-r2n-airport` es sintético; su dirección de correo usa el dominio reservado `example.com`.
