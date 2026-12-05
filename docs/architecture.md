# Arquitectura

Estado completo (fases 0–5, PR 1–16): la pila incluye la consola HITL (`console`, FastAPI + Jinja2 + HTMX con login OIDC
+ PKCE contra `keycloak` 26.8.2 en modo producción), el tablón público `/avisos`, la auditoría encadenada en Postgres
(`mesh_console`), `diagnosis-agent` y `diagnosis-worker` sobre Temporal + Postgres (con payloads cifrados con
AES-256-GCM mediante `AesGcmPayloadCodec` y reconciliador Temporal→Postgres `mesh-reconcile`), `mesh-tools`,
`comms-agent` (con idempotencia durable de borradores en `mesh_comms.drafted_messages` y publicación atómica en
`published_notices` + `used_jti`), `ops-agent` (con `mesh_ops.tickets` + `used_jti`), autenticación OAuth2
`client_credentials` (RS256, audiencia y scope por skill, aislamiento de tareas por `sub`) en las tres fronteras A2A,
observabilidad OpenTelemetry en los tres lenguajes (con `otel-collector` y Jaeger v2 locales o exportación directa a
Observatory) y despliegue standalone de producción (`compose.prod.yaml` con cero puertos publicados, `cloudflared` y
Cloudflare Tunnel/Access en `infra/terraform/`). La consola es el único proceso con la clave privada de aprobación real
(`.local/keys/console-approver.pem` en local; `MESH_SECRETS_DIR/console-approver.pem` en producción); los agentes y el
validador del workflow verifican sus firmas contra el JWKS fijado. El modelo de amenazas y la matriz de seguridad están
en [`SECURITY.md`](../SECURITY.md); las cifras de evaluación, resiliencia y producción, en [`evals.md`](evals.md),
[`resilience.md`](resilience.md) y [`runbook.md`](runbook.md).

Decisiones de arquitectura:
[ADR-0001](adr/0001-a2a-entre-agentes-mcp-herramientas-temporal-orquestador.md) (A2A, MCP, Temporal),
[ADR-0002](adr/0002-contratos-json-schema-fuente-unica.md) (contratos JSON Schema 2020-12 y RFC 8785),
[ADR-0003](adr/0003-servidor-a2a-java.md) (`comms`),
[ADR-0004](adr/0004-agente-de-diagnostico-y-registro.md) (`diagnosis` y registro),
[ADR-0005](adr/0005-ejecucion-durable-en-temporal.md) (ejecución durable),
[ADR-0006](adr/0006-agente-de-operaciones-determinista.md) (`ops`),
[ADR-0007](adr/0007-revision-humana-en-el-workflow.md) (revisión humana),
[ADR-0008](adr/0008-adaptadores-a-hermanos-tras-puertos.md) (hermanos),
[ADR-0009](adr/0009-consola-hitl-oidc-sesiones-y-auditoria.md) (consola HITL, Keycloak OIDC y auditoría encadenada),
[ADR-0010](adr/0010-observabilidad-otel-y-privacidad.md) (observabilidad OpenTelemetry y privacidad),
[ADR-0011](adr/0011-oauth2-client-credentials-mtls-y-cifrado-temporal.md) (OAuth2 `client_credentials` por skill,
estrategia mTLS y cifrado Temporal) y
[ADR-0012](adr/0012-a2a-vs-mcp-cuando-cada-protocolo.md) (matriz operativa A2A frente a MCP y Temporal).

```mermaid
flowchart LR
    operator["Operador / Visor<br/>(navegador)"] -- "OIDC Auth Code + PKCE S256" --> keycloak["Keycloak 26.8.2<br/>(realm mesh, Postgres)"]
    operator -- "HTTPS / HTTP local<br/>cookie opaca + CSRF + SSE" --> console["console<br/>(FastAPI + Jinja2 + HTMX)<br/>clave privada ES256"]
    console -- "back-channel /token · /certs" --> keycloak
    console -- "sesiones + auditoría<br/>encadenada" --> console_db[("Postgres<br/>mesh_console · keycloak")]
    console -- "A2A 1.0 JSON-RPC + OAuth2 RS256<br/>(a2a:diagnose_incident · a2a:review_incident)" --> agent["diagnosis-agent<br/>(Python, a2a-sdk)"]
    public_user["Viajero (sin login)"] -- "GET /avisos" --> console
    console -- "GET /public/notices" --> comms["comms-agent<br/>(Java, Spring AI)"]
    agent -- "start / attach<br/>incident-&lt;hash&gt; · AES-256-GCM" --> temporal["Temporal Server 1.32<br/>(cola diagnosis)"]
    agent -- "GetTask / ListTasks" --> db[("Postgres<br/>mesh_diagnosis · temporal<br/>· temporal_visibility")]
    temporal --- db

    subgraph worker["diagnosis-worker: IncidentResponseWorkflow"]
        direction TB
        gather["gather_context<br/>2 herramientas fijas + ≤ 4 del LLM"] --> diagnose["diagnose<br/>diagnosis.v1"]
        diagnose --> plan["plan_actions<br/>action-plan.v1 + policies.yaml"]
        plan --> delegate["delegate_notice · delegate_ticket<br/>(una actividad por acción)"]
        delegate --> review["open_review + Update review<br/>(validador, plazos)"]
        review --> effects["side_effect<br/>(una actividad por aprobación)"]
        effects --> report["report_reviewed<br/>incident-report.v2"]
    end

    temporal <-- "AES-256-GCM PayloadCodec" --> worker
    worker -- "publish_task_state<br/>(mesh.seq monótono)" --> db
    gather -- "MCP 2026-07-28<br/>sin estado, solo lectura" --> tools["mesh-tools<br/>(MCP, Python)"]
    tools --> world[("data/world<br/>avisos reales Renfe<br/>+ replay sintético")]
    delegate -- "registro: tarjeta firmada<br/>con kid fijado" --> registry{{"registry.yaml<br/>+ trust.json"}}
    delegate -- "A2A 1.0 + OAuth2 RS256<br/>a2a:draft_notice" --> comms
    delegate -- "A2A 1.0 + OAuth2 RS256<br/>a2a:propose_ticket" --> ops["ops-agent<br/>(Go, a2a-go, sin LLM)"]
    effects -- "OAuth2 a2a:publish_notice<br/>+ aprobación JWS ES256" --> comms
    effects -- "OAuth2 a2a:open_ticket<br/>+ aprobación JWS ES256" --> ops
    comms --> board[("tablón de avisos<br/>Postgres mesh_comms<br/>GET /public/notices")]
    ops --> store[("TicketPort interno<br/>Postgres mesh_ops")]
    ops -. "perfil siblings<br/>TicketPort legacy-to-ai" .-> legacy["legacy-to-ai (P2)"]
    tools -. "perfil siblings<br/>mundo vivo" .-> p1["rodalies-pulse (P1)"]
    tools -. "perfil siblings<br/>MCP + OAuth2 metrics:read" .-> p4["pregunta-dades (P4)"]
    intake["mesh-intake<br/>(perfil siblings)"] -. "sondea /api/v1/incidents" .-> p1
    intake -. "A2A + OAuth2 a2a:diagnose_incident" .-> agent
    worker -- "OpenAI-compatible<br/>(o LLM doble)" --> llm["LLM"]
    comms --> llm
```

### Secuencia de login OIDC + PKCE y revisión humana en la consola

```mermaid
sequenceDiagram
    participant U as Operador (navegador)
    participant C as console (FastAPI)
    participant K as Keycloak (realm mesh)
    participant D as Postgres (mesh_console)
    participant A as diagnosis-agent
    participant T as Temporal (IncidentResponseWorkflow)
    participant W as diagnosis-worker
    participant M as comms-agent
    participant O as ops-agent

    U->>C: GET /auth/login
    C->>D: guarda flow (state, nonce, code_verifier)
    C-->>U: 302 Keycloak /auth (PKCE S256, state, nonce)
    U->>K: formulario de login (usuario + contraseña)
    K-->>U: 302 /auth/callback?code=...&state=...
    U->>C: GET /auth/callback
    C->>K: POST /token (back-channel: code + code_verifier + client_secret)
    K-->>C: id_token + access_token (RS256)
    C->>K: GET /certs (JWKS en caché)
    C->>C: verifica alg=RS256, iss (navegador), aud, exp, nonce, roles
    C->>D: rota sesión (SHA-256 de cookie) + auditoría auth_login
    C-->>U: 303 /incidents (cookie HttpOnly, SameSite=Lax)

    U->>C: GET /incidents/{task_id}
    C->>A: A2A GetTask (A2A-Version: 1.0)
    C->>D: auditoría review_shown (cadena SHA-256)
    C-->>U: detalle + SSE /events + formularios con csrf_token

    U->>C: POST /incidents/{task_id}/review (csrf_token, decisión, ediciones)
    C->>C: verifica rol incident-approver + CSRF
    C->>A: GetTask fresco (nunca confía en payloads ocultos)
    C->>C: reconstruye payload + valida contrato + JCS SHA-256 + firma ES256 (exp ≤ 10 min)
    C->>A: SendMessage(taskId, review-submission.v1)
    A->>T: Update review (validador verifica firma y hash contra JWKS fijado)
    alt validador rechaza
        T-->>A: rechazo sin evento en historial
        A-->>C: InvalidParams (código fijo)
        C->>D: auditoría decision_rejected
        C-->>U: 422 con código fijo
    else aceptada
        T-->>A: decisiones anotadas
        A-->>C: Task
        C->>D: auditoría decision_submitted (payload_sha256, approval_jti_sha256)
        C-->>U: 303 /incidents/{task_id}
        T->>W: side_effect(aprobación o edición)
        W->>M: publish_notice(aviso exacto + token) → tabla mesh_comms
        W->>O: open_ticket(propuesta exacta + token) → tabla mesh_ops
    end
```

### Servicios y límites de memoria

| Servicio | Imagen | Puerto local | Memoria (límite / RSS medido reposo–350 inc.) |
|---|---|---|---|
| `console` | `docker/python.Dockerfile`, `command: mesh-console` | `127.0.0.1:${MESH_CONSOLE_PORT:-18087}` | 256 MiB / ~84–103 MiB |
| `keycloak` | `docker/keycloak/Dockerfile` (`keycloak:26.8.2-3` optimizada, con los parches de RHEL al día) | `127.0.0.1:${MESH_KEYCLOAK_PORT:-18089}` | 768 MiB / ~516–592 MiB |
| `diagnosis-agent` | `docker/python.Dockerfile`, `command: diagnosis-agent` | 127.0.0.1:18092 | 320 MiB / ~153–165 MiB |
| `diagnosis-worker` | misma imagen, `command: diagnosis-worker` | — (solo `/healthz` interno) | 320 MiB / ~163–233 MiB |
| `mesh-tools` | misma imagen, `command: mesh-tools` | 127.0.0.1:18093 | 128 MiB / ~56–74 MiB |
| `comms-agent` | `services/comms-agent/Dockerfile` | 127.0.0.1:18301 | 512 MiB / ~259–319 MiB |
| `ops-agent` | `services/ops-agent/Dockerfile` (binario estático sobre `scratch`, ~22 MB) | 127.0.0.1:18302 | 64 MiB / ~10–14 MiB |
| `postgres` | `postgres:17.11-bookworm` | — | 320 MiB local (384 MiB en `compose.prod.yaml`) / ~222–301 MiB |
| `temporal` | `temporalio/server:1.32.2` | 127.0.0.1:18090 (gRPC, solo local) | 320 MiB / ~96–217 MiB |
| `temporal-ui` | `temporalio/ui:2.58.1` (solo `compose.local.yaml`) | 127.0.0.1:18088 | 96 MiB / ~8–42 MiB |
| `temporal-schema`, `temporal-namespace` | `temporalio/admin-tools:1.32.2`, trabajos de un solo uso | — | 64 / 128 MiB |
| `postgres-init` | `postgres:17.11-bookworm` (`psql`), trabajo de un solo uso en cada `up` | — | 32 MiB |
| `cloudflared` | `cloudflare/cloudflared:2026.10.7` (solo `compose.prod.yaml`) | — (solo túnel saliente HTTPS/QUIC) | 64 MiB / ~25 MiB |
| `otel-collector` | `otel/opentelemetry-collector-contrib:0.165.0` (solo `compose.observability.yaml`) | — (4317/4318/8889 internos) | 384 MiB / ~45 MiB |
| `jaeger` | `jaegertracing/jaeger:2.23.0` (solo `compose.observability.yaml`) | 127.0.0.1:18091 (UI y API `/api/traces`) | 256 MiB / ~18 MiB |

Todos corren con la raíz de solo lectura, sin capacidades, `no-new-privileges` y healthcheck. Postgres corre como su usuario
(uid 999) sin pasar por root; Keycloak y Temporal, como el uid 1000 de sus imágenes; las imágenes Python, Java y Go, con
el uid 10001. En local, `compose.local.yaml` cambia al uid del host `console`, `diagnosis-agent`, `diagnosis-worker`,
`comms-agent` y `ops-agent`, que leen sus claves 0600 de `make keys`: solo `console` recibe la clave privada de
aprobación (`.local/keys/console-approver.pem`), mientras `diagnosis-worker`, `comms-agent` y `ops-agent` fijan el JWKS
público (`console-approver.jwks.json` en `compose.yaml`; `approver-local.jwks.json` con clave de consola + clave de test
marcada `mesh_test_only` en `compose.local.yaml`).

Postgres tiene un rol y una base por servicio (`temporal`, `temporal_visibility`, `mesh_diagnosis`, `mesh_comms`,
`mesh_ops`, `keycloak`, `mesh_console`), con las contraseñas que genera `make bootstrap` y sin privilegios de superusuario;
`postgres-init` crea en cada `up` los que falten y fija sus contraseñas de forma idempotente; `temporal-schema` crea o
actualiza los dos esquemas de Temporal de forma idempotente y `temporal-namespace` registra el namespace `default`
(retención de 72 h).

Observabilidad ([ADR-0010](adr/0010-observabilidad-otel-y-privacidad.md), [`observability.md`](observability.md)): la
consola (`mesh-console`) y los cinco servicios principales (`mesh-diagnosis-agent`, `mesh-diagnosis-worker`, `mesh-tools`,
`mesh-comms-agent`, `mesh-ops-agent`), más `mesh-intake` y `siblings-relay`, propagan W3C `traceparent` y aplican una lista
blanca estricta antes de exportar spans o métricas (nunca prompts, respuestas, texto de incidencias ni tokens). Con
`OTEL_EXPORTER_OTLP_ENDPOINT` vacío los exportadores quedan apagados; `compose.observability.yaml` añade `otel-collector`
(`transform/redact` + `tail_sampling`) y Jaeger v2 en `127.0.0.1:18091` para `make trace-check`, y
`compose.observatory.yaml` permite apuntar a Observatory (P3).

Seguridad entre servicios ([ADR-0011](adr/0011-oauth2-client-credentials-mtls-y-cifrado-temporal.md),
[`SECURITY.md`](../SECURITY.md)): cada agente A2A (`diagnosis-agent`, `comms-agent`, `ops-agent`) declara
`securitySchemes.oauth2` (`clientCredentials`) en su tarjeta firmada y verifica tokens RS256 emitidos por Keycloak con
audiencia exacta y scope de la skill, aislando tareas por `sub` del llamante (`console-service` con `a2a:review_incident`
tiene vista transversal en `diagnosis-agent`). `diagnosis-agent` y `diagnosis-worker` cifran los payloads de Temporal con
AES-256-GCM (`MESH_TEMPORAL_CODEC_KEY`), y `make security-check` valida en vivo la matriz negativa completa.
