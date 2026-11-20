# Arquitectura

Estado tras la PR 5 del plan: el agente de diagnóstico, `mesh-tools` y `comms` corren en Compose; la consola (PR 7),
Temporal (PR 6) y `ops` (PR 8) todavía no existen y aparecen en línea discontinua. Las decisiones están en
[ADR-0001](adr/0001-a2a-entre-agentes-mcp-herramientas-temporal-orquestador.md) (A2A, MCP, Temporal),
[ADR-0003](adr/0003-servidor-a2a-java.md) (`comms`) y [ADR-0004](adr/0004-agente-de-diagnostico-y-registro.md)
(`diagnosis` y registro).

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
    diagnosis -. "PR 8: propose_ticket" .-> ops["ops-agent (Go)"]
    diagnosis -- "OpenAI-compatible<br/>(o LLM doble)" --> llm["LLM"]
    comms --> llm
```

| Servicio | Imagen | Puerto local | Memoria (límite / en uso tras `make check`) |
|---|---|---|---|
| `diagnosis-agent` | `docker/python.Dockerfile`, `command: diagnosis-agent` | 127.0.0.1:18092 | 256 MiB / ~117 MiB |
| `mesh-tools` | misma imagen, `command: mesh-tools` | 127.0.0.1:18093 | 128 MiB / ~56 MiB |
| `comms-agent` | `services/comms-agent/Dockerfile` | 127.0.0.1:18301 | 512 MiB / ~242 MiB |

Todos corren con la raíz de solo lectura, sin capacidades, `no-new-privileges` y healthcheck, con el uid 10001 de sus
imágenes. En local, `compose.local.yaml` cambia al uid del host solo `diagnosis-agent` y `comms-agent`, que leen sus claves
0600 de `make keys` (y `diagnosis-agent`, el fichero de confianza); `mesh-tools` no lee secretos y sigue con el 10001.

Flujo de una incidencia: `diagnose_incident` valida la entrada, `gather_context` consulta `mesh-tools`, `diagnose` y
`plan_actions` piden JSON al LLM y lo validan contra los contratos, la política filtra el plan, `delegate_drafts` resuelve
`comms` en el registro (solo tarjetas firmadas por claves fijadas) y le envía un `draft-notice-input.v1` con
`A2A-Version: 1.0` y el presupuesto restante, y `report` cierra con el informe. La tarea A2A termina con cuatro tipos de
artefacto (diagnóstico, plan, un borrador por idioma, informe) y `mesh.usage`.
