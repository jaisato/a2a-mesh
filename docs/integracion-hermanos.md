# Integración con los proyectos hermanos (perfil `siblings`)

El perfil `siblings` conecta la malla con tres proyectos del portafolio que corren en este mismo equipo, cada uno con sus
propios comandos:

| Hermano | Qué aporta | Dónde escucha | Adaptador de la malla |
|---|---|---|---|
| P1 `rodalies-pulse` | estado, puntualidad, meteorología e incidencias de Rodalies (API de solo lectura, sin autenticación) | `127.0.0.1:18085` | `a2a_mesh.adapters.rodalies` (mundo vivo de `mesh-tools` y `mesh-intake`) |
| P2 `legacy-to-ai` | tickets de soporte (`POST /internal/v1/support-tickets`, PR #33 de ese repositorio) | `127.0.0.1:18081` | `services/ops-agent/internal/tickets/legacy.go` (`MESH_TICKET_PORT=legacy-to-ai`) |
| P4 `pregunta-dades` | métricas gobernadas por MCP 2026-07-28 (`list_metrics`, `query_metric`) | `127.0.0.1:18084` | `a2a_mesh.adapters.pregunta_dades` (dos herramientas más en `mesh-tools`) |

Sin el perfil, la malla funciona igual que siempre: sin red, con el mundo grabado y el almacén de tickets propio
([ADR-0008](adr/0008-adaptadores-a-hermanos-tras-puertos.md)). La CI nunca levanta ni necesita a los hermanos.

Los tres publican sus puertos solo en el `127.0.0.1` del equipo, donde un contenedor no llega. El perfil crea una red
propia, `siblings` (`10.217.61.0/29`, puerta de enlace `10.217.61.1`), a la que solo se unen `ops-agent`
(`10.217.61.2`), `mesh-tools` (`10.217.61.3`) y `mesh-intake` (`10.217.61.4`), y añade `siblings-relay`: un proceso en la
red del equipo que escucha **solo** en `10.217.61.1` y reenvía una conexión al mismo puerto de `127.0.0.1` únicamente si
la dirección de origen está en la lista de ese puerto. Ningún servicio del perfil publica puertos. La subred está fuera
de los rangos que Docker reparte por defecto (`172.17–31.x`, `192.168.x`) y de la NAT de WSL; si choca con una red
tuya, cámbiala a la vez en `compose.siblings.yaml` y en `src/a2a_mesh/relay.py` (un test comprueba que coinciden).

| Puerto | Hermano | Quién puede usarlo |
|---|---|---|
| 18081 | `legacy-to-ai` | `ops-agent` |
| 18084 | `pregunta-dades` | `mesh-tools` |
| 18085 | `rodalies-pulse` | `mesh-tools` y `mesh-intake` |

### Qué protege el relé y qué no

- **Protege** de los demás contenedores del equipo: cualquiera puede llegar a `10.217.61.1` (es una dirección del
  equipo), pero el relé cierra la conexión antes de tocar al hermano si su origen no es el de la tabla para ese puerto.
  Tampoco escucha en `docker0` ni en `0.0.0.0`, y rechaza arrancar con otra dirección o con orígenes fuera de la red.
  Como mucho 32 conexiones a la vez; una conexión sin tráfico durante 120 s en cualquier sentido se cierra.
- **No protege** de lo que corra dentro de un contenedor permitido: un `mesh-tools` comprometido llegaría a P1 y a todo
  P4, incluido `POST /oauth/demo-token`, que no pide credenciales; un `ops-agent` comprometido, a toda la aplicación de P2
  (aunque su API interna sigue exigiendo el token de servicio). Cada conexión reenviada llega al hermano desde
  `127.0.0.1`, así que un hermano que confíe en el loopback confía en esos tres contenedores. Tampoco protege de alguien
  con root en el equipo o con `NET_ADMIN` en la red `siblings`, que podría hacerse pasar por una de esas direcciones.
- **Más fuerte** sería que cada hermano escuchara en un socket Unix dentro de un volumen compartido solo con el
  contenedor que lo usa: sin puertos TCP ni listas de direcciones. Hoy ninguno de los tres lo ofrece.

## 1. Arrancar cada hermano con sus propios comandos

Cada bloque se ejecuta en el clon de ese hermano. Si otra sesión ya tiene ese hermano levantado, no hace falta repetirlo.

**P1 `rodalies-pulse`** (su `README.md`, sección de arranque local; por defecto `INGESTION_MODE=replay`, datos
sintéticos):

```sh
cd ~/projects/rodalies-pulse
make up
make smoke
curl -fsS http://127.0.0.1:18085/health   # espera "warehouse_ready": true
```

Hasta que existen sus marts *gold*, la API responde 503; la malla lo trata como `gold_not_ready` y `siblings-check` se
salta la comprobación.

**P2 `legacy-to-ai`** (su `README.md`, «Native Docker» e «Internal support tickets»). La API de tickets llegó con su PR
#33 (`02703fe` en `origin/main`); el clon tiene que incluirla:

```sh
cd ~/projects/legacy-to-ai
git merge-base --is-ancestor 02703fe HEAD && echo "tiene la PR #33"
make bootstrap        # añade SUPPORT_TICKETS_SERVICE_TOKEN a .env.local si falta; conserva los secretos existentes
make local-core-up    # el comercio y su CDC, sin los servicios de IA
make seed             # tenants demo «a» y «b»; credenciales en .local/credentials/demo.json
make local-check
```

**P4 `pregunta-dades`** (su `README.md`, «Entorno Local Docker Multi-Réplica»):

```sh
cd ~/projects/pregunta-dades
make local-up
make local-check      # /ready y /health en http://127.0.0.1:18084
```

## 2. El token de servicio y el tenant de P2

La malla abre los tickets con el token dedicado de P2 (64 caracteres hexadecimales que genera su `make bootstrap`) en el
tenant demo «a». Desde el clon de la malla:

```sh
cd ~/projects/a2a-mesh
make bootstrap
install -d -m 700 .local/siblings
(umask 077; sed -n 's/^SUPPORT_TICKETS_SERVICE_TOKEN=//p' ../legacy-to-ai/.env.local > .local/siblings/p2-service-token)
printf 'MESH_LEGACY_TENANT_ID=%s\n' "$(python3 -c 'import json; print(json.load(open("../legacy-to-ai/.local/credentials/demo.json"))["accounts"]["a.admin"]["tenantId"])')" >> .env.local
```

El token solo viaja como fichero secreto de Compose (`/run/secrets/p2_service_token`); `ops-agent` lo lee al arrancar y
nunca lo registra. Si se regenera en P2, vuelve a copiarlo y recrea `ops-agent` (`make up-siblings`).

## 3. Un token de demostración de P4

P4 emite tokens RS256 locales con `POST /oauth/demo-token` mientras su `app_env` no sea `production`. El rol
`public_analyst` tiene `metrics:read` y el tenant `cat-transit-public`, que es el `X-Tenant-Id` que envía la malla por
defecto (`MESH_P4_TENANT_ID`):

```sh
cd ~/projects/a2a-mesh
(umask 077; curl -fsS -X POST http://127.0.0.1:18084/oauth/demo-token -H 'Content-Type: application/json' \
  -d '{"role":"public_analyst","ttl_seconds":3600}' \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)["access_token"])' > .local/siblings/p4-token)
```

Caduca en una hora (como mucho 86400 s con `ttl_seconds`). `mesh-tools` relee el fichero en cada llamada: para renovarlo
basta con repetir el comando, sin reiniciar nada. La PR 9 sustituye esta fuente `static` por credenciales de cliente de
Keycloak detrás de la misma interfaz (`TokenSource`).

## 4. Levantar el perfil y comprobarlo

```sh
cd ~/projects/a2a-mesh
make up-siblings
make siblings-check
```

`make siblings-check` sondea primero los tres hermanos solo con lecturas (`GET /health` de P1 y P4, y la búsqueda de P2
de un `external_ref` que no existe, que debe dar 404). Si alguno no responde, no está listo o falta la configuración de
los pasos 2 y 3, escribe `SKIP siblings-check: …` y sale con 0. Si responden, comprueba la malla y un éxito se ve así:

```text
siblings: rodalies-pulse, legacy-to-ai and pregunta-dades answer read-only probes
mesh-tools: R1 degraded from rodalies-pulse; 25 P4 metrics
card signature verifies with a2a-sdk (kid …)
request without A2A-Version refused with -32009
ops-agent: ticket 3f0c…-… opened once in legacy-to-ai (OPEN), found by its external_ref
mesh-intake: 5 P1 incidents have their workflow (AVISO_525910, …)
```

- `mesh-tools` contesta `get_line_status` desde P1 (`source: rodalies-pulse`) y ofrece y contesta `list_metrics` de P4.
- `ops-agent` propone el ticket de la fixture y lo abre dos veces con una aprobación de test (la de `make keys`): un solo
  ticket en P2, con `port: legacy-to-ai`, que la búsqueda de P2 devuelve. **Escribe un ticket sintético en el tenant
  «a» de P2**, siempre el mismo (la `dedupe_key` es fija), así que repetir la comprobación no crea otro.
- `mesh-intake` ha entregado a `diagnosis-agent` cada incidencia de P1 de las últimas 12 horas
  (`MESH_RODALIES_MAX_AGE_MINUTES`): cada una tiene su workflow `incident-<hash>` en Temporal. Si P1 no tiene ninguna
  reciente (su *replay* las fecha al generarlo), lo dice y no falla.

Con el perfil levantado, `make check` también abre su ticket en P2. Para ver el ticket desde P2:

```sh
curl -fsS -G http://127.0.0.1:18081/internal/v1/support-tickets \
  -H "Authorization: Bearer $(cat .local/siblings/p2-service-token)" \
  --data-urlencode "tenant_id=$(sed -n 's/^MESH_LEGACY_TENANT_ID=//p' .env.local)" \
  --data-urlencode "external_ref=<external_ref que imprime make check>"
```

`make down-siblings` para el perfil entero (también `mesh-intake`, `siblings-relay` y la red `siblings`; `make down` no
conoce esa red). Los hermanos siguen como estaban.

## Qué hace cada adaptador

- **P1, mundo vivo** (`MESH_WORLD=rodalies-pulse`, `MESH_RODALIES_URL`): `GET` sin redirecciones, 5 s de tiempo máximo,
  4 MiB como mucho por respuesta y modelos estrictos (tipos, enumeraciones, longitudes y listas acotadas). Cualquier otra
  cosa es un error de herramienta con un código fijo (`gold_not_ready`, `unreachable`, `malformed_response`,
  `response_too_large`, …): el LLM nunca ve el texto de P1, salvo el resumen recortado de cada aviso, que viaja como dato
  no confiable. `get_line_status` solo lee el mart de líneas (`alert_on_record` dice si la línea tiene un aviso guardado,
  sea de cuando sea); `get_active_incidents` cuenta como activos los avisos detectados en los últimos
  `MESH_RODALIES_MAX_AGE_MINUTES` (720 por defecto) y nunca uno fechado más de 5 minutos en el futuro. En producción
  `mesh-tools` solo sirve este mundo; el grabado sigue siendo solo para `local` y `test`.
- **P1, incidencias** (`mesh-intake`): cada aviso pasa a `incident.v1` con el `alert_id` como id, su línea, su parada si
  cabe en el contrato, efecto `UNKNOWN_EFFECT` (P1 no lo da) y la descripción etiquetada `ca` (P1 no dice el idioma; los
  avisos de Renfe le llegan en ca o es y su *replay* está en ca). Causas: `WEATHER`, `TECHNICAL_PROBLEM`, `STRIKE`,
  `ACCIDENT` y `OTHER_CAUSE` pasan igual; `INFRASTRUCTURE` (señalización, catenaria) es `TECHNICAL_PROBLEM`; cualquier
  otra, `UNKNOWN_CAUSE`. Gravedad: `INFO`, `WARNING` y `SEVERE` igual; otra, `UNKNOWN_SEVERITY`. Un aviso que el
  contrato no admite se descarta. Usa la misma ventana que el mundo vivo y envía como mucho 20 por sondeo y
  `MESH_INTAKE_MAX_PER_HOUR` (60) por hora, las más antiguas primero; la deduplicación es la del workflow (`incident-<hash del id>`) más un conjunto local acotado. Sin `MESH_ENV` (producción) solo reenvía si P1
  dice `ingestion_mode: live`: su *replay* es sintético y no debe abrir incidencias reales.
- **P2, tickets**: `POST /internal/v1/support-tickets` con `Idempotency-Key` = `dedupe_key`, así la idempotencia de P2 y
  su deduplicación por contenido coinciden; envía el tenant, el contenido, el `sub` del aprobador (`approved_by`) y el
  SHA-256 del token de aprobación (`approval_ref`), nunca el token. 201/200 → `ticket-ref.v1` con el estado en minúsculas
  y `port: legacy-to-ai`; 409 → `ticket_conflict`; 5xx, 429 y tiempos agotados → `ticket_store_unavailable`
  (reintentable); 400, 401, 404 (tenant desconocido) o una redirección → `ticket_port_unavailable`. La regla del `jti`
  de [ADR-0006](adr/0006-agente-de-operaciones-determinista.md) se cumple en local antes de llamar (tabla
  `legacy_used_jti` en Postgres, o en memoria con `MESH_ENV=local|test`).
- **P4, métricas**: con `MESH_P4_URL`, `mesh-tools` añade `list_metrics` y `query_metric` (argumentos acotados: como
  mucho 6 métricas, 4 dimensiones, 5 filtros y 50 filas pedidas). Cada llamada abre una conexión sin estado con
  `MCP-Protocol-Version: 2026-07-28`, el token y `X-Tenant-Id`; una respuesta de más de 1 MiB se corta
  (`response_too_large`) y un 401 o 403 es `token_rejected` (renueva el token del paso 3). Las respuestas se resumen antes de llegar al LLM: sin
  SQL, parámetros ni ids de traza, como mucho 25 métricas o 20 filas de 12 campos escalares y textos recortados. El tope
  de 4 llamadas extra del grafo sigue igual: son herramientas más entre las que elegir, no más llamadas.
- **`find_similar_tickets`** sigue devolviendo una lista vacía, y lo dice: P2 indexa productos y pedidos
  (`ProjectionService`, `SourceSearchService`) y su PR #33 no añadió los tickets a la búsqueda; solo se abren y se leen
  por referencia.
