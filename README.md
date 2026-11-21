# a2a-mesh

Sistema multiagente **A2A v1.0** políglota con ejecución durable para gestionar incidencias ferroviarias de Rodalies:
un agente de diagnóstico en **Python/LangGraph** orquestado con **Temporal**, un agente de comunicación al viajero en
**Java 25/Spring AI**, un agente de operaciones determinista en **Go**, un servidor **MCP** propio de solo lectura y una
consola **HITL** (FastAPI + HTMX + Keycloak OIDC) que exige aprobación humana criptográfica para todo efecto lateral,
registra una auditoría encadenada en Postgres y publica avisos con transparencia del art. 50 del Reglamento de IA en un
tablón público.

**Estado: fases 0–5 completas (PR 1–16).** Todos los servicios, contratos, tests en 3 lenguajes, seguridad OAuth2 +
JWS ES256 + cifrado AES-256-GCM en Temporal, observabilidad OpenTelemetry, 40 evals de trayectoria en CI, conformidad
A2A TCK `MUST` en los 3 agentes, suite de caos 7 × 50 y configuración standalone de producción están implementados y
verificados en local y en CI. Quedan bajo decisión del propietario únicamente las operaciones con credenciales o
infraestructura externa: prueba en vivo contra los proyectos hermanos (`P1`/`P2`/`P4`) y Observatory (`P3`),
`make eval-live` contra LLM real, `terraform apply` en Cloudflare, despliegue en VPS y el primer tag `v0.1.0`.

```mermaid
flowchart LR
    op["Operador / Visor"] -- "OIDC + PKCE" --> kc["Keycloak 26.8<br/>(realm mesh)"]
    op -- "Cookie + CSRF + SSE" --> con["console (Python)<br/>firma ES256 · /avisos"]
    viajero["Viajero (sin login)"] -- "GET /avisos" --> con
    con -- "A2A 1.0 + OAuth2 RS256" --> diag["diagnosis-agent<br/>(Python · a2a-sdk)"]
    diag <--> temp["Temporal 1.32<br/>(AES-256-GCM) + worker"]
    temp -- "MCP 2026-07-28<br/>solo lectura" --> mcp["mesh-tools (Python)<br/>data/world · P1 · P4"]
    temp -- "A2A 1.0 + OAuth2<br/>+ JWS ES256 en publish" --> comms["comms-agent<br/>(Java 25 · Spring AI)"]
    temp -- "A2A 1.0 + OAuth2<br/>+ JWS ES256 en open" --> ops["ops-agent<br/>(Go 1.27 · sin LLM)"]
    comms --> pg[("Postgres 17.11<br/>7 bases aisladas")]
    ops --> pg
    temp --> pg
    con --> pg
    ops -. "perfil siblings" .-> p2["legacy-to-ai (P2)"]
```

## Cifras reales medidas

| Dimensión | Resultado medido | Evidencia / comando |
|---|---|---|
| **Tests y cobertura (`make ci`)** | Python **1 175 tests** (`97,25 %` ramas) · Java **649 tests** (`JaCoCo ≥ 85 %` líneas/ramas) · Go **`93,6 %`** sentencias (`-race`) | `make ci` (`.github/workflows/ci.yml`) |
| **Contratos políglotas** | **20** esquemas JSON Schema 2020-12: **69** fixtures válidas + **223** inválidas (más `4`/`12` del parser estricto), **8** vectores positivos + **10** rechazados RFC 8785 y **42** casos de matriz de aprobación idénticos en Python, Java y Go | `make contracts` ([ADR-0002](docs/adr/0002-contratos-json-schema-fuente-unica.md)) |
| **Evals de trayectoria** | **40/40 (`100 %`)**, **9/9 puertas CI PASS**, tool recall `100 %`, `0` efectos prohibidos, `0` violaciones HITL, **10/10** defensa contra inyección (`34` `policy_drops`, `29` `input_flags`), `22/22` tickets alineados, `6,33` pasos medios (p95 `9`), `396 647` tokens (`$0,071035` ref.), `< 1 s` | `make eval` ([`docs/evals.md`](docs/evals.md)) |
| **Caos y durabilidad (`7 × 50`)** | **350/350 incidencias recuperadas (`100 %`)**: `300` completadas + `50` reconciliadas, **720 avisos (`0` dup)**, **120 tickets (`0` dup)**, `0` workflows abiertos, `10` `SIGKILL`, reentrega durable de `draft_notice` tras reinicio JVM, `251,1 s` | `make chaos` ([`docs/resilience.md`](docs/resilience.md)) |
| **Conformidad A2A TCK `MUST`** | `diagnosis-agent`: **67 PASS / 0 FAIL (`56/56`)** · `comms-agent`: **66 PASS / 1\*** (`55/56`) · `ops-agent`: **66 PASS / 1\*** (`55/56`) (`168` omitidos por capacidades no declaradas; \*falso positivo upstream [#275](https://github.com/a2aproject/a2a-tck/issues/275)) | `make conformance` ([`docs/resilience.md`](docs/resilience.md)) |
| **Seguridad y auditoría** | **8/8** comprobaciones negativas OAuth2/scope/aislamiento en vivo (`34` payloads `binary/encrypted` AES-256-GCM en Temporal), **0** fugas `gitleaks`, **0** vulnerabilidades `pip-audit`/`govulncheck`, cadena SHA-256 verificada en Postgres (`9` eventos) | `make security-check audit-chain-verify audit` ([`SECURITY.md`](SECURITY.md)) |
| **Observabilidad** | **1 traza W3C continua** (`93–94` spans en los 5 servicios, `4` enlaces `CHILD_OF` entre servicios, **`0` fugas** de prompts/tokens/canario) | `make trace-check` ([`docs/observability.md`](docs/observability.md)) |
| **Huella de producción** | **~1,58 GiB** RSS en reposo (`9/9` servicios sanos + `3` tareas de inicialización en `47 s`) / **~2,00 GiB** tras 350 incidencias de caos (tope total `3 136 MiB` = `3,06 GiB`), **0 puertos** en el host, imagen `ops-agent` de **21,8 MB** (`scratch`, `10,8–13,7 MiB` RSS) | `make prod-smoke` ([`docs/runbook.md`](docs/runbook.md)) |

## Documentación, ADRs y divulgación

### Guías operativas y evidencia
- **Arquitectura**: [`docs/architecture.md`](docs/architecture.md) · **Diseño original**: [`docs/design/2026-11-20-a2a-mesh-design.md`](docs/design/2026-11-20-a2a-mesh-design.md)
- **Plan aprobado y progreso**: [`docs/plan.md`](docs/plan.md) · [`docs/progress.md`](docs/progress.md) · [`CHANGELOG.md`](CHANGELOG.md)
- **Seguridad (STRIDE y matriz de ataques)**: [`SECURITY.md`](SECURITY.md)
- **Observabilidad y Grafana**: [`docs/observability.md`](docs/observability.md)
- **Evaluaciones de trayectoria (40 escenarios)**: [`docs/evals.md`](docs/evals.md)
- **Resiliencia, caos 7 × 50 y conformidad A2A TCK**: [`docs/resilience.md`](docs/resilience.md)
- **Integración con proyectos hermanos (P1, P2, P4)**: [`docs/integracion-hermanos.md`](docs/integracion-hermanos.md)
- **Producción (VPS, Cloudflare Tunnel/Access y GHCR)**: [`docs/runbook.md`](docs/runbook.md) · [`infra/terraform/README.md`](infra/terraform/README.md)

### Portfolio, vídeo y artículos técnicos
- **Guion de vídeo de demostración (4:15)**: [`docs/demo-video-script.md`](docs/demo-video-script.md)
- **Artículo 1 — A2A v1.0 políglota**: [Comparativa práctica de `a2a-sdk` (Python), `spring-ai-a2a` (Java) y `a2a-go` (Go)](docs/posts/01-comparativa-sdks-a2a-python-java-go.md)
- **Artículo 2 — HITL durable y seguridad**: [Agentes que no duplican efectos ni actúan sin permiso: HITL durable con Temporal y doble credencial criptográfica](docs/posts/02-hitl-durable-temporal-y-doble-credencial.md)

### Registro completo de decisiones de arquitectura (ADR-0001 a ADR-0012)
1. [ADR-0001 — A2A entre agentes, MCP para herramientas y Temporal como orquestador](docs/adr/0001-a2a-entre-agentes-mcp-herramientas-temporal-orquestador.md)
2. [ADR-0002 — Contratos JSON Schema 2020-12 como fuente única y hash RFC 8785](docs/adr/0002-contratos-json-schema-fuente-unica.md)
3. [ADR-0003 — Servidor A2A de `comms-agent` en Java 25 / Spring AI](docs/adr/0003-servidor-a2a-java.md)
4. [ADR-0004 — Agente de diagnóstico en Python/LangGraph, `mesh-tools` y registro con tarjetas firmadas](docs/adr/0004-agente-de-diagnostico-y-registro.md)
5. [ADR-0005 — Ejecución durable en Temporal (y descarte de `temporalio-langgraph`)](docs/adr/0005-ejecucion-durable-en-temporal.md)
6. [ADR-0006 — Agente de operaciones determinista en Go (`ops-agent`) y regla de `jti`](docs/adr/0006-agente-de-operaciones-determinista.md)
7. [ADR-0007 — Revisión humana en el workflow con Update y validador síncrono](docs/adr/0007-revision-humana-en-el-workflow.md)
8. [ADR-0008 — Adaptadores a proyectos hermanos detrás de puertos y perfil `siblings`](docs/adr/0008-adaptadores-a-hermanos-tras-puertos.md)
9. [ADR-0009 — Consola HITL, Keycloak OIDC + PKCE, sesiones y auditoría encadenada](docs/adr/0009-consola-hitl-oidc-sesiones-y-auditoria.md)
10. [ADR-0010 — Observabilidad OpenTelemetry y privacidad por lista blanca](docs/adr/0010-observabilidad-otel-y-privacidad.md)
11. [ADR-0011 — OAuth2 `client_credentials` por skill, estrategia mTLS y cifrado Temporal AES-256-GCM](docs/adr/0011-oauth2-client-credentials-mtls-y-cifrado-temporal.md)
12. [ADR-0012 — A2A frente a MCP: cuándo usar cada protocolo (y dónde entra Temporal)](docs/adr/0012-a2a-vs-mcp-cuando-cada-protocolo.md)

## Arranque local y demo de la consola

Requisitos: [uv](https://docs.astral.sh/uv/) 0.13, Docker, git y python3. No hace falta JDK, Maven ni Go en el host: Maven
(Temurin 25) y Go 1.27.4 corren en contenedores fijados por digest en [`docker/versions.env`](docker/versions.env).

```bash
make bootstrap keys up keycloak-users  # secretos locales, claves, stack en Compose y usuarios de Keycloak
make check                             # smoke de comms, ops y los 5 escenarios con aprobador de test
make security-check                    # matriz negativa OAuth2 (401/403), aislamiento y cifrado Temporal
make check-console                     # E2E real OIDC + consola + /avisos + auditoría
make audit-chain-verify                # recalcula y verifica la cadena SHA-256 de audit_events en Postgres
make resume-check                      # mata el worker de Temporal a mitad de una incidencia y comprueba la reanudación
make down                              # para el stack (los datos de Postgres quedan en el volumen postgres-data)
```

### URLs locales y credenciales de demostración

Si el puerto `18087` o `18089` está ocupado en tu equipo, puedes sobreescribirlos con `MESH_CONSOLE_PORT` y
`MESH_KEYCLOAK_PORT` (por ejemplo, `MESH_CONSOLE_PORT=18187 make up keycloak-users check-console`):

- **Consola HITL**: <http://127.0.0.1:18087/incidents> (redirige al login de Keycloak)
- **Tablón público de avisos (sin login)**: <http://127.0.0.1:18087/avisos>
- **Auditoría encadenada**: <http://127.0.0.1:18087/audit>
- **Keycloak (realm `mesh`)**: <http://127.0.0.1:18089>
- **Temporal UI**: <http://127.0.0.1:18088>
- **Jaeger (con `make up-observability`)**: <http://127.0.0.1:18091>
- **Agentes y herramientas**: `diagnosis-agent` (`127.0.0.1:18092`), `mesh-tools` (`127.0.0.1:18093`), `comms-agent`
  (`127.0.0.1:18301`) y `ops-agent` (`127.0.0.1:18302`).

`make keycloak-users` crea dos usuarios locales con contraseñas aleatorias guardadas en `.env.local` (modo `0600`, nunca
impresas en consola ni versionadas):

- `approver` (roles `incident-approver` e `incident-viewer`): puede lanzar escenarios de demostración y aprobar, editar o
  rechazar acciones propuestas.
- `viewer` (rol `incident-viewer`): acceso de solo lectura a incidencias, revisiones y auditoría (`403` al intentar crear
  o decidir).

Para consultar las contraseñas localmente en tu terminal sin compartir logs:

```bash
grep -E '^MESH_(APPROVER|VIEWER)_PASSWORD=' .env.local
```

### Flujo de demostración en navegador

1. Abre <http://127.0.0.1:18087/incidents> e inicia sesión en Keycloak como `approver`.
2. En «Nueva incidencia», elige un escenario grabado (por ejemplo `renfe-r1-infrastructure`) y pulsa **Lanzar diagnóstico**.
3. Observa la línea temporal actualizarse en vivo por SSE hasta que la tarea entra en **Esperando revisión**.
4. Aprueba un aviso, edita el título o cuerpo de otro y rechaza la propuesta de ticket.
5. Abre <http://127.0.0.1:18087/avisos> (en una ventana privada, sin sesión) para comprobar el aviso editado con su
   etiqueta obligatoria del art. 50 del Reglamento de IA, y revisa <http://127.0.0.1:18087/audit> o ejecuta
   `make audit-chain-verify`.

### Notas operativas y comandos

- `make bootstrap` crea `.env.local` (`0600`) con contraseñas separadas por cada rol de Postgres, los secretos de los 5
  clientes de Keycloak (`console` y los 4 clientes de servicio OAuth2) y la clave AES-256-GCM de Temporal
  (`MESH_TEMPORAL_CODEC_KEY`); `make keys` genera una clave ES256 por agente, la clave de aprobación de la consola
  (`.local/keys/console-approver.pem`), su JWKS de producción (`.local/keys/console-approver.jwks.json`) y el JWKS
  combinado local (`.local/keys/approver-local.jwks.json`).
- `make up` arranca por defecto con LLM dobles deterministas, sin red ni coste; para un LLM real, copia los `MESH_LLM_*`
  de [`.env.example`](.env.example) en `.env.local`.
- `make up-siblings siblings-check` conecta la malla con `rodalies-pulse` (P1), `legacy-to-ai` (P2) y `pregunta-dades` (P4)
  levantados en este equipo ([`docs/integracion-hermanos.md`](docs/integracion-hermanos.md)).
- Rotar la clave de un agente o de la consola: borra `.local/keys/<nombre>.pem` y ejecuta `make keys down up` (en
  producción, sigue [`docs/runbook.md`](docs/runbook.md)).

```bash
make ci          # lint, tests de Python, Java y Go, evals deterministas (40 escenarios) y repo-checks
make eval        # 40 escenarios deterministas con puertas de calidad y métricas (docs/evals.md)
make eval-live   # evaluación contra LLM real tras MESH_LLM_BASE_URL (inferagate / Gemini)
make conformance # A2A TCK nivel MUST contra comms-agent, ops-agent y diagnosis-agent (docs/resilience.md)
make chaos       # 7 escenarios de fallo x 50 incidencias contra el stack vivo (docs/resilience.md)
make reconcile   # reconcilia tareas activas en mesh_diagnosis contra Temporal (mesh-reconcile)
make trace-check # verifica 1 traza W3C continua en los 5 servicios y 0 fugas en Jaeger (docs/observability.md)
make prod-smoke  # prueba en local compose.yaml + compose.prod.yaml sin compose.local.yaml (docs/runbook.md)
make audit       # pip-audit sobre uv.lock y govulncheck
```

Estructura: `src/a2a_mesh/` (Python), `services/comms-agent/` (Java), `services/ops-agent/` (Go), `contracts/`,
`policies/`, `evals/`, `docker/`, `infra/terraform/`, `scripts/` y `docs/`. Las reglas para agentes de código y
colaboradores están en [`AGENTS.md`](AGENTS.md) y [`CONTRIBUTING.md`](CONTRIBUTING.md).

## Licencia

[MIT](LICENSE).
