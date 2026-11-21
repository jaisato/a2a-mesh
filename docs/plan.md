# Plan de implementación aprobado — a2a-mesh

Aprobado el 2026-11-20. Repositorio privado `jaisato/a2a-mesh`, rama por defecto `main`, más una PR en
`jaisato/legacy-to-ai` (PR 10). Cada feature va en su rama y su PR contra `main` y se fusiona con squash tras `make ci`
en local, CI verde y revisión independiente aprobada. El estado refleja evidencia, no andamiaje: una fase sigue
pendiente hasta que existe su evidencia de salida. El diseño detallado está en
[`design/2026-11-20-a2a-mesh-design.md`](design/2026-11-20-a2a-mesh-design.md) y el avance real en
[`progress.md`](progress.md).

## Objetivo y arquitectura

Sistema multiagente A2A políglota con ejecución durable para gestionar incidencias de Rodalies, con aprobación humana de
todo efecto lateral. Es el Proyecto 6 («Mesh») del documento de mercado y corona la plataforma: consume P1 (incidencias),
P2 (tickets), P3 (trazas) y P4 (métricas por MCP). Restricciones: tres agentes como máximo, A2A v1.0.x, ningún modelo
local pesado (≤ 8 GB de VRAM), 10–25 €/mes y 5–6 semanas.

- **diagnosis** (Python, LangGraph sobre Temporal): servidor A2A del equipo orquestador. `IncidentResponseWorkflow`
  ejecuta el grafo con cada nodo de LLM o herramientas como actividad, valida el plan contra `policies.yaml`, delega en
  paralelo y espera la revisión humana con un Update con validador.
- **comms** (Java 25, Spring Boot 4.1, Spring AI 2.0, `spring-ai-a2a`): borradores de aviso ca/es[/en] con la etiqueta del
  art. 50 y publicación de avisos aprobados.
- **ops** (Go 1.27, `a2a-go` v2): propuesta y apertura de tickets tras un `TicketPort` (almacén propio o `legacy-to-ai`).
- **Consola** (FastAPI + HTMX, OIDC): registro de Agent Cards firmadas, bandeja de aprobaciones, firma de aprobaciones y
  tablón público de avisos. **mesh-tools**: servidor MCP propio sin estado (MCP 2026-07-28).
- Plataforma: Keycloak (client credentials + OIDC), Temporal Server sobre Postgres, OTel Collector hacia Observatory (P3)
  o Jaeger local; LLM tras una URL compatible con OpenAI (`MESH_LLM_BASE_URL`).

A2A es el contrato entre equipos; MCP, el acceso a herramientas; Temporal, un detalle interno del orquestador
([ADR-0001](adr/0001-a2a-entre-agentes-mcp-herramientas-temporal-orquestador.md)).

## Contratos e invariantes

- **Ningún efecto lateral sin aprobación humana.** Publicar un aviso o abrir un ticket exige dos credenciales: token de
  servicio de Keycloak (`aud` = agente destino, scope = skill) y token de aprobación JWS ES256 que firma la consola tras el
  login OIDC del humano. El token liga incidencia, acción, skill y el `sha256` del payload exacto, caduca a los 15 min y su
  `jti` liga un solo payload: con el mismo payload, una reentrega recibe el primer resultado; con otro, se rechaza
  ([ADR-0006](adr/0006-agente-de-operaciones-determinista.md)). Lo verifican el validador del Update y el agente destino. Nunca hay autoaprobación: al vencer
  el plazo se escala y, al vencer el segundo, se cancelan los efectos.
- **Versión A2A explícita**: todos los clientes envían `A2A-Version: 1.0`; sin ella un servidor cae a 0.3 sin error. Hay
  test de regresión en los tres lenguajes.
- **Los workflows deduplican incidencias**: el id es `incident-<id>`, así que una incidencia repetida no abre un segundo
  flujo.
- **Los agentes son idempotentes**: Java y Go son durables por idempotencia, no por Temporal; una doble entrega produce un
  solo ticket o aviso (clave única en el almacén). Las actividades del workflow también son idempotentes.
- **Prompts y completions nunca en trazas**: se redactan antes de exportar; las trazas usan las convenciones GenAI y el
  contrato `observatory.*`.
- Agent Cards firmadas por cada agente (JWS sobre JCS, RFC 7515/8785) con su JWKS; el registro solo admite tarjetas cuya
  firma valida contra claves fijadas en `registry.yaml`.
- `policies.yaml` se evalúa fuera del LLM y falla cerrado: skills permitidas, cuáles exigen aprobación (todas las que tienen
  efectos), límites de acciones por incidencia e idiomas obligatorios por línea.
- Presupuesto de tokens por tarea en un libro de consumo del workflow; los agentes delegados reciben el presupuesto
  restante y devuelven su consumo.
- Contratos versionados en `contracts/*.v1.schema.json` con fixtures compartidas: los tres lenguajes aceptan y rechazan
  las mismas.
- El estado de las tareas A2A vive en Postgres; el streaming SSE es una comodidad, no la fuente de verdad.
- Puntos de fallo inyectables (`MESH_FAULT_POINT`) solo para caos; el arranque en producción los rechaza.

## Fases y PR

| Fase | PR | Evidencia de salida | Estado |
|---|---|---|---|
| 0 Fundaciones | 1 `chore/bootstrap`: estructura, uv + Maven + Go en contenedor, Makefile, pre-commit + gitleaks, spec, ADR-0001 | `make ci` verde en local | fusionada (#1) |
| 0 Fundaciones | 2 `ci/github-actions`: `ci.yml` con un job por lenguaje filtrado por ruta + `repo-checks`, Dependabot mensual agrupado, protección de `main` (check obligatorio `ci-ok`) | CI verde en la propia PR | fusionada (#2) |
| 1 Contratos y A2A | 3 `feat/contracts`: JSON Schema de Incident, Diagnosis, ActionPlan, NoticeDraft, TicketProposal y Approval; fixtures; formato de escenarios | los 3 lenguajes aceptan y rechazan las mismas fixtures | fusionada (#4) |
| 1 Contratos y A2A | 4 `feat/comms-agent`: servidor A2A Java, tarjeta firmada (JCS + JWS) con test de interoperabilidad, `draft_notice` ca/es/en con etiqueta del art. 50, LLM doble | TCK nivel MUST en verde contra `comms` | fusionada (#5) |
| 1 Contratos y A2A | 5 `feat/diagnosis-agent`: servidor A2A Python, grafo LangGraph con `mesh-tools` sobre datos grabados, cliente A2A hacia `comms`, registro con verificación de firmas | incidencia → diagnóstico + borradores en compose | fusionada (#6) |
| 2 Durabilidad y HITL | 6 `feat/temporal-workflow`: spike de `temporalio-langgraph` y del almacén de tareas, Temporal en compose, workflow, delegación con seguimiento de la tarea remota, libro de presupuesto | matar el worker a mitad y terminar igual sin repagar nodos | fusionada (#9) |
| 2 Durabilidad y HITL | 7 `feat/hitl-console`: consola con OIDC, bandeja de aprobaciones con edición, Update con validador, token de aprobación, escalado, tablón | ningún efecto sin aprobación (tests de propiedad) | partida y fusionada en 7a `feat/hitl-workflow` (#11) y 7b `feat/hitl-console` (#12) |
| 3 Go, seguridad e integración | 8 `feat/ops-agent`: servidor A2A Go, tarjeta firmada, `propose_ticket`/`open_ticket`, verificación de la aprobación, almacén propio con clave única | TCK MUST + test de doble entrega = 1 ticket | fusionada (#8) |
| 3 Go, seguridad e integración | 9 `feat/security`: Keycloak, client credentials con aud/scope por skill en los 3 lenguajes, tests negativos, `SECURITY.md` con modelo de amenazas | matriz de ataques documentada y en verde | fusionada (#14) |
| 3 Go, seguridad e integración | 10 legacy-to-ai `feat/support-tickets`: agregado de tickets, `POST /internal/v1/support-tickets` con bearer de servicio e `Idempotency-Key`, evento outbox, tests Testcontainers | CI de legacy-to-ai verde | fusionada (legacy-to-ai #33) |
| 3 Go, seguridad e integración | 11 `feat/sibling-adapters`: adaptadores reales a P1, P2 y P4 (MCP con token de Keycloak), perfil `siblings`, tests de contrato | demo con los hermanos levantados | fusionada (#10) |
| 4 Observabilidad, evals y caos | 12 `feat/observability`: OTel en los 3 lenguajes + interceptor de Temporal, spans `invoke_workflow`/`invoke_agent`/`execute_tool`/`a2a.*`, contrato `observatory.*`, cuadro de mando | una traza continua de consola a ticket | fusionada (#13) |
| 4 Observabilidad, evals y caos | 13 `feat/trajectory-evals`: 40 escenarios (alertas reales de Renfe, fallos sintéticos, inyección de prompt), evals deterministas en CI y en vivo, puertas | `docs/evals.md` con cifras medidas | fusionada (#15) |
| 4 Observabilidad, evals y caos | 14 `feat/chaos-conformance`: `make chaos` (7 escenarios × 50 incidencias) + reconciliador, TCK contra los 3 agentes, `docs/resilience.md` | 100 % reanudados, 0 duplicados | fusionada (#16) |
| 5 Producción y cierre | 15 `feat/production`: imágenes endurecidas, `compose.prod.yaml`, Cloudflare Tunnel + Access, release por tag a GHCR (Trivy, SBOM), runbook | stack de producción probado en local | fusionada (#17) |
| 5 Producción y cierre | 16 `docs/portfolio`: README con métricas, ADRs completos, guion del vídeo, borradores de los dos posts | revisión final del conjunto | en revisión |

Una feature, una rama y una PR contra `main`, sin pilas. Cada PR lleva código, tests (TDD), docs y entrada en
`CHANGELOG.md`.

## Tests y aceptación

| Nivel | Qué cubre | Dónde |
|---|---|---|
| Unit | contratos, políticas, firma y verificación, validador del Update, reglas de tickets, avisos | cada PR |
| Workflow | `WorkflowEnvironment` con saltos de tiempo: escalado, timeouts, reanudación, presupuesto | cada PR |
| Contrato | fixtures compartidas en 3 lenguajes; adaptadores contra dobles; contra hermanos en `siblings` | cada PR / manual |
| Integración | compose `core` real, TCK de A2A | push a `main` + manual |
| Evals | deterministas en CI (LLM grabado); en vivo con `make eval-live`: herramienta correcta, pasos, coste, escalados | cada PR / manual |
| Caos | `make chaos`: 7 escenarios con un agente caído a mitad y reconciliador | puerta de release |

Cobertura bloqueante ≥ 85 % por lenguaje: pytest con ramas, JaCoCo de líneas y ramas en Java y `go test -race` con
cobertura de sentencias comprobada por script.

Tests negativos de seguridad: tarjeta sin firmar o alterada, `kid` desconocido, token con otra audiencia o sin scope,
aprobación caducada, reutilizada, de otra acción o con payload distinto, humano sin rol `incident-approver`, inyección de
prompt en el texto de la alerta que pide abrir tickets o saltarse la aprobación.

Verificación de extremo a extremo:

1. `make bootstrap keys up keycloak-users && make check`: las alertas grabadas recorren el flujo completo y pasan por el aprobador de test.
2. Aprobar en la consola → aviso en el tablón y un ticket; la traza aparece entera en Jaeger u Observatory.
3. `make chaos`: 7 escenarios × 50 incidencias; informe del reconciliador sin duplicados ni workflows abiertos.
4. `make eval` en CI y `make eval-live` en local, con las cifras en `docs/evals.md`.
5. `make conformance`: TCK nivel MUST en verde para los tres agentes.
6. Perfil `siblings`: el ticket llega a legacy-to-ai, viaja por su CDC y P4 responde con token de Keycloak.

## Docker y despliegue

- Toolchains en contenedor fijado por digest: Maven 3.9 sobre Temurin 25 y Go 1.27.4; Python 3.13 con uv y `--frozen`.
  Las referencias de imagen viven en `docker/versions.env`.
- Un único Compose para local y producción, sin k3s: `compose.yaml` (Postgres, Keycloak, Temporal, agentes, consola,
  mesh-tools) + `compose.local.yaml` (puertos en `127.0.0.1`) + `compose.observability.yaml` (collector + Jaeger, o
  exportar al Observatory con `OTEL_EXPORTER_OTLP_ENDPOINT`) + perfil `siblings`. Temporal persiste en Postgres con
  visibilidad SQL (sin Elasticsearch); Postgres con una base y un usuario por servicio; Keycloak con realm versionado.
  Todos los servicios con healthcheck y `mem_limit`; arranque con `up --wait`. Unos 3 GB de RAM.
- Puertos: consola 18087, Temporal UI 18088, Keycloak 18089, Jaeger 18091, `diagnosis` A2A 18092, `mesh-tools` 18093,
  `comms` 18301 y `ops` 18302 (los dos últimos solo en local).
- Producción preparada, no aprovisionada: `compose.prod.yaml` con límites de memoria, imágenes de GHCR por tag y
  `cloudflared` hacia `mesh.jasato.com` con Cloudflare Access en la consola y el tablón público. Cabe en el VPS compartido
  (≈ 3 GB). Coste: 0–5 €/mes de infraestructura + 5–15 €/mes de LLM.
- CI con gasto mínimo: `pull_request` y `push` a `main`, sin `schedule`, acciones fijadas por SHA, `permissions: {}`,
  `persist-credentials: false`, concurrency con cancelación y `timeout-minutes`. `ci.yml` filtra jobs por ruta y `ci-ok`
  es el único check obligatorio; `integration.yml` (push a `main` + manual) y `release.yml` (tag `v*.*.*` + manual). Antes
  de cada push, `make ci` idéntico a la CI.
- Versiones: ninguna dependencia con menos de dos semanas salvo que no haya alternativa; las que salieron el 17-11
  (`a2a-sdk`, `a2a-go`, `temporalio-langgraph`) se prueban en un spike y se fija la anterior si existe y basta.
- Configurar la producción no significa que exista un despliegue remoto: el despliegue y el tag de release requieren
  orden expresa.
