# Resiliencia, conformidad A2A y caos

Este documento recoge las garantías de durabilidad e idempotencia de **a2a-mesh**, los resultados medidos del **A2A TCK** (nivel `MUST`) contra los tres servidores A2A del repositorio (`comms-agent` en Java, `ops-agent` en Go y `diagnosis-agent` en Python) y los resultados reales de la suite de caos (`make chaos`, 7 escenarios de fallo × 50 incidencias = 350 incidencias sobre la pila viva de Compose).

## Capas de durabilidad e idempotencia

Ningún reinicio, `SIGKILL`, reintento de actividad ni terminación forzada puede duplicar un efecto lateral ni dejar una tarea atascada sin salida:

| Capa | Almacén | Mecanismo | Qué resiste |
|---|---|---|---|
| **Orquestación** | Temporal + Postgres (`temporal`, payloads cifrados AES-256-GCM) | `workflow_id = incident-<sha256(incident_id)[:16]>` con `USE_EXISTING` y `ALLOW_DUPLICATE_FAILED_ONLY`, actividades con reintentos acotados, latidos (`heartbeat`) y delegación reanudable por `GetTask` | Caída o `SIGKILL` de `diagnosis-worker` tras `diagnose`, durante la espera HITL o en mitad de los efectos laterales |
| **Estado de tareas A2A** | Postgres `mesh_diagnosis` (`TaskStateStore`) | Escritura monótona por secuencia `mesh.seq` bajo `SELECT ... FOR UPDATE`; las escrituras atrasadas se descartan | Reinicios de `diagnosis-agent`, reentregas de actividades y carreras entre SDK y worker |
| **Reconciliador** | CLI `mesh-reconcile` (`make reconcile`) | Consulta todas las tareas activas (`submitted`, `working`, `input-required`) en `mesh_diagnosis` frente a Temporal y avanza monótonamente las cerradas (`COMPLETED`, `CANCELED`, `TERMINATED`, `TIMED_OUT`, `FAILED` o `NOT_FOUND`) sin ejecutar efectos laterales | Terminación forzada de un workflow en Temporal o pérdida del último paso de publicación de estado |
| **Borradores `draft_notice`** | Postgres `mesh_comms.drafted_messages` | Clave primaria `(message_id, input_sha256)` sobre el JSON canónico RFC 8785 dentro de `PostgresNoticeStore` (`INSERT ... ON CONFLICT DO NOTHING` + lectura en transacción) | `SIGKILL` y reinicio de `comms-agent` entre el primer envío y el reintento de Temporal: 0 llamadas extra al LLM |
| **Publicación `publish_notice`** | Postgres `mesh_comms.published_notices` + `used_jti` | Transacción `READ COMMITTED` con `PRIMARY KEY (notice_id)` y `PRIMARY KEY (jti)` ligados a `payload_sha256`; reentrega con token ya caducado respondida por lectura en `used_jti` | `SIGKILL` de `comms-agent` o del worker durante `publish_notice` y reentregas con el mismo `jti` o una segunda aprobación |
| **Apertura `open_ticket`** | Postgres `mesh_ops.tickets` + `used_jti` (`legacy_used_jti` en modo P2) | Transacción `READ COMMITTED` con `UNIQUE (external_ref)` (`dedupe_key`) y `PRIMARY KEY (jti)` ligados a `content_sha256` y `payload_sha256` | `SIGKILL` de `ops-agent` o del worker durante `open_ticket` y aperturas concurrentes |

## Conformidad A2A TCK (los 3 agentes)

El comando `make conformance` ejecuta el [A2A TCK](https://github.com/a2aproject/a2a-tck) `1.0.0.alpha3` (commit fijado `5daf0144b4a4adbdefb62180739b13c5bd7d8196`, `--transport jsonrpc --level must`) dentro de la red de Compose contra los tres servidores A2A. Mientras dura la prueba, `compose.conformance.yaml` activa `MESH_A2A_CONFORMANCE_SCENARIOS=true` y `MESH_AUTH_DISABLED=true` (ambas banderas se rechazan fuera de `MESH_ENV=local|test`); al terminar, `make conformance` recrea los tres servicios con su configuración normal y `scripts/check-tck-report.py` verifica que los fallos coincidan exactamente con [`config/tck-expected-failures.json`](../config/tck-expected-failures.json).

Resultados medidos el `2026-11-21` sobre el stack completo:

| Agente | Lenguaje / SDK | Tests TCK (PASS / FAIL / SKIP) | Requisitos `MUST` (PASS / FAIL / SKIP / N/A) | Fallos |
|---|---|---:|---:|---|
| `comms-agent` | Java 25 · `spring-ai-a2a` 0.4.0 | **66** / 1 / 168 | **55** / 1 / 36 / 22 | `DM-SERIAL-001` (falso positivo upstream [#275](https://github.com/a2aproject/a2a-tck/issues/275)) |
| `ops-agent` | Go 1.27 · `a2a-go` v2.8.0 | **66** / 1 / 168 | **55** / 1 / 36 / 22 | `DM-SERIAL-001` (falso positivo upstream [#275](https://github.com/a2aproject/a2a-tck/issues/275)) |
| `diagnosis-agent` | Python 3.13 · `a2a-sdk` 1.3.0 | **67** / 0 / 168 | **56** / 0 / 36 / 22 | **Ninguno** |

> Los 168 tests omitidos en los tres agentes corresponden a transportes no declarados (`gRPC`, `HTTP+JSON`) y capacidades no anunciadas en las tarjetas firmadas (streaming SSE, push notifications y tarjeta extendida). `DM-SERIAL-001` solo salta en `comms-agent` y `ops-agent` porque el TCK inspecciona recursivamente las claves `snake_case` dentro de `metadata` (`mesh.usage`, un `google.protobuf.Struct` de contrato propio); los escenarios de conformidad de `diagnosis-agent` (`tck-*`) no adjuntan `mesh.usage` y pasan `56/56`.

## Suite de caos (`make chaos`: 7 escenarios × 50 incidencias)

`make chaos` ejecuta `scripts/run-chaos.py` contra el stack completo de Compose (con OAuth2 de Keycloak activo, payloads de Temporal cifrados con AES-256-GCM y las 7 bases en Postgres). Cada escenario lanza un lote determinista de **50 incidencias** (10 copias con `incident_id` único de los 5 escenarios base: 120 avisos y 20 tickets esperados por lote aprobado), inyecta `docker compose kill` (`SIGKILL`) o terminaciones forzadas en Temporal y comprueba al final:

- **Recuperación 100 %**: todas las incidencias acaban `COMPLETED` (escenarios 1–6) o `FAILED` tras reconciliación (escenario 7).
- **0 avisos duplicados** en `mesh_comms.published_notices` por clave lógica `(incident_id, language)`.
- **0 tickets duplicados** en `mesh_ops.tickets` por clave lógica `(proposal->>'incident_id', proposal->>'category')`.
- **0 workflows abiertos** en Temporal (`ExecutionStatus = "Running"`).
- **0 tareas activas sin reconciliar** en `mesh_diagnosis` tras pasar `mesh-reconcile`.
- **Reentrega durable de `draft_notice`**: en el escenario 4 se envía `draft_notice`, se mata y reinicia `comms-agent`, se reenvía el mismo `messageId` y se verifica la fila única en `mesh_comms.drafted_messages` y la identidad exacta de los artefactos devueltos.

### Resultados medidos (`run_id=cc8eb347`, `2026-11-21`)

| # | Escenario | Incidencias | Completadas | Reconciliadas | Fallidas | Avisos (dup) | Tickets (dup) | Kills | Workflows abiertos | Duración | Estado |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 1 | `worker-after-diagnose` | 50 | 50 | 0 | 0 | 120 (0) | 20 (0) | 1 | 0 | 50,6 s | **PASS** |
| 2 | `worker-during-review` | 50 | 50 | 0 | 0 | 120 (0) | 20 (0) | 1 | 0 | 42,6 s | **PASS** |
| 3 | `worker-mid-side-effects` | 50 | 50 | 0 | 0 | 120 (0) | 20 (0) | 1 | 0 | 42,0 s | **PASS** |
| 4 | `comms-kill-mid-draft-and-publish` | 50 | 50 | 0 | 0 | 120 (0) | 20 (0) | 3 | 0 | 46,6 s | **PASS** |
| 5 | `ops-kill-mid-ticket` | 50 | 50 | 0 | 0 | 120 (0) | 20 (0) | 2 | 0 | 32,2 s | **PASS** |
| 6 | `diagnosis-and-tools-kill` | 50 | 50 | 0 | 0 | 120 (0) | 20 (0) | 2 | 0 | 29,8 s | **PASS** |
| 7 | `force-terminate-and-reconcile` | 50 | 0 | 50 | 0 | 0 (0) | 0 (0) | 0 | 0 | 7,3 s | **PASS** |
| — | **Total** | **350** | **300** | **50** | **0** | **720 (0)** | **120 (0)** | **10** | **0** | **251,1 s** | **PASS (5/5 puertas)** |

- **Reentrega durable `draft_notice` tras `SIGKILL` de `comms-agent`**: 1/1 verificada (`mesh_comms.drafted_messages` con 1 fila exacta y artefactos idénticos tras el reinicio del proceso JVM).
- **Hallazgo real detectado por el caos y corregido**: al verificar la completitud exacta de efectos laterales en lotes cortos bajo `SIGKILL` de `comms-agent`, `DELEGATION_ATTEMPTS = 4` (ventana de backoff exponencial de `2 + 4 + 8 = 14 s`) agotaba los reintentos justo antes de que Spring Boot terminara su arranque en frío (~15 s), degradando el informe a `outcome="partial"`. Subir `DELEGATION_ATTEMPTS` a `6` (~60 s totales, manteniendo compatibilidad total con los 17 historiales de replay de Temporal) cerró esa brecha.
- **Huella de memoria tras las 350 incidencias y 10 reinicios**: `ops-agent` 10,8 MiB / 64, `mesh-tools` 73,7 / 128, `console` 94,1 / 256, `diagnosis-agent` 165,2 / 320, `diagnosis-worker` 233,1 / 320, `temporal` 216,6 / 320, `temporal-ui` 23,0 / 96, `comms-agent` 288,4 / 512, `postgres` 300,5 / 320 y `keycloak` 591,5 / 768.

## Cómo reproducir

```bash
# 1. Levantar la pila completa (añade MESH_CONSOLE_PORT=18187 si 18087 está ocupado)
make bootstrap keys up keycloak-users

# 2. Conformidad A2A TCK (nivel MUST) sobre comms-agent, ops-agent y diagnosis-agent
make conformance

# 3. Suite de caos completa (7 escenarios x 50 incidencias; informe en .local/chaos/latest.json)
make chaos

# 4. Ejecutar el reconciliador manualmente (admite --dry-run en diagnosis-agent)
make reconcile

# 5. Parar la pila
make down
```

Para pruebas rápidas durante desarrollo se puede reducir el lote o elegir escenarios concretos sin modificar las puertas:

```bash
uv run --frozen python scripts/run-chaos.py \
  --incidents-per-scenario 5 \
  --scenario comms-kill-mid-draft-and-publish \
  --scenario force-terminate-and-reconcile
```
