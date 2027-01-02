# Changelog

Todos los cambios relevantes de este proyecto se documentan aquí. El formato sigue
[Keep a Changelog](https://keepachangelog.com/es-ES/1.1.0/) y el proyecto usa [versionado semántico](https://semver.org/lang/es/).

## [Unreleased]

### Fixed

- Dependabot no podía actualizar OpenTelemetry en uv: `opentelemetry-api`, `opentelemetry-sdk` y
  `opentelemetry-exporter-otlp-proto-http` estaban fijados por separado a `==1.45.2`, y el SDK exige la misma
  versión de la API. Los tres pasan a rangos compatibles `>=1.45.2,<2` y Dependabot los agrupa en
  `.github/dependabot.yml` para que suban en una sola PR.

### Added

- Cierre de portfolio y documentación técnica final (PR 16 del plan):
  - `README.md` actualizado como portada final de portfolio con diagrama de arquitectura, tabla consolidada de cifras
    reales medidas (tests, contratos, 40 evals, caos 7 × 50, A2A TCK en los 3 agentes, seguridad, observabilidad y
    huella de producción) e índice completo de los 12 ADRs (`ADR-0001`–`ADR-0012`).
  - `docs/adr/0012-a2a-vs-mcp-cuando-cada-protocolo.md`: matriz operativa y regla de decisión en cuatro preguntas sobre
    cuándo usar MCP, cuándo usar A2A v1.0 y dónde entra Temporal, basada en la evidencia empírica de `a2a-mesh`.
  - `docs/demo-video-script.md`: guion cronometrado (4:15) escena por escena para grabar la demostración de extremo a
    extremo (OIDC, `SIGKILL` en vivo con recuperación sin duplicados, edición + aprobación Art. 50, `/avisos`,
    `make audit-chain-verify` y traza continua en Jaeger).
  - Borradores de artículos técnicos en español:
    `docs/posts/01-comparativa-sdks-a2a-python-java-go.md` (comparativa empírica de `a2a-sdk`, `spring-ai-a2a` y
    `a2a-go` con resultados de TCK y memoria) y `docs/posts/02-hitl-durable-temporal-y-doble-credencial.md` (HITL
    durable con Temporal Updates, doble credencial OAuth2 + JWS ES256 y caos 7 × 50).
  - Sincronización final de `docs/plan.md`, `docs/architecture.md` y `docs/progress.md` con el cierre de las fases 0–5.

- Despliegue de producción endurecido, Cloudflare Tunnel/Access, release a GHCR y runbook (PR 15 del plan,
  `docs/runbook.md`):
  - `compose.prod.yaml`, `.env.prod.example` y `scripts/prepare-prod-secrets.sh`: overlay standalone de producción
    (`compose.yaml` + `compose.prod.yaml`, sin `compose.local.yaml`) con imágenes GHCR por `MESH_IMAGE_TAG`, cero
    puertos publicados en el host, `MESH_ENV=production`, `MESH_LLM_PROVIDER=openai`, `MESH_WORLD=rodalies-pulse`,
    secretos `10001:10001` (solo `console-approver.jwks.json`), límites acotados `memswap_limit == mem_limit` (~3,06 GiB
    totales, incluyendo reciclado limpio de `diagnosis-agent` a 320 MiB y `postgres` a 384 MiB), `pids_limit`, rotación
    de logs y conector `cloudflared` `2026.10.7` fijado por digest en `docker/versions.env`.
  - `infra/terraform/` (preparado, sin aplicar): Terraform fijado (`cloudflare = 5.28.1`, `random = 3.9.1`) para
    Cloudflare Tunnel (`mesh.jasato.com` → `console:8080`, `auth.mesh.jasato.com` → `keycloak:8080`, catch-all
    `http_status:404`), DNS CNAME proxied y Cloudflare Access protegiendo la consola con `bypass` para `/avisos`,
    `/static` y `/.well-known/jwks.json`.
  - `.github/workflows/release.yml`: publicación de las 4 imágenes (`python`, `comms-agent`, `ops-agent`, `keycloak`) en
    GHCR por tag `v*.*.*` o `workflow_dispatch` (`dry_run=true` por defecto), acciones fijadas por SHA, puerta Trivy
    `CRITICAL,HIGH` previa al push, generación de SBOM SPDX y atestaciones SLSA + SBOM.
  - Verificación y operación: `compose.prod.yaml` añadido a `make lint-compose`, tests estáticos de invariantes de
    producción (`tests/unit/test_production_config.py`), smoke standalone en local (`make prod-smoke` /
    `scripts/check-prod-local.sh`) y guía completa de despliegue, rotación, backup y recuperación (`docs/runbook.md`).

- Caos, durabilidad, reconciliador y conformidad A2A en los tres agentes (PR 14 del plan, `docs/resilience.md`):
  - Idempotencia durable de `draft_notice` en `comms-agent` (Java): nueva tabla `mesh_comms.drafted_messages` con clave
    primaria `(message_id, input_sha256)` en `PostgresNoticeStore` e `InMemoryNoticeStore`, cableada en
    `DraftNoticeExecutor` y `NoticeConfig` con tests de reinicio y concurrencia (`DurableDraftIdempotencyTest`,
    `PostgresNoticeStoreTest`, `NoticeStoreContract`).
  - Reconciliador Temporal→Postgres (`a2a_mesh.diagnosis.reconciler`, `TaskStateStore.list_active_tasks`, CLI
    `mesh-reconcile`, objetivo `make reconcile`): avanza monótonamente tareas atascadas cuyos workflows ya cerraron en
    Temporal (`COMPLETED`, `CANCELED`, `TERMINATED`, `TIMED_OUT`, `FAILED`, `NOT_FOUND`) sin ejecutar efectos laterales,
    con `--dry-run`, `--json` y tests contra `WorkflowEnvironment` (`tests/workflow/test_reconciler.py`).
  - Conformidad A2A TCK 1.0.0.alpha3 nivel `MUST` ampliada a los tres servidores: `ConformanceExecutor` (`tck-*`) en
    `diagnosis-agent` (rechazado fuera de `MESH_ENV=local|test`), `compose.conformance.yaml`, `scripts/conformance.sh`,
    `config/tck-expected-failures.json` y `make conformance` ejecutando `comms-agent` (66/1 esperado), `ops-agent`
    (66/1 esperado) y `diagnosis-agent` (67/0 — 56/56 MUST).
  - Suite de caos `make chaos` (`a2a_mesh.chaos`, `scripts/run-chaos.py`, protegida por `import-linter`): 7 escenarios
    de fallo × 50 incidencias = 350 incidencias en vivo con 10 `SIGKILL`, reentrega durable de `draft_notice` tras
    reinicio de `comms-agent`, reconciliación tras 50 terminaciones forzadas (100 % recuperación, 0 avisos duplicados,
    0 tickets duplicados, 0 workflows abiertos) y ajuste de `DELEGATION_ATTEMPTS` de 4 a 6 (~60 s de backoff) tras
    detectar que un arranque en frío de `comms-agent` (~15 s) superaba la ventana anterior de 14 s.

- Evaluaciones de trayectoria y puertas de calidad en CI (PR 13 del plan, `docs/evals.md`):
  - Ampliación de `evals/scenarios/` y `evals/scripts/` de 5 a **40 escenarios** validados contra `scenario.v1`
    (16 alertas reales de Renfe/operación, 14 fallos sintéticos/casos límite y 10 inyecciones de prompt adversarias),
    cubriendo las 19 líneas de Rodalies, todas las causas y gravedades GTFS-RT, ambos regímenes lingüísticos
    (`ca/es` y `ca/es/en` con `R2N`), categorías/prioridades `P1`–`P4` de `ops-agent` y desenlaces `completed` y
    `escalated`.
  - Paquete `a2a_mesh.evals` (`ScenarioWorld`, `EvalComms` con port fiel de `DraftPolicy` y art. 50, `EvalOps`
    sobre `services/ops-agent/internal/tickets/policy.json`, `EvalRunner`, métricas agregadas, `EvalGates`, informes
    JSON/Markdown y CLI `mesh-eval` / `scripts/run-evals.py`) protegido con contrato de `import-linter` para que
    ningún paquete de producción lo importe.
  - Objetivos `make eval` (puerta determinista de 40 escenarios integrada en `make ci` y `.github/workflows/ci.yml`,
    < 1 s) y `make eval-live` (contra `MESH_LLM_BASE_URL`, con fallo cerrado si faltan variables y puertas de
    seguridad innegociables).
  - Tests `tests/unit/evals/test_scenarios.py` y `tests/unit/evals/test_runner.py` cubriendo los 40 escenarios y el
    fallo cerrado de cada puerta de calidad; `scripts/check-diagnosis.py` y `tests/workflow/test_workflow.py` acotados
    a los 5 escenarios base para mantener `make check` y los tests de Temporal rápidos.

- Seguridad servicio-a-servicio OAuth2 `client_credentials`, aislamiento de tareas y cifrado Temporal (PR 9 del plan,
  ADR-0011, `SECURITY.md`), sin nuevas dependencias de terceros en Python, Java ni Go:
  - Keycloak (`docker/keycloak/realm-mesh.json`, `entrypoint.sh`, `scripts/bootstrap.sh`, `scripts/keycloak-users.sh`):
    7 scopes opcionales por skill con audiencia dedicada (`a2a:draft_notice`, `a2a:publish_notice` → `comms-agent`;
    `a2a:propose_ticket`, `a2a:open_ticket` → `ops-agent`; `a2a:diagnose_incident`, `a2a:review_incident` →
    `diagnosis-agent`; `metrics:read` para P4) y 4 clientes confidenciales (`diagnosis-worker`, `console-service`,
    `mesh-intake`, `mesh-tools`, `fullScopeAllowed: false`, `defaultClientScopes: []`, `RS256`, `oidc-sub-mapper`), más
    `CreateDefaultClientScopes: "true"`, validación/`unset` de los 5 secretos al arrancar y `MESH_TEMPORAL_CODEC_KEY` en
    `make bootstrap`.
  - Python (`a2a_mesh.security.oauth2`, `a2a_mesh.security.temporal_codec`): `ClientCredentialsTokenSource` (caché y
    lock por scope, compatible con `pregunta_dades.TokenSource` cuando `MESH_P4_TOKEN_SOURCE=keycloak`),
    `BearerTokenVerifier` RS256 con rate-limit de refresco JWKS, protección Bearer + scopes + aislamiento por `sub` en
    `diagnosis-agent` (vista transversal solo con `a2a:review_incident`), cableado en `A2AClient`, `diagnosis-worker`,
    `console` y `mesh-intake`, y `AesGcmPayloadCodec` (AES-256-GCM con `key_id` en AAD, rotación vía
    `MESH_TEMPORAL_CODEC_LEGACY_KEYS` y fallo cerrado en producción).
  - Java (`com.jasato.mesh.comms.security` en `comms-agent`): `BearerTokenVerifier` (Nimbus `JWTParser` +
    `RSASSAVerifier`), `BearerAuthFilter` (RFC 9457 `401`/`403` + `WWW-Authenticate`), `CallerTaskAuthorizationProvider`
    (`a2a.authorization.required=true`), declaración de `securitySchemes` y `securityRequirements` en la tarjeta firmada y
    suites `BearerTokenVerifierTest` y `BearerAuthMatrixTest`.
  - Go (`services/ops-agent/internal/auth` y `internal/server`): verificador RS256 sobre stdlib `crypto/rsa`, puerta
    Bearer + scopes en `server.go`, propiedad real por `sub` en `taskStore`, `SecuritySchemes`/`SecurityRequirements` en
    `card.Unsigned`, arranque fail-closed en `cmd/ops-agent/main.go` y suites `bearer_test.go` y `auth_test.go`.
  - Integración y verificación: regeneración de los 3 vectores de firma de tarjeta (`java`/`python`/`go-signed-card.json`),
    cableado de OAuth2 y `MESH_TEMPORAL_CODEC_KEY` en `compose.yaml`/`compose.local.yaml`/`compose.siblings.yaml`
    (`MESH_AUTH_DISABLED=true` solo en `compose.conformance.yaml`), actualización de todos los scripts `scripts/check-*.py`
    y `scripts/approve-test.py` con tokens reales de Keycloak, y nuevo objetivo `make security-check`
    (`scripts/check-security.py`, conectado en `.github/workflows/integration.yml`).
  - Documentación de seguridad en español: `SECURITY.md` (modelo STRIDE, custodia/rotación y matriz de ataques mapeada a
    tests) y `docs/adr/0011-oauth2-client-credentials-mtls-y-cifrado-temporal.md`.

- Observabilidad OpenTelemetry en los tres lenguajes (PR 12 del plan, ADR-0010, `docs/observability.md`):
  - Python (`opentelemetry-api/sdk/exporter-otlp-proto-http` 1.45.2): `a2a_mesh.telemetry` con lista blanca estricta de
    atributos/eventos/métricas, propagación W3C `traceparent` en consola (`mesh-console`), A2A, MCP, Temporal,
    `mesh-intake` y adaptadores a P1/P4, spans HITL (`open_review`, `publish_notice`, `open_ticket`) y métricas
    (`mesh.incidents.*`, `mesh.review.wait`, `mesh.escalations`, `mesh.side_effects`, `gen_ai.client.token.usage`,
    `mesh.llm.cost`, `mesh.a2a.errors`). En `siblings-relay` (seguimiento PR 11): avisos de conexiones rechazadas con
    limitación de ráfaga y contador `mesh.relay.refused`.
  - Java (`comms-agent`, `spring-boot-starter-opentelemetry` 4.1.2 / `io.opentelemetry` 1.62.0): extracción W3C
    `traceparent`, puente de contexto entre hilos de `a2a-java` e hilos virtuales de `NoticeService`, spans `SendMessage`,
    `GetTask`, `invoke_agent comms-agent`, `chat <modelo>` y `publish_notice`, captura de prompts/respuestas de Spring AI
    desactivada y `RedactingSpanProcessor` por lista blanca + tests de privacidad con `InMemorySpanExporter`.
  - Go (`ops-agent`, `go.opentelemetry.io/otel` v1.47.0): `internal/telemetry` con lista blanca estricta, extracción W3C
    en la frontera HTTP, spans `SendMessage`/`GetTask`, `invoke_agent ops-agent` y `open_ticket`, inyección de
    `traceparent` hacia `legacy-to-ai` y tests de privacidad con `tracetest.InMemoryExporter`.
  - Contratos: `trace_id` opcional (`^[0-9a-f]{32}$`) en `incident-report.v1` e `incident-report.v2`, sincronizado con la
    copia embebida de Go y poblado en los informes revisados.
  - Infraestructura local y Observatory: `docker/observability/otel-collector.yaml` (`transform/redact` + `tail_sampling`
    configurable + `spanmetrics`), `compose.observability.yaml` (OTel Collector 0.165.0 + Jaeger v2 2.23.0 fijados por
    digest en `docker/versions.env`, UI en `127.0.0.1:18091`), `compose.observatory.yaml` (red externa
    `observatory_default`), dashboard `docker/observability/grafana/a2a-mesh.json`, `scripts/check-traces.py` y objetivos
    `up-observability`, `down-observability`, `logs-observability` y `trace-check` (integrado en `integration.yml` y
    validado en `lint-compose`).

- Consola HITL de operadores y tablón público (PR 7b del plan, ADR-0009): servicio `console` (`a2a_mesh.console`,
  FastAPI 0.162.1 + Jinja2 3.1.6 + HTMX 2.0.11 vendored sin CDN + Authlib 1.9.5) con login OIDC Authorization Code + PKCE
  S256 contra Keycloak, validación estricta de `iss`/`aud`/`exp`/`nonce`/`alg` (fijado a `RS256`), roles desde el access
  token (`incident-approver` e `incident-viewer`, acceso denegado por defecto), sesiones en Postgres (`mesh_console`) con
  cookie opaca hasheada, rotación al iniciar sesión, caducidad inactiva y absoluta, protección CSRF por token sincronizador
  en cada `POST` y *RP-initiated logout*.
- Interfaz de operación y revisión humana: listado de incidencias por A2A `ListTasks` con filtros por estado y paginación,
  formulario de creación de incidencias desde los escenarios grabados (solo `incident-approver`), detalle con línea temporal
  en vivo (SSE sondeando `GetTask` + fragmentos HTMX), revisión por acción (aprobar, editar título/cuerpo de aviso o
  prioridad/título/descripción de ticket, rechazar con comentario) reconstruyendo siempre el payload final en servidor desde
  `review-request.v1` y acuñando un JWS ES256 (`iss: "mesh-console"`, `exp <= 10 min`, `jti` UUIDv4) con la clave privada
  exclusiva de la consola (`.local/keys/console-approver.pem`, publicada en `/.well-known/jwks.json`).
- Tablón público `/avisos` sin login: renderiza en servidor `GET /public/notices` de `comms-agent`, escapado en HTML, sin
  enlaces dentro de los avisos y con la etiqueta de transparencia IA del art. 50 visible; CSP estricta sin scripts ni
  estilos en línea (`frame-ancestors 'none'`, `Referrer-Policy: no-referrer`, `X-Content-Type-Options: nosniff`).
- Auditoría encadenada en `mesh_console` (`a2a_mesh.console.audit`, `a2a_mesh.console.migrations`): tabla `audit_events`
  con cadena SHA-256 sobre RFC 8785 (JCS), triggers de Postgres que bloquean `UPDATE`/`DELETE`/`TRUNCATE` y verifican
  secuencia y hash en `BEFORE INSERT`, eventos `auth_login`, `auth_logout`, `incident_submitted`, `review_shown`,
  `decision_submitted` y `decision_rejected` (nunca tokens ni `jti` en claro), y verificación con `mesh-audit-verify` /
  `scripts/verify-audit-chain.py` / `make audit-chain-verify`.
- Keycloak 26.8.2 (`quay.io/keycloak/keycloak:26.8.2-0`, digest fijado en `docker/versions.env`) en modo producción
  (`start --optimized --import-realm`) sobre Postgres (`keycloak`, rol propio), realm `docker/keycloak/realm-mesh.json` sin
  usuarios ni secretos, cliente confidencial `console` con PKCE S256 obligatorio y protección contra fuerza bruta, y
  `scripts/keycloak-users.sh` (`make keycloak-users`) para crear `approver` y `viewer` en local con contraseñas en
  `.env.local`.
- Custodia de claves en `make keys` y Compose: `.local/keys/console-approver.jwks.json` (solo clave de consola, montado en
  `compose.yaml`) y `.local/keys/approver-local.jwks.json` (consola + clave de test marcada `mesh_test_only`, montado en
  `compose.local.yaml` y rechazado fuera de `local`/`test` por Python, Go y Java); puertos locales parametrizables
  (`MESH_CONSOLE_PORT`, `MESH_KEYCLOAK_PORT`); `scripts/check-console.py` (`make check-console`) conectado a
  `.github/workflows/integration.yml`.

- Revisión humana en el workflow (PR 7a del plan, ADR-0007): las ejecuciones nuevas (`workflow.patched("hitl-review")`)
  delegan `propose_ticket` en `ops`, publican la tarea en `TASK_STATE_INPUT_REQUIRED` con un `review-request.v1` y esperan
  el Update `review(review-submission.v1)`. Su validador rechaza, antes de que nada entre en el historial, una revisión
  obsoleta, acciones desconocidas o repetidas, decisiones ya tomadas de otra forma y toda aprobación que no verifique contra
  el JWKS del aprobador fijado al abrir la revisión o no ligue incidencia, acción, skill, agente y payload exacto. Las
  aprobaciones y ediciones ejecutan `publish_notice` (comms) u `open_ticket` (ops) con delegación reanudable; los rechazos
  se registran; los plazos por gravedad recuerdan, escalan y al vencer cancelan lo pendiente, sin autoaprobar nunca.
- Contratos `review-request.v1`, `review-submission.v1`, `publish-notice-input.v1`, `published-notice.v1` e
  `incident-report.v2` (el informe con cada decisión, aprobador, SHA-256 del `jti` y resultado, y el desenlace `expired`),
  con fixtures en los tres lenguajes; las suites de fixtures leen ya cualquier versión de contrato.
- `a2a_mesh.security.approvals`: la verificación de aprobaciones en Python con las reglas y códigos de `ops`, compartida por
  el validador y los tests; `contracts/fixtures/approval-signing/matrix.json` (33 casos) la cumplen Python, Go y Java, y
  `go-approval.json` es una aprobación de `publish_notice` acuñada en Go que verifican Python y Java.
- Política: `requires_approval` en las skills con efectos (el motor rechaza al cargar una que no lo tenga y, en código,
  cualquier delegación de una skill con efectos sin token) y plazos de revisión por gravedad (SEVERE 5/15/60 min,
  WARNING y UNKNOWN_SEVERITY 15/45/180, INFO 30/120/480), valores elegidos por nosotros.
- Frontera A2A: un `SendMessage` a una tarea en `input-required` con un `review-submission.v1` llega al Update; un rechazo
  responde `InvalidParams` con un código fijo, sin eco, y la entrega (con sus tokens) nunca queda en el historial de la tarea.
- `scripts/approve-test.py`, el aprobador de `make check` con la clave de test de `make keys`; `make check` completa la
  revisión de los cinco escenarios (todo aprobado, una edición, todo rechazado, en dos rondas, solo avisos), `make
  resume-check` mata además el worker durante la revisión y tras el primer efecto, y `make hitl-expiry-check` deja caducar
  una revisión con los plazos en segundos (`MESH_REVIEW_TIMERS_SECONDS`, solo `local` y `test`).
- Tests de propiedad con Hypothesis contra el workflow: con entregas aleatorias, cada llamada con efectos lleva una
  aprobación válida para exactamente su payload y nada rechazado o caducado se ejecuta; seis historiales nuevos de la
  revisión se rejuegan junto a los de la PR 6, congelados.
- `publish_notice` en `comms-agent` (Java), el primer efecto de `comms`: valida `publish-notice-input.v1`, verifica la
  aprobación con Nimbus contra el JWKS fijado (`MESH_APPROVAL_JWKS_FILE`; mismas reglas, orden y códigos que `ops`, los 33
  casos de la matriz), exige `action_id` = `<acción del borrador>-<idioma>`, vuelve a aplicar `DraftPolicy` y rechaza
  (`notice_policy`) en vez de corregir, y publica una vez por `notice_id` en Postgres (`mesh_comms`: `published_notices` y
  `used_jti` en una transacción; en memoria solo en `local` y `test`) con la regla del `jti` de ADR-0006; devuelve
  `published-notice.v1`. La tarjeta firmada anuncia la skill y se regeneran los vectores de tarjeta de Java y Python.
- `GET /public/notices?limit=` (1–100, 20 por defecto) en `comms`: los últimos avisos publicados para el tablón de la PR 7b,
  sin datos de aprobación.
- Revisión de la PR 7a: las entregas llegan al validador también con la tarea en `working`; `comms` y `ops` devuelven el
  primer resultado a la reentrega de una aprobación caducada que ya se ejecutó (búsqueda de solo lectura por `jti` y hash);
  una edición conserva `ai_disclosure` y `generated_by` y `comms` exige el texto exacto del art. 50 de su idioma; el
  validador pide 120 s de vida restante (`approval_expiring`, `review.min_approval_seconds`) y una acción rechazada como
  `approval_expired` vuelve a quedar pendiente; id de revisión por ejecución; el validador rechaza entregas una vez vencido
  el plazo (`review_stale`) aunque haya efectos previos en curso y el bucle cierra sin avisos ni recordatorios fuera de
  plazo; cabecera JWS y base64url estrictos (sin CR/LF) e iguales en los tres lenguajes (matriz de 42 casos); `Legacy`
  confirma o libera los `jti` y comprueba el contenido del ticket al responder reentregas caducadas; `temporal-namespace`
  con 128 MiB para evitar thrashing del binario; test de propiedad con entregas de 1 a 3 decisiones mezcladas.
- Servicio `postgres-init` (un solo uso en cada `up`, idempotente): crea los roles y bases que falten (`mesh_comms`,
  `mesh_ops`) y fija las contraseñas de `.env.local`; `make bootstrap` genera las dos nuevas.
- Adaptadores a los proyectos hermanos (PR 11 del plan, ADR-0008), detrás de los puertos que ya existían y sin red por
  defecto: `MESH_WORLD=rodalies-pulse` sirve `mesh-tools` desde la API de P1 (sin redirecciones, 5 s, 4 MiB, modelos
  estrictos y errores con código fijo como `gold_not_ready`); `MESH_TICKET_PORT=legacy-to-ai` abre los tickets de `ops`
  en P2 (`Idempotency-Key` = `dedupe_key`, aprobador y SHA-256 de la aprobación, 409 → `ticket_conflict`, 5xx →
  reintentable, regla del `jti` en `legacy_used_jti`); con `MESH_P4_URL`, `mesh-tools` añade `list_metrics` y
  `query_metric` de P4 por MCP 2026-07-28 con el token de un fichero (`TokenSource`, Keycloak en la PR 9) y
  `X-Tenant-Id`, argumentos acotados y respuestas resumidas.
- `mesh-intake`: sondea `/api/v1/incidents` de P1, convierte los avisos en `incident.v1` y entrega cada incidencia nueva
  a `diagnosis-agent` por A2A (`A2AClient.submit`), con conjunto local acotado, backoff y, en producción, solo si P1
  está en `ingestion_mode: live`.
- Perfil `siblings` (`compose.siblings.yaml`, `make up-siblings`, `make siblings-check`, `make down-siblings`): la red
  `siblings` (`10.217.61.0/29`) con direcciones fijas para `ops-agent`, `mesh-tools` y `mesh-intake`, y
  `siblings-relay`, que escucha solo en su puerta de enlace y reenvía al `127.0.0.1` del equipo solo a los orígenes
  permitidos para cada puerto (como mucho 32 conexiones y 120 s sin tráfico); secretos desde `.local/siblings/` y ningún
  puerto publicado; pasos para el usuario en `docs/integracion-hermanos.md`.
- `mesh-intake` y el mundo vivo comparten la ventana `MESH_RODALIES_MAX_AGE_MINUTES` (sin avisos fechados más de 5 min en
  el futuro); `mesh-intake` envía como mucho `MESH_INTAKE_MAX_PER_HOUR` por hora; P4 corta respuestas de más de 1 MiB y
  nombra un 401/403 como `token_rejected`.
- Tests de contrato contra dobles derivados del código de cada hermano: el contrato compartido de `TicketPort` corre
  también contra un P2 en `httptest` (incluidas dos aperturas en paralelo → un ticket), un P1 con filas reales de sus
  marts y un P4 MCP en proceso.

- Ejecución durable del diagnóstico (PR 6 del plan, ADR-0005): `IncidentResponseWorkflow` en Temporal (cola
  `diagnosis`) recorre la topología del grafo con cada nodo como actividad, la misma función de enrutado y el mismo bucle
  de delegación; workflow `incident-<sha256(incident_id)[:16]>` con `USE_EXISTING` (una incidencia repetida se adjunta por
  la señal `attach` o se completa con el resultado ya terminado), reintentos con backoff, latidos, errores de contrato no
  reintentables y el libro de presupuesto en el estado del workflow. Spike de `temporalio-langgraph` 0.1.0 descartado con
  evidencia.
- Delegación durable en `comms`: `messageId` fijado por (workflow, acción), latido con el id de la tarea remota y
  reanudación con `GetTask` antes de reenviar (`A2AClient.call(task_id=..., on_task=...)`).
- Estado de las tareas A2A en Postgres (`DatabaseTaskStore` de `a2a-sdk` con SQLAlchemy async y asyncpg, base
  `mesh_diagnosis`) con escrituras monótonas por `mesh.seq`; `SendMessage` devuelve la tarea en `working` al instante y
  `GetTask` lee del almacén, así que un reinicio de `diagnosis-agent` no pierde tareas.
- Servicio `diagnosis-worker` (misma imagen) y en Compose `postgres` 17.11 (un rol y una base por servicio),
  `temporal-schema`, Temporal Server 1.32.2 con visibilidad SQL, `temporal-namespace` y, solo en local, `temporal-ui` 2.58.1
  en 127.0.0.1:18088 y el frontend en 127.0.0.1:18090; `make bootstrap` genera las tres contraseñas nuevas.
- `MESH_FAULT_POINT` (`worker.after:<nodo>`, `delegation.after_send`), rechazado fuera de `MESH_ENV=local|test`, y
  `make resume-check` (también en `integration.yml`): mata el worker tras `diagnose` y exige que la incidencia termine con
  un solo juego de borradores y sin repetir ninguna actividad con LLM.
- `comms-agent` responde a un `messageId` repetido con la misma entrada con los borradores de su primera entrega, sin
  volver a llamar al LLM (`RepeatedMessages`, últimos 256 mensajes; una repetición en curso espera a la primera).
- Tests de workflow con el servidor de pruebas de Temporal: equivalencia de trayectorias con el ejecutor en proceso en los
  cinco escenarios, deduplicación, suelo de presupuesto, worker muerto y sustituido, delegación reanudada por `GetTask`,
  error de contrato sin reintento, cancelación publicada a los seguidores, id de la tarea remota en el servidor en menos de
  1,5 s y repetición determinista de 10 historiales grabados en `tests/workflow/histories/` (plan sin acciones, tarea
  adjunta a mitad, fallo y cancelación incluidos); escrituras del almacén en carrera contra Postgres 17.11.
- `ops-agent` (PR 8 del plan): servidor A2A v1.0 en Go con `a2a-go` v2.8.0 (JSON-RPC, solo `A2A-Version: 1.0`, errores
  RFC 9457 y mensajes JSON-RPC fijos sin eco, tope de 256 KiB), tarjeta firmada al arrancar con `a2acrypto` (ES256,
  `kid` RFC 7638, JWKS pública) y skills `propose_ticket` y `open_ticket`, este marcado como efecto lateral; sin LLM
  (`mesh.usage` con `model: "rules"` y cero tokens); ADR-0006.
- `propose_ticket`: reglas versionadas en `services/ops-agent/internal/tickets/policy.json` (categoría por causa,
  prioridad por gravedad × líneas × hora punta en `Europe/Madrid`, plantillas es/ca/en) y `dedupe_key` = SHA-256 JCS de
  `{incident_id, category}`.
- `open_ticket`: verificación del token de aprobación contra un JWKS fijado (`MESH_APPROVAL_JWKS_FILE`, sin descargas ni
  `jku`), claims `approval-claims.v1` ligados a acción, incidencia y SHA-256 JCS de la propuesta tal como llega,
  caducidad con 60 s de margen, vida ≤ 900 s y rol `incident-approver`; rechazo con código fijo en
  `TASK_STATE_REJECTED`. `TicketPort` idempotente por `dedupe_key` con el `jti` ligado a un payload y registrado con el ticket:
  en memoria (solo `MESH_ENV=local|test`) y en Postgres (`UNIQUE(external_ref)` y `used_jti` en una transacción,
  probado con Testcontainers), más el esqueleto del puerto `legacy-to-ai` (PR 11).
- Revisión de la PR 8: `open_ticket` recalcula la `dedupe_key` (`proposal_dedupe_key_mismatch`); el almacén de tickets
  compara solo el contenido, como `legacy-to-ai`, devuelve el estado guardado y busca por `external_ref`; tareas A2A en
  un almacén acotado (`MESH_A2A_MAX_TASKS`, `MESH_A2A_TASK_TTL`) cuyo historial guarda digests de la entrada y del token;
  `ops` rechaza un JWKS de aprobador marcado de test fuera de `local`/`test` y `compose.yaml` monta el de la consola;
  solo `scripts/test-go.sh test` accede a Docker; `make conformance` compara con `config/tck-expected-failures.json`;
  `COMPOSE_PROJECT_NAME` nombra proyecto e imágenes; vector de aprobación acuñado en Python que Go verifica; la regla
  del `jti` («un `jti` liga un payload») queda igual en contratos, plan, diseño y ADR-0006.
- Contrato `open-ticket-input.v1` con 3 fixtures válidas y 10 inválidas en los tres lenguajes, y el vector
  `go-signed-card.json`, que Python y Java verifican (Go verifica también los de Java y Python y los cinco oficiales).
- Imagen `services/ops-agent/Dockerfile` (binario estático sobre `scratch`, uid 10001, `-healthcheck`), servicio
  `ops-agent` en Compose (127.0.0.1:18302 en local), `make keys` con la clave de `ops-agent` y una clave de aprobador de
  test con su JWKS (`scripts/write-jwks.py`), `make check` con `scripts/check-ops.py` (propuesta, apertura doble con un
  solo ticket y propuesta alterada rechazada), `make conformance` también contra `ops-agent`, `ops-agent` en
  `config/registry.yaml` y `POSTGRES_IMAGE` (17.11) en `docker/versions.env`.
- `diagnosis-agent` (PR 5 del plan): servidor A2A v1.0 con `a2a-sdk` 1.3.0 (JSON-RPC, skill `diagnose_incident`), tarjeta
  firmada al arrancar (ES256, `kid` RFC 7638, JWKS en `/.well-known/jwks.json`), rechazo sin `A2A-Version: 1.x` con un
  error que no repite el valor, entrada `diagnose-incident-input.v1` validada sin devolverla y un artefacto por contrato
  (diagnóstico, plan, borradores, informe) más `mesh.usage`; `IncidentRunner` en proceso, listo para Temporal (PR 6).
- Grafo LangGraph `gather_context → diagnose → plan_actions → delegate_drafts → report`: dos herramientas fijas y como
  mucho cuatro rondas y cuatro llamadas pedidas por el LLM, JSON validado contra `diagnosis.v1` y `action-plan.v1` con un
  reintento de reparación y alternativas deterministas, plan filtrado por la política con ids de acción inyectivos,
  descripción de la alerta delimitada como dato y marcada por heurísticas de inyección, y libro de presupuesto por tarea
  (`MESH_TASK_TOKEN_BUDGET`, suelo por llamada, remanente para `comms`); ADR-0004.
- `mesh-tools`: servidor MCP 2026-07-28 sin estado (`mcp` 2.3.0, HTTP con respuestas JSON en `/mcp`) con
  `get_line_status`, `get_line_punctuality`, `get_weather`, `get_active_incidents` y `find_similar_tickets` (vacía hasta la
  PR 11), todas de solo lectura y con entradas y salidas acotadas, sobre un puerto `WorldProvider`.
- `a2a_mesh.registry`: solo admite tarjetas firmadas por claves cuyo `kid` está fijado en `MESH_TRUST_FILE` y es su huella
  RFC 7638, con skills y origen esperados (`config/registry.yaml`), lectura sin compresión con tope de 64 KiB y caché con
  TTL; `scripts/write-trust-file.py` escribe el fichero de confianza.
- `policies/policies.yaml` y `a2a_mesh.policies`: skills solicitables (nunca con efectos), una acción por skill y cinco
  por incidencia, idiomas por línea (ca + es; + en en la R2 Nord), canales y presupuesto, con esquema y fallo cerrado.
- Adaptadores: modelo de chat OpenAI-compatible o guion determinista por incidencia (`MESH_LLM_PROVIDER=fake`, con
  tiempos de espera y salidas inválidas simuladas), cliente A2A tipado que siempre envía `A2A-Version: 1.0` y cliente MCP.
- Contrato `incident-report.v1` con sus fixtures en los tres lenguajes.
- `data/world/world.json` y `scripts/build-world-snapshot.py`: avisos reales de Renfe (GTFS-RT, CC BY 4.0) y el replay
  sintético de rodalies-pulse con prefijo `SYN-`; cinco escenarios `scenario.v1` en `evals/scenarios/` con sus guiones de
  LLM en `evals/scripts/`.
- Imagen Python (`docker/python.Dockerfile`, Python 3.13.18 slim fijado por digest, uid 10001), `diagnosis-agent` y
  `mesh-tools` en `compose.yaml` (127.0.0.1:18092 y 18093 en local), `make keys` con la clave de `diagnosis-agent` y el
  fichero de confianza, `make check` con los cinco escenarios contra el `comms-agent` real, y
  `.github/workflows/integration.yml` (`make keys up check down`, push a `main` y manual); `docs/architecture.md`.
- `comms-agent` (PR 4 del plan): servidor A2A v1.0 sobre spring-ai-a2a 0.4.0 (JSON-RPC, solo `A2A-Version: 1.0`, sin
  cabecera responde `VersionNotSupportedError`) con la Agent Card firmada al arrancar (ES256 sobre JCS, `kid` RFC 7638,
  JWKS pública) y vectores de interoperabilidad con `a2a-sdk` 1.3.0 en ambos sentidos más los cinco oficiales del SDK de
  Python; ADR-0003.
- Skill `draft_notice`: borradores `notice-draft.v1` en ca/es/en con Spring AI tras `MESH_LLM_BASE_URL`, texto de la
  alerta como dato no confiable, post-validación (URL y markdown fuera, líneas, longitudes, heurística de inyección),
  etiqueta del art. 50 puesta por código, plantilla determinista cuando el LLM falla, tarda, responde mal dos veces o no
  hay presupuesto, y `mesh.usage` (`usage.v1`) por artefacto y por tarea; LLM doble determinista
  (`MESH_LLM_PROVIDER=fake`).
- Imagen de `comms` (multi-etapa, Temurin 25.0.4.1 JRE fijada por digest, uid 10001, raíz de solo lectura,
  `HEALTHCHECK`), `.dockerignore` en lista blanca, `compose.yaml` y `compose.local.yaml` (127.0.0.1:18301), y `make keys`,
  `up`, `down`, `check` y `conformance` (TCK 1.0.0.alpha3 fijado por commit); `make repo-checks` valida Compose con
  `.env.example`.
- `.github/workflows/ci.yml`: jobs `python`, `java` y `go` filtrados por ruta (`dorny/paths-filter`), `audit` cuando
  cambian dependencias, `repo-checks` siempre y `ci-ok` como único check obligatorio; acciones fijadas por SHA,
  `permissions: {}`, concurrency que solo cancela ejecuciones de PR (las de `main` nunca) y `timeout-minutes`.
- `.github/dependabot.yml`: actualizaciones mensuales agrupadas por ecosistema (uv, Maven, Go, GitHub Actions) con 14
  días de espera.
- `scripts/lint-workflows.sh`: actionlint fijado por digest dentro de `make repo-checks`.
- Paquete Python `a2a_mesh` (3.13, uv, hatchling) con los subpaquetes del plan y su responsabilidad documentada;
  ruff, `mypy --strict`, contratos de import-linter, pytest con cobertura de ramas ≥ 85 %, hypothesis y pip-audit.
- `services/comms-agent`: proyecto Maven con Spring Boot 4.1.2 y Java 25 que solo expone la salud de actuator y valida
  la identidad del agente; Spotless (google-java-format) y JaCoCo de líneas y ramas ≥ 0,85.
- `services/ops-agent`: módulo Go 1.27 sin dependencias con `/healthz`, apagado ordenado (8 s de drenaje; una segunda
  señal lo mata) y cobertura ≥ 85 % comprobada por `scripts/check-go-coverage.py`.
- Toolchains de Java y Go en contenedores fijados por digest (`scripts/test-java.sh`, `scripts/test-go.sh`) con las
  referencias en `docker/versions.env`.
- `Makefile` con `bootstrap`, `lint`, `test`, `audit`, `repo-checks` y `ci`; `scripts/bootstrap.sh` crea `.env.local`
  (0600), falla si una clave existe vacía y funciona sin `flock`.
- `make repo-checks`: gitleaks fijado por digest sobre todo el historial (`scripts/scan-secrets.sh`, también en
  worktrees) y los hooks de `.pre-commit-config.yaml` (ruff y comprobaciones básicas) con pre-commit fijado en `uv.lock`.
- Documentación: plan aprobado, progreso, especificación de diseño, ADR-0001 (A2A, MCP y Temporal), `AGENTS.md`,
  `CONTRIBUTING.md` y plantilla de PR.
- Contratos JSON Schema 2020-12 en `contracts/` (incidencia, diagnóstico, plan de acciones, entradas de
  `diagnose_incident`, `draft_notice` y `propose_ticket`, borrador de aviso, propuesta y referencia de ticket, decisión de
  revisión, claims de aprobación, consumo y escenario de evals) con objetos cerrados, textos, listas y números acotados,
  objetos libres de 4 niveles como máximo y marcas de tiempo RFC 3339 fijadas por patrón; 44 fixtures válidas, 159
  inválidas (una regla por fichero), 18 vectores de hash RFC 8785 (10 que los tres lenguajes deben rechazar) y 16
  documentos para las reglas del parser.
- Un parser estricto común en los tres lenguajes antes de validar y de hashear (128 KiB, UTF-8 estricto, 32 niveles,
  literales de 100 caracteres, números exactos, sin sustitutos sin pareja, sin claves duplicadas, un solo valor), y
  validación, hash JCS + SHA-256 y tipos sobre las mismas fixtures: `a2a_mesh.contracts`
  (`jsonschema`, `rfc8785`, dataclasses), `com.jasato.mesh.comms.contracts` (networknt 3.0.9, records, esquemas copiados
  en el build) e `internal/contracts` de `ops` (santhosh-tekuri v6, `gowebpki/jcs`, copia embebida).
- `make contracts` (las tres suites de fixtures), `make contracts-sync` y `lint-contracts` en `make lint`, que falla si la
  copia de Go diverge; ADR-0002 (JSON Schema como fuente única) y `contracts/README.md`.
- `.gitleaks.toml`: las reglas por defecto más una única excepción, valores hexadecimales (SHA-256) dentro de
  `contracts/fixtures/`, que `generic-api-key` confundía con claves por el campo `dedupe_key`; la PR 4 del plan añade la
  ruta exacta de la clave de test de los vectores de firma.

### Changed

- `ops-agent` usa en Compose el almacén de tickets de Postgres (base `mesh_ops`, rol propio); `ops`, `comms` y el worker de
  `diagnosis` fijan un mismo secreto `approval_jwks` (en local, el JWKS del aprobador de test).
- `DraftPolicy` deja solo esquema, host y ruta en las URL de la lista blanca (quita query y fragmento; seguimiento de la
  PR 4).
- `RepeatedMessages` de `comms` captura `Throwable` (libera a quien espera y relanza los `Error`) y acota la espera de una
  repetición con `orTimeout` (`MESH_A2A_REPEAT_TIMEOUT`, 45 s por defecto, menos que los 60 s del cliente A2A).
- `scripts/test-java.sh` da a `test`, `package`, `verify` e `install` el socket de Docker y la red del host para los tests
  de Postgres con Testcontainers, como `scripts/test-go.sh test`.
- El ejecutor en proceso sigue siendo la referencia de la parte previa a la revisión: los tests comparan estado, libro y
  pasos hasta ahí.
- `ticket-proposal.v1`: título y descripción no pueden tener solo caracteres hasta U+0020 (como el `@NotBlank` de P2),
  con fixtures que fijan el límite igual en los tres lenguajes.
- `find_similar_tickets` sigue vacío y explica por qué: P2 solo indexa productos y pedidos.
- `httpx2` pasa de dependencia de desarrollo a dependencia de ejecución (misma versión fijada).

- `make check` espera la tarea en `working` y sondea `GetTask` hasta que termina; `make up` ejecuta antes `make bootstrap`.
- El LLM doble reproduce el guion de `<id>` para una incidencia `<id>:<sufijo>`, para repetir un escenario como incidencia
  nueva.
- `MESH_ENV` también en Python: sin definir es producción y `diagnosis-agent` y `mesh-tools` niegan el LLM doble y el
  mundo grabado; solo `local` y `test` los permiten.
- `ci.yml` ejecuta el job de Python también cuando cambian `config/` o `data/`; `check-comms.py` y
  `gen-card-signing-vectors.py` importan `a2a-sdk` como dependencia normal.
- `scripts/scan-secrets.sh` recorre el historial completo de `HEAD` en vez de todas las refs locales (local y CI
  escanean lo mismo) y se niega a correr en un clon superficial.
- Regla de dos semanas como ventana móvil (`exclude-newer = "14 days"`): el lock guarda el intervalo, no una fecha.

### Security

- El ensayo del release (`release.yml` con `dry_run=true`) fallaba en Trivy en las cuatro imágenes; el CI de las PR no
  las escanea (`make audit` cubre `uv.lock` y lo que `govulncheck` ve alcanzable). Arreglos, con las bases en
  `docker/versions.env`:
  - `python`: base `python:3.13.18-alpine3.24` (Debian 12 y 13 arrastran CVE altas sin arreglo en `util-linux`, `sqlite3`,
    `ncurses`, `systemd`, `perl` y `acl`), `apk upgrade` en la etapa final, `pip` fuera de la imagen de ejecución y
    `protobuf` compilado desde su sdist bloqueado para conservar el backend en C. Límite: el `secdb` de Alpine solo
    lista fallos ya corregidos, así que Trivy no ve ahí los que no tienen arreglo (hoy, tres CVE de `sqlite-libs` 3.53.4
    que ningún servicio carga).
  - `comms-agent`: JRE Temurin 25.0.5.1 (`apt` corregido y versión de seguridad de OpenJDK).
  - `ops-agent`: `golang.org/x/net` 0.62.0.
  - `keycloak`: `26.8.2-3` (OpenJDK 21.0.13.1) y los parches de RHEL posteriores instalados con `dnf` sobre su propia
    base de datos RPM (`sqlite-libs`).
  - `.trivyignore.yaml`: dos excepciones de Keycloak acotadas a su paquete o fichero y con caducidad (CVE-2026-91403,
    que Red Hat no corregirá en el paquete de OpenJDK porque lo resuelve `ca-certificates`, y CVE-2026-102554 en el
    Guava que empaqueta Keycloak 26.8.2); un test impide excepciones sin alcance, motivo o fecha.
