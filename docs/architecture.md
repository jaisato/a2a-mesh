# Arquitectura

Estado tras las PR 6 y 8 del plan: el agente de diagnóstico ejecuta cada incidencia como un workflow de Temporal sobre
Postgres, con `mesh-tools`, `comms` y `ops` en Compose; la consola (PR 7) todavía no existe y aparece en línea
discontinua, igual que la delegación de `propose_ticket` desde el orquestador. Las decisiones están en
[ADR-0001](adr/0001-a2a-entre-agentes-mcp-herramientas-temporal-orquestador.md) (A2A, MCP, Temporal),
[ADR-0003](adr/0003-servidor-a2a-java.md) (`comms`), [ADR-0004](adr/0004-agente-de-diagnostico-y-registro.md)
(`diagnosis` y registro), [ADR-0005](adr/0005-ejecucion-durable-en-temporal.md) (ejecución durable) y
[ADR-0006](adr/0006-agente-de-operaciones-determinista.md) (`ops`).

```mermaid
flowchart LR
    console["Consola (PR 7)<br/>hoy: make check"] -- "A2A 1.0 JSON-RPC<br/>diagnose_incident" --> agent["diagnosis-agent<br/>(Python, a2a-sdk)"]
    agent -- "start / attach<br/>incident-&lt;hash&gt;" --> temporal["Temporal Server 1.32<br/>(cola diagnosis)"]
    agent -- "GetTask" --> db[("Postgres<br/>mesh_diagnosis · temporal<br/>· temporal_visibility")]
    temporal --- db

    subgraph worker["diagnosis-worker: IncidentResponseWorkflow"]
        direction TB
        gather["gather_context<br/>2 herramientas fijas + ≤ 4 del LLM"] --> diagnose["diagnose<br/>diagnosis.v1"]
        diagnose --> plan["plan_actions<br/>action-plan.v1 + policies.yaml"]
        plan --> delegate["delegate_notice<br/>(una actividad por acción)"]
        delegate --> report["report<br/>incident-report.v1"]
    end

    temporal <--> worker
    worker -- "publish_task_state<br/>(mesh.seq monótono)" --> db
    gather -- "MCP 2026-07-28<br/>sin estado, solo lectura" --> tools["mesh-tools<br/>(MCP, Python)"]
    tools --> world[("data/world<br/>avisos reales Renfe<br/>+ replay sintético")]
    delegate -- "registro: tarjeta firmada<br/>con kid fijado" --> registry{{"registry.yaml<br/>+ trust.json"}}
    delegate -- "A2A 1.0 JSON-RPC<br/>draft_notice (+ GetTask al reintentar)" --> comms["comms-agent<br/>(Java, Spring AI)"]
    worker -. "pendiente: propose_ticket" .-> ops["ops-agent<br/>(Go, a2a-go, sin LLM)"]
    console -. "PR 7: open_ticket<br/>con aprobación JWS" .-> ops
    ops --> store[("TicketPort interno<br/>memoria o Postgres")]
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
    T->>W: report, publish_task_state completed + artefactos
    W->>S: tarea completed (seq n)
    C->>A: GetTask
    A->>S: lee la tarea
    A-->>C: Task completed con diagnóstico, plan, borradores, informe y mesh.usage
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
| `temporal-schema`, `temporal-namespace` | `temporalio/admin-tools:1.32.2`, trabajos de un solo uso | — | 64 / 32 MiB (picos ~34 / ~16 MiB) |

Todos corren con la raíz de solo lectura, sin capacidades, `no-new-privileges` y healthcheck. Postgres corre como su usuario
(uid 999) sin pasar por root; Temporal, la UI y las herramientas, como el uid 1000 de sus imágenes; las imágenes Python y
Java y Go, con el uid 10001. En local, `compose.local.yaml` cambia al uid del host `diagnosis-agent`, `diagnosis-worker`,
`comms-agent` y `ops-agent`, que leen sus claves 0600 de `make keys` (el worker solo el fichero de confianza; `ops-agent`,
el JWKS del aprobador de test).

Postgres tiene un rol y una base por servicio (`temporal`, `temporal_visibility`, `mesh_diagnosis`), con las contraseñas
que genera `make bootstrap` y sin privilegios de superusuario; `temporal-schema` crea o actualiza los dos esquemas de Temporal
de forma idempotente y `temporal-namespace` registra el namespace `default` (retención de 72 h).

Flujo de una incidencia: `diagnose_incident` valida la entrada, guarda la tarea en `working`, arranca el workflow (o se
adjunta al de la misma incidencia) y responde al momento. En el worker, `gather_context` consulta `mesh-tools`, `diagnose` y
`plan_actions` piden JSON al LLM y lo validan contra los contratos, la política filtra el plan, `delegate_notice` resuelve
`comms` en el registro (solo tarjetas firmadas por claves fijadas) y le envía un `draft-notice-input.v1` con
`A2A-Version: 1.0` y el presupuesto restante, y `report` cierra con el informe. Tras cada nodo el workflow publica el estado y
al final la tarea A2A termina con cuatro tipos de artefacto (diagnóstico, plan, un borrador por idioma, informe) y
`mesh.usage`. Si el worker muere, otro retoma el workflow desde su historial sin repetir nodos terminados.

Tickets (`ops-agent`, hoy desde `make check`): `propose_ticket` aplica las reglas versionadas de
`internal/tickets/policy.json` (categoría por causa, prioridad por gravedad × líneas × hora punta en Madrid, texto por
plantilla) y devuelve un `ticket-proposal.v1` con su `dedupe_key`. `open_ticket` verifica antes de nada el token de
aprobación (ES256 con la clave fijada del aprobador, claims ligados a la acción, la incidencia y el SHA-256 JCS de la
propuesta tal como llega, caducidad y rol) y abre el ticket por el `TicketPort` interno: la misma propuesta aprobada o
reentregada devuelve el mismo `ticket-ref.v1`, y el `jti` queda registrado con el ticket en la misma transacción. En
Compose el almacén de `ops` sigue en memoria (Postgres ya está en el stack, pero `ops` aún no tiene base propia); el de
Postgres se prueba con Testcontainers.
