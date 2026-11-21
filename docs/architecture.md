# Arquitectura

Estado tras la PR 7a del plan: el agente de diagnóstico ejecuta cada incidencia como un workflow de Temporal sobre
Postgres, con `mesh-tools`, `comms` y `ops` en Compose; el workflow pide la propuesta de ticket a `ops`, espera la revisión
humana y solo entonces publica los avisos aprobados (`comms`) y abre los tickets aprobados (`ops`). La consola que firma
las aprobaciones (PR 7b) todavía no existe y aparece en línea discontinua; hoy hace de aprobador `scripts/approve-test.py`
con la clave de test. Las decisiones están en
[ADR-0001](adr/0001-a2a-entre-agentes-mcp-herramientas-temporal-orquestador.md) (A2A, MCP, Temporal),
[ADR-0003](adr/0003-servidor-a2a-java.md) (`comms`), [ADR-0004](adr/0004-agente-de-diagnostico-y-registro.md)
(`diagnosis` y registro), [ADR-0005](adr/0005-ejecucion-durable-en-temporal.md) (ejecución durable) y
[ADR-0006](adr/0006-agente-de-operaciones-determinista.md) (`ops`), [ADR-0007](adr/0007-revision-humana-en-el-workflow.md)
(revisión humana), [ADR-0008](adr/0008-adaptadores-a-hermanos-tras-puertos.md) (hermanos) y
[ADR-0010](adr/0010-observabilidad-otel-y-privacidad.md) (observabilidad OpenTelemetry y privacidad).

```mermaid
flowchart LR
    console["Consola (PR 7b)<br/>hoy: make check +<br/>approve-test.py"] -- "A2A 1.0 JSON-RPC<br/>diagnose_incident ·<br/>review-submission.v1" --> agent["diagnosis-agent<br/>(Python, a2a-sdk)"]
    agent -- "start / attach<br/>incident-&lt;hash&gt;" --> temporal["Temporal Server 1.32<br/>(cola diagnosis)"]
    agent -- "GetTask" --> db[("Postgres<br/>mesh_diagnosis · temporal<br/>· temporal_visibility")]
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

    temporal <--> worker
    worker -- "publish_task_state<br/>(mesh.seq monótono)" --> db
    gather -- "MCP 2026-07-28<br/>sin estado, solo lectura" --> tools["mesh-tools<br/>(MCP, Python)"]
    tools --> world[("data/world<br/>avisos reales Renfe<br/>+ replay sintético")]
    delegate -- "registro: tarjeta firmada<br/>con kid fijado" --> registry{{"registry.yaml<br/>+ trust.json"}}
    delegate -- "A2A 1.0 JSON-RPC<br/>draft_notice (+ GetTask al reintentar)" --> comms["comms-agent<br/>(Java, Spring AI)"]
    delegate -- "propose_ticket" --> ops["ops-agent<br/>(Go, a2a-go, sin LLM)"]
    effects -- "publish_notice<br/>con aprobación JWS" --> comms
    effects -- "open_ticket<br/>con aprobación JWS" --> ops
    comms --> board[("tablón de avisos<br/>Postgres mesh_comms<br/>GET /public/notices")]
    ops --> store[("TicketPort interno<br/>Postgres mesh_ops")]
    ops -. "perfil siblings<br/>TicketPort legacy-to-ai" .-> legacy["legacy-to-ai (P2)"]
    tools -. "perfil siblings<br/>mundo vivo" .-> p1["rodalies-pulse (P1)"]
    tools -. "perfil siblings<br/>MCP list_metrics/query_metric" .-> p4["pregunta-dades (P4)"]
    intake["mesh-intake<br/>(perfil siblings)"] -. "sondea /api/v1/incidents" .-> p1
    intake -. "A2A diagnose_incident" .-> agent
    worker -- "OpenAI-compatible<br/>(o LLM doble)" --> llm["LLM"]
    comms --> llm
```

```mermaid
sequenceDiagram
    participant C as Cliente A2A
    participant A as diagnosis-agent
    participant T as Temporal
    participant W as diagnosis-worker
    participant S as Postgres (tareas)
    participant M as comms-agent
    C->>A: SendMessage(diagnose-incident-input.v1)
    A->>S: tarea working (mesh.seq 0)
    A->>T: start incident-<hash> (USE_EXISTING) + attach(tarea)
    A-->>C: Task working
    T->>W: gather_context, diagnose, plan_actions (actividades)
    W->>S: publish_task_state "… finished" (seq 1, 2, 3)
    T->>W: delegate_notice(acción)
    W->>M: SendMessage messageId fijado por (workflow, acción)
    W-->>T: latido con el id de la tarea remota
    Note over W,M: si el worker muere, el reintento hace GetTask sobre ese id antes de reenviar
    T->>W: delegate_ticket(acción) → ops propose_ticket
    T->>W: open_review → review-request.v1 + JWKS del aprobador fijado
    W->>S: tarea input-required con la revisión (seq n)
    Note over T,W: la revisión sigue en el diagrama siguiente
```

El bucle de revisión ([ADR-0007](adr/0007-revision-humana-en-el-workflow.md)): el validador del Update rechaza antes de que
nada entre en el historial, los temporizadores recuerdan y escalan, y al vencer el plazo se cancela lo que nadie decidió.

```mermaid
sequenceDiagram
    participant H as Aprobador (consola PR 7b, hoy approve-test.py)
    participant A as diagnosis-agent
    participant T as Temporal (IncidentResponseWorkflow)
    participant W as diagnosis-worker
    participant M as comms-agent
    participant O as ops-agent
    H->>A: GetTask → input-required + review-request.v1
    H->>H: login, firma ES256 por acción: aud, skill, action_id, incident_id, JCS del payload final
    H->>A: SendMessage(taskId, review-submission.v1)
    A->>T: Update review
    alt el validador rechaza (revisión obsoleta, acción desconocida o repetida, aprobación inválida)
        T-->>A: rechazo, nada en el historial
        A-->>H: error InvalidParams con el código fijo
    else aceptada
        T-->>A: decisiones anotadas
        A-->>H: Task
        T->>W: side_effect(aprobación o edición) por la puerta de la política
        W->>M: publish_notice(aviso exacto + token) · DraftPolicy otra vez, jti y notice_id únicos
        W->>O: open_ticket(propuesta exacta + token) · jti y dedupe_key únicos
        Note over W,O: messageId fijado por (workflow, skill, acción), un reintento hace GetTask antes de reenviar
    end
    loop mientras quede algo sin decidir
        T->>T: remind_after → reminded · escalate_after → escalated
        T->>T: expire_after → expired: se cancela lo pendiente, nunca se aprueba
    end
    T->>W: report_reviewed → incident-report.v2, tarea completed
```

| Servicio | Imagen | Puerto local | Memoria (límite / en uso medido) |
|---|---|---|---|
| `diagnosis-agent` | `docker/python.Dockerfile`, `command: diagnosis-agent` | 127.0.0.1:18092 | 320 MiB / ~153 MiB |
| `diagnosis-worker` | misma imagen, `command: diagnosis-worker` | — (solo `/healthz` interno) | 320 MiB / ~163 MiB |
| `mesh-tools` | misma imagen, `command: mesh-tools` | 127.0.0.1:18093 | 128 MiB / ~56 MiB |
| `comms-agent` | `services/comms-agent/Dockerfile` | 127.0.0.1:18301 | 512 MiB / ~233 MiB |
| `ops-agent` | `services/ops-agent/Dockerfile` (binario estático sobre `scratch`, ~22 MB) | 127.0.0.1:18302 | 64 MiB / ~8 MiB |
| `postgres` | `postgres:17.11-bookworm` | — | 256 MiB / ~120 MiB |
| `temporal` | `temporalio/server:1.32.2` | 127.0.0.1:18090 (gRPC, solo local) | 320 MiB / ~106–140 MiB |
| `temporal-ui` | `temporalio/ui:2.58.1` (solo `compose.local.yaml`) | 127.0.0.1:18088 | 96 MiB / ~8–42 MiB |
| `temporal-schema`, `temporal-namespace` | `temporalio/admin-tools:1.32.2`, trabajos de un solo uso | — | 64 / 128 MiB (binario `temporal` ~120 MB) |
| `postgres-init` | `postgres:17.11-bookworm` (`psql`), trabajo de un solo uso en cada `up` | — | 32 MiB |
| `otel-collector` | `otel/opentelemetry-collector-contrib:0.165.0` (solo `compose.observability.yaml`) | — (4317/4318/8889 internos) | 192 MiB |
| `jaeger` | `jaegertracing/jaeger:2.23.0` (solo `compose.observability.yaml`) | 127.0.0.1:18091 (UI y API `/api/traces`) | 256 MiB |

Todos corren con la raíz de solo lectura, sin capacidades, `no-new-privileges` y healthcheck. Postgres corre como su usuario
(uid 999) sin pasar por root; Temporal, la UI y las herramientas, como el uid 1000 de sus imágenes; las imágenes Python y
Java y Go, con el uid 10001. En local, `compose.local.yaml` cambia al uid del host `diagnosis-agent`, `diagnosis-worker`,
`comms-agent` y `ops-agent`, que leen sus claves 0600 de `make keys` (el worker, el fichero de confianza y el JWKS del
aprobador de test; `ops-agent` y `comms-agent`, también ese JWKS).

Postgres tiene un rol y una base por servicio (`temporal`, `temporal_visibility`, `mesh_diagnosis`, `mesh_comms`,
`mesh_ops`), con las contraseñas que genera `make bootstrap` y sin privilegios de superusuario; `postgres-init` crea en cada
`up` los que falten y fija sus contraseñas (un volumen anterior a la PR 7 gana así `mesh_comms` y `mesh_ops`);
`temporal-schema` crea o actualiza los dos esquemas de Temporal
de forma idempotente y `temporal-namespace` registra el namespace `default` (retención de 72 h).

Flujo de una incidencia: `diagnose_incident` valida la entrada, guarda la tarea en `working`, arranca el workflow (o se
adjunta al de la misma incidencia) y responde al momento. En el worker, `gather_context` consulta `mesh-tools`, `diagnose` y
`plan_actions` piden JSON al LLM y lo validan contra los contratos, la política filtra el plan, `delegate_notice` resuelve
`comms` en el registro (solo tarjetas firmadas por claves fijadas) y le envía un `draft-notice-input.v1` con
`A2A-Version: 1.0` y el presupuesto restante, y `delegate_ticket` pide a `ops` la propuesta de ticket. Después la tarea queda
en `input-required` con la revisión (`review-request.v1`) hasta que un humano decide o vencen los plazos; lo aprobado se
publica o se abre y `report_reviewed` cierra con el informe v2. Tras cada paso el workflow publica el estado y al final la
tarea A2A termina con sus artefactos (diagnóstico, plan, un borrador por idioma, las propuestas, los avisos publicados, los
tickets abiertos, informe) y `mesh.usage`. Si el worker muere, otro retoma el workflow desde su historial sin repetir nodos
terminados ni efectos.

Tickets (`ops-agent`, hoy desde `make check`): `propose_ticket` aplica las reglas versionadas de
`internal/tickets/policy.json` (categoría por causa, prioridad por gravedad × líneas × hora punta en Madrid, texto por
plantilla) y devuelve un `ticket-proposal.v1` con su `dedupe_key`. `open_ticket` verifica antes de nada el token de
aprobación (ES256 con la clave fijada del aprobador, claims ligados a la acción, la incidencia y el SHA-256 JCS de la
propuesta tal como llega, caducidad y rol) y abre el ticket por el `TicketPort` interno: la misma propuesta aprobada o
reentregada devuelve el mismo `ticket-ref.v1`, y el `jti` queda registrado con el ticket en la misma transacción. En
Compose el almacén de `ops` está en Postgres (base `mesh_ops`, rol propio) y también se prueba con Testcontainers.
`publish_notice` (`comms`) hace lo mismo con los avisos: verifica la aprobación, vuelve a aplicar la política de borradores y
publica una vez por `notice_id` en la base `mesh_comms`; `GET /public/notices` sirve los publicados, sin datos de aprobación.

Observabilidad ([ADR-0010](adr/0010-observabilidad-otel-y-privacidad.md), [`observability.md`](observability.md)): los cinco
servicios principales (`mesh-diagnosis-agent`, `mesh-diagnosis-worker`, `mesh-tools`, `mesh-comms-agent`, `mesh-ops-agent`)
más `mesh-intake` y `siblings-relay` propagan W3C `traceparent` y aplican una lista blanca estricta antes de exportar spans o
métricas (nunca prompts, respuestas, texto de incidencias ni tokens). Con `OTEL_EXPORTER_OTLP_ENDPOINT` vacío los
exportadores quedan apagados; `compose.observability.yaml` añade `otel-collector` (`transform/redact` + `tail_sampling`) y
Jaeger v2 en `127.0.0.1:18091` para `make trace-check`, y `compose.observatory.yaml` permite apuntar a Observatory (P3).
