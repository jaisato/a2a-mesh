# Arquitectura

Estado tras la PR 8 del plan: el agente de diagnóstico, `mesh-tools`, `comms` y `ops` corren en Compose; la consola
(PR 7) y Temporal (PR 6) todavía no están en `main` y aparecen en línea discontinua, igual que la delegación de
`propose_ticket` desde el orquestador. Las decisiones están en
[ADR-0001](adr/0001-a2a-entre-agentes-mcp-herramientas-temporal-orquestador.md) (A2A, MCP, Temporal),
[ADR-0003](adr/0003-servidor-a2a-java.md) (`comms`), [ADR-0004](adr/0004-agente-de-diagnostico-y-registro.md)
(`diagnosis` y registro) y [ADR-0006](adr/0006-agente-de-operaciones-determinista.md) (`ops`).

```mermaid
flowchart LR
    console["Consola (PR 7)<br/>hoy: make check"] -- "A2A 1.0 JSON-RPC<br/>diagnose_incident" --> diagnosis

    subgraph diagnosis["diagnosis-agent (Python, a2a-sdk)"]
        direction TB
        gather["gather_context<br/>2 herramientas fijas + ≤ 4 del LLM"] --> diagnose["diagnose<br/>diagnosis.v1"]
        diagnose --> plan["plan_actions<br/>action-plan.v1 + policies.yaml"]
        plan --> delegate["delegate_drafts"]
        delegate --> report["report<br/>incident-report.v1"]
    end

    gather -- "MCP 2026-07-28<br/>sin estado, solo lectura" --> tools["mesh-tools<br/>(MCP, Python)"]
    tools --> world[("data/world<br/>avisos reales Renfe<br/>+ replay sintético")]
    delegate -- "registro: tarjeta firmada<br/>con kid fijado" --> registry{{"registry.yaml<br/>+ trust.json"}}
    delegate -- "A2A 1.0 JSON-RPC<br/>draft_notice" --> comms["comms-agent<br/>(Java, Spring AI)"]
    diagnosis -. "PR 6" .-> temporal["Temporal"]
    diagnosis -. "pendiente: propose_ticket" .-> ops["ops-agent<br/>(Go, a2a-go, sin LLM)"]
    console -. "PR 7: open_ticket<br/>con aprobación JWS" .-> ops
    ops --> store[("TicketPort interno<br/>memoria o Postgres")]
    ops -. "PR 11" .-> legacy["legacy-to-ai"]
    diagnosis -- "OpenAI-compatible<br/>(o LLM doble)" --> llm["LLM"]
    comms --> llm
```

| Servicio | Imagen | Puerto local | Memoria (límite / en uso tras `make check`) |
|---|---|---|---|
| `diagnosis-agent` | `docker/python.Dockerfile`, `command: diagnosis-agent` | 127.0.0.1:18092 | 256 MiB / ~117 MiB |
| `mesh-tools` | misma imagen, `command: mesh-tools` | 127.0.0.1:18093 | 128 MiB / ~56 MiB |
| `comms-agent` | `services/comms-agent/Dockerfile` | 127.0.0.1:18301 | 512 MiB / ~242 MiB |
| `ops-agent` | `services/ops-agent/Dockerfile` (binario estático sobre `scratch`, ~22 MB) | 127.0.0.1:18302 | 64 MiB / ~8 MiB |

Todos corren con la raíz de solo lectura, sin capacidades, `no-new-privileges` y healthcheck, con el uid 10001 de sus
imágenes. En local, `compose.local.yaml` cambia al uid del host solo `diagnosis-agent`, `comms-agent` y `ops-agent`, que
leen sus claves 0600 de `make keys` (`diagnosis-agent`, también el fichero de confianza; `ops-agent`, el JWKS del
aprobador de test); `mesh-tools` no lee secretos y sigue con el 10001.

Flujo de una incidencia: `diagnose_incident` valida la entrada, `gather_context` consulta `mesh-tools`, `diagnose` y
`plan_actions` piden JSON al LLM y lo validan contra los contratos, la política filtra el plan, `delegate_drafts` resuelve
`comms` en el registro (solo tarjetas firmadas por claves fijadas) y le envía un `draft-notice-input.v1` con
`A2A-Version: 1.0` y el presupuesto restante, y `report` cierra con el informe. La tarea A2A termina con cuatro tipos de
artefacto (diagnóstico, plan, un borrador por idioma, informe) y `mesh.usage`.

Tickets (`ops-agent`, hoy desde `make check`): `propose_ticket` aplica las reglas versionadas de
`internal/tickets/policy.json` (categoría por causa, prioridad por gravedad × líneas × hora punta en Madrid, texto por
plantilla) y devuelve un `ticket-proposal.v1` con su `dedupe_key`. `open_ticket` verifica antes de nada el token de
aprobación (ES256 con la clave fijada del aprobador, claims ligados a la acción, la incidencia y el SHA-256 JCS de la
propuesta tal como llega, caducidad y rol) y abre el ticket por el `TicketPort` interno: la misma propuesta aprobada o
reentregada devuelve el mismo `ticket-ref.v1`, y el `jti` queda registrado con el ticket en la misma transacción. En
Compose el almacén es en memoria hasta que la PR 6 traiga Postgres; el de Postgres se prueba con Testcontainers.
