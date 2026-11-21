# a2a-mesh

Sistema multiagente A2A políglota con ejecución durable para gestionar incidencias de Rodalies: un agente de
diagnóstico en Python/LangGraph orquestado con Temporal, uno de comunicación al viajero en Java/Spring AI, uno de
operaciones en Go y una consola HITL con login OIDC (Keycloak), aprobación humana firmada de todo efecto lateral,
auditoría encadenada en Postgres y tablón público de avisos.

**Estado: fases 0–4 y preparación de producción completas (PR 1–15).** En Compose funcionan `keycloak` (OIDC + OAuth2
`client_credentials` en modo producción), `console` (FastAPI + Jinja2 + HTMX, firma ES256 de aprobaciones, auditoría
encadenada y tablón público `/avisos`), `diagnosis-agent` y `diagnosis-worker` (Temporal + Postgres con payloads
cifrados en AES-256-GCM y reconciliador `mesh-reconcile`), `mesh-tools` (MCP solo lectura), `comms-agent` (Java,
borradores con idempotencia durable y publicación de avisos), `ops-agent` (Go, propuesta y apertura de tickets),
autenticación OAuth2 RS256 por skill en los tres agentes, observabilidad OpenTelemetry en los tres lenguajes, 40
escenarios de evaluación de trayectoria (`make eval` en CI), conformidad A2A TCK `MUST` en los tres agentes (`make
conformance`), suite de caos 7 × 50 (`make chaos`, 350/350 recuperadas, 0 duplicados) y configuración standalone de
producción (`compose.prod.yaml`, Cloudflare Tunnel/Access en `infra/terraform/`, `release.yml` con Trivy/SBOM y
`docs/runbook.md`). Solo falta el cierre de portfolio (PR 16).

- Plan aprobado: [`docs/plan.md`](docs/plan.md) · progreso con evidencia: [`docs/progress.md`](docs/progress.md)
- Diseño: [`docs/design/2026-11-20-a2a-mesh-design.md`](docs/design/2026-11-20-a2a-mesh-design.md)
- Arquitectura actual: [`docs/architecture.md`](docs/architecture.md) · seguridad: [`SECURITY.md`](SECURITY.md) · observabilidad: [`docs/observability.md`](docs/observability.md) · evals: [`docs/evals.md`](docs/evals.md) · resiliencia y caos: [`docs/resilience.md`](docs/resilience.md) · runbook de producción: [`docs/runbook.md`](docs/runbook.md)
- Decisiones: [ADR-0001 — A2A, MCP y Temporal](docs/adr/0001-a2a-entre-agentes-mcp-herramientas-temporal-orquestador.md),
  [ADR-0003 — servidor A2A de `comms`](docs/adr/0003-servidor-a2a-java.md),
  [ADR-0004 — agente de diagnóstico y registro](docs/adr/0004-agente-de-diagnostico-y-registro.md),
  [ADR-0005 — ejecución durable en Temporal](docs/adr/0005-ejecucion-durable-en-temporal.md),
  [ADR-0006 — agente de operaciones](docs/adr/0006-agente-de-operaciones-determinista.md),
  [ADR-0007 — revisión humana en el workflow](docs/adr/0007-revision-humana-en-el-workflow.md),
  [ADR-0008 — adaptadores a los hermanos](docs/adr/0008-adaptadores-a-hermanos-tras-puertos.md),
  [ADR-0009 — consola HITL, Keycloak OIDC y auditoría encadenada](docs/adr/0009-consola-hitl-oidc-sesiones-y-auditoria.md),
  [ADR-0010 — observabilidad OTel y privacidad](docs/adr/0010-observabilidad-otel-y-privacidad.md) y
  [ADR-0011 — OAuth2 `client_credentials`, mTLS y cifrado Temporal](docs/adr/0011-oauth2-client-credentials-mtls-y-cifrado-temporal.md)

## Arranque local y demo de la consola

Requisitos: [uv](https://docs.astral.sh/uv/) 0.13, Docker, git y python3. No hace falta JDK, Maven ni Go en el host: Maven
(Temurin 25) y Go 1.27.4 corren en contenedores fijados por digest en [`docker/versions.env`](docker/versions.env).

```bash
make bootstrap keys up keycloak-users  # secretos locales, claves, stack en Compose y usuarios de Keycloak
make check                             # smoke de comms, ops y los 5 escenarios con aprobador de test
make security-check                    # matriz negativa OAuth2 (401/403), aislamiento y cifrado Temporal
make check-console                     # E2E real por navegador-less OIDC + consola + /avisos + auditoría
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
- **Agentes y herramientas**: `diagnosis-agent` (127.0.0.1:18092), `mesh-tools` (127.0.0.1:18093), `comms-agent`
  (127.0.0.1:18301) y `ops-agent` (127.0.0.1:18302).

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

### Notas operativas

- `make bootstrap` crea `.env.local` (0600) con contraseñas separadas por cada rol de Postgres, los secretos de los 5
  clientes de Keycloak (`console` y los 4 clientes de servicio OAuth2) y la clave AES-256-GCM de Temporal
  (`MESH_TEMPORAL_CODEC_KEY`); `make keys` genera una clave ES256 por agente, la clave de aprobación de la consola
  (`.local/keys/console-approver.pem`), su JWKS de producción (`.local/keys/console-approver.jwks.json`) y el JWKS
  combinado local (`.local/keys/approver-local.jwks.json`).
- `make up` arranca por defecto con LLM dobles deterministas, sin red ni coste; para un LLM real, copia los `MESH_LLM_*`
  de [`.env.example`](.env.example) en `.env.local`.
- `make up-siblings siblings-check` conecta la malla con rodalies-pulse (P1), legacy-to-ai (P2) y pregunta-dades (P4)
  levantados en este equipo; los pasos están en [`docs/integracion-hermanos.md`](docs/integracion-hermanos.md).
- Rotar la clave de un agente o de la consola: borra `.local/keys/<nombre>.pem` y ejecuta `make keys down up`.

```bash
make ci          # lint, tests de Python, Java y Go, evals deterministas (40 escenarios) y repo-checks
make eval        # 40 escenarios deterministas con puertas de calidad y métricas (docs/evals.md)
make eval-live   # evaluación contra LLM real tras MESH_LLM_BASE_URL (inferagate / Gemini)
make conformance # A2A TCK nivel MUST contra comms-agent, ops-agent y diagnosis-agent (docs/resilience.md)
make chaos       # 7 escenarios de fallo x 50 incidencias contra el stack vivo (docs/resilience.md)
make reconcile   # reconcilia tareas activas en mesh_diagnosis contra Temporal (mesh-reconcile)
make prod-smoke  # prueba en local compose.yaml + compose.prod.yaml sin compose.local.yaml (docs/runbook.md)
make audit       # pip-audit sobre uv.lock y govulncheck
```

Estructura: `src/a2a_mesh/` (Python), `services/comms-agent/` (Java), `services/ops-agent/` (Go), `docker/`, `scripts/` y
`docs/`. Las reglas para agentes de código y colaboradores están en [`AGENTS.md`](AGENTS.md) y
[`CONTRIBUTING.md`](CONTRIBUTING.md).

## Licencia

[MIT](LICENSE).
