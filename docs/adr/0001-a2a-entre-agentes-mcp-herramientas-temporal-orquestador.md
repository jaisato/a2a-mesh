# ADR-0001: A2A entre agentes, MCP para herramientas y Temporal dentro del orquestador

- Estado: Aceptada
- Fecha: 2026-11-20

## Contexto

a2a-mesh coordina tres agentes de equipos y lenguajes distintos para gestionar una incidencia de Rodalies:
`diagnosis` (Python, LangGraph), `comms` (Java, Spring AI) y `ops` (Go). El flujo dura minutos u horas porque espera a
un humano, sobrevive a la caída de cualquier agente y no puede producir efectos laterales duplicados ni sin aprobación.
Hay tres protocolos candidatos para las piezas que se comunican:

- **A2A v1.0** define descubrimiento (Agent Cards), autenticación, tareas con estado y agentes opacos entre equipos.
- **MCP** expone herramientas y datos a un modelo: llamadas cortas y sin estado (`mesh-tools`, P4 `query_metric`, P2
  `search_*`).
- **Temporal** da ejecución durable: historial, reintentos, timeouts y espera de señales o Updates humanos.

Hay que decidir qué protocolo cruza cada frontera y dónde vive la durabilidad.

## Decisión

- Los agentes se hablan **solo por A2A**. Cada uno publica su Agent Card firmada, valida el token de servicio de
  Keycloak (audiencia y scope por skill) y se trata como una caja negra de otro equipo. Los clientes envían
  `A2A-Version: 1.0` explícita.
- Las herramientas se consumen **por MCP**: el grafo de diagnóstico llama a `mesh-tools` y a los servidores MCP de P2 y
  P4; ninguna herramienta es un agente.
- **Temporal es un detalle interno del equipo de diagnóstico**. `IncidentResponseWorkflow` corre en el worker Python,
  con cada nodo de LLM o herramientas como actividad y la aprobación humana como Update con validador. La delegación en
  `comms` y `ops` es una actividad idempotente que envía la tarea A2A y sigue su estado.
- Los agentes Java y Go **son durables por idempotencia, no por Temporal**: claves únicas por incidencia y acción en sus
  almacenes y verificación del token de aprobación, de modo que reintentar una entrega nunca duplica un aviso o un
  ticket.

## Alternativas

- **Actividades en varios lenguajes sobre un clúster Temporal compartido** (workers Java y Go escuchando colas del
  workflow Python). Descartada: acopla a los equipos por nombres de cola, versiones de workers y formato de payloads, y
  se salta el descubrimiento, la autenticación y la autorización por skill de A2A. Un orquestador comprometido podría
  ejecutar efectos directamente en las colas de otro equipo.
- **Todo por MCP** (exponer `comms` y `ops` como servidores MCP de herramientas). Descartada: MCP no modela tareas
  largas con estado, `input-required` ni agentes opacos con su propia identidad y tarjeta firmada; convertiría a los
  agentes en funciones y movería la autorización de efectos al cliente.

## Consecuencias

- La durabilidad de extremo a extremo depende de dos mecanismos: el historial de Temporal en `diagnosis` y la
  idempotencia de `comms` y `ops`. El caos (PR 14) debe demostrar ambos: 100 % de workflows terminados y 0 avisos o
  tickets duplicados con un agente caído a mitad.
- Cada agente necesita su propio almacén con clave única y su verificación del token de aprobación; no hereda reintentos
  ni timeouts de Temporal.
- El estado de las tareas A2A vive en Postgres y el workflow lo publica con una actividad idempotente; SSE queda como
  comodidad (lo fija el spike de la PR 6).
- Cambiar el SDK o el lenguaje de `comms` u `ops` no toca el workflow mientras se respete la Agent Card y el contrato
  JSON Schema.
- Las trazas cruzan las fronteras con `traceparent` en A2A y el interceptor de Temporal, no con contexto compartido de
  Temporal.
