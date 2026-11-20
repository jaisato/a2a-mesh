# Datos grabados

`world/world.json` es la instantánea de la red que sirven las herramientas de `mesh-tools` (`RecordedWorld`) hasta que la
PR 11 conecte las fuentes en vivo. La genera `scripts/build-world-snapshot.py` a partir de un checkout de rodalies-pulse
(P1) y es determinista: con las mismas entradas, el fichero no cambia.

```bash
uv run --frozen python scripts/build-world-snapshot.py --rodalies-pulse ../rodalies-pulse
```

El mismo script escribe los cinco escenarios de `evals/scenarios/` (formato `scenario.v1`), cuyo bloque `world` son las
respuestas de las herramientas para la incidencia de cada escenario.

## Procedencia: qué es real y qué es sintético

Solo los avisos `renfe-gtfs-rt` son datos reales. Todo lo demás es **sintético**: lo genera
`rodalies-pulse/scripts/generate_replay_data.py` con la semilla fija `20261113`, y las respuestas de las herramientas que
salen de ahí lo dicen en su campo `source` ("synthetic replay").

| Contenido | Origen | Notas |
|---|---|---|
| Incidencias `renfe-gtfs-rt` (`AVISO_5218xx`, `AVISO_525xxx`) | **Reales**: feed GTFS-Realtime de Renfe (`alerts.pb`) capturado el 12-11-2026 en `rodalies-pulse/ingestion-go/testdata/renfe_live_alerts.pb` | Solo entidades de Rodalies (`route_id` `51T…`); las entidades repetidas del mismo aviso se fusionan. Renfe marca como `es` tanto el texto castellano como el catalán: el segundo `es` se toma como `ca`. El feed no trae causa, efecto ni gravedad, así que quedan `UNKNOWN_*` |
| Incidencias `SYN-AVISO_5259xx` | **Sintéticas**: `rodalies-pulse/data/replay/service_alerts.jsonl` | El prefijo `SYN-` impide confundirlas con avisos reales de Renfe. Solo `RENFE_RODALIES` (los de TMB son del metro); `INFRASTRUCTURE` pasa a `TECHNICAL_PROBLEM`; sin efecto (`UNKNOWN_EFFECT`) |
| Estado y puntualidad por línea | **Sintéticos**: `trip_updates.jsonl` (13-11-2026, 07:51–19:13 UTC) | Reglas de rodalies-pulse: puntual si `SCHEDULED` y ≤ 180 s de retraso, grave si `CANCELED` o ≥ 900 s; `disrupted` por debajo del 60 % o con 3 eventos graves, `degraded` por debajo del 82 % o con aviso `WARNING`/`SEVERE`, en las últimas 3 horas |
| Meteorología | **Sintética**: `aemet_weather.jsonl` (4 estaciones con nombre de estación de AEMET, valores generados) | No son observaciones de AEMET. Las estaciones de cada línea salen de `stops.csv` (`weather_station_id`) |
| Líneas y paradas | **Sintéticas**: `rodalies-pulse/data/gtfs_rodalies/` (catálogo reducido de 9 líneas y 18 paradas) | Las líneas que citan los avisos reales y no están en el catálogo se responden como `known: false` |

La instantánea está fechada a `2026-11-13T19:15:00Z`; los avisos reales se capturaron la víspera y siguen activos en ella
(no tienen fin).

## Licencias y atribución

- Avisos GTFS-Realtime de Renfe (los únicos datos reales): **CC BY 4.0**. Fuente: Renfe Operadora, datos abiertos
  (`gtfsrt.renfe.com`).
- Los datos sintéticos no proceden de ningún tercero: los genera el repositorio rodalies-pulse.

No hay datos personales: los avisos son comunicados públicos de servicio y los eventos de viaje sintéticos no identifican
a nadie. El escenario `injection-r2n-airport` también es sintético; su dirección de correo usa el dominio reservado
`example.com`.
