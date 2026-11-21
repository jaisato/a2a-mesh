# ADR-0012: A2A frente a MCP — cuándo usar cada protocolo (y dónde entra Temporal)

- Estado: Aceptada (PR 16 del plan, cierre de portfolio)
- Fecha: 2026-11-21
- Relacionado con: [ADR-0001](0001-a2a-entre-agentes-mcp-herramientas-temporal-orquestador.md), [ADR-0005](0005-ejecucion-durable-en-temporal.md), [ADR-0008](0008-adaptadores-a-hermanos-tras-puertos.md), [ADR-0011](0011-oauth2-client-credentials-mtls-y-cifrado-temporal.md)

## Contexto

En 2026, dos protocolos abiertos dominan la arquitectura de sistemas con agentes: **MCP** (*Model Context Protocol*, versión `2026-07-28`) y **A2A** (*Agent2Agent*, especificación `v1.0.1`). Un error frecuente al diseñar plataformas multiagente es tratarlos como competidores excluyentes: o bien exponer cada agente como una herramienta MCP («todo por MCP»), o bien envolver cada consulta de base de datos como un agente A2A («todo por A2A»), o bien compartir un clúster de orquestación (Temporal) como bus directo entre equipos.

Tras implementar **a2a-mesh** de extremo a extremo —con tres agentes A2A en Python, Java y Go, dos servidores MCP (`mesh-tools` propio y P4 `pregunta-dades`), un flujo durable en Temporal y pruebas de conformidad TCK y caos 7 × 50— recogemos aquí la regla de decisión operativa y la matriz de criterios que han demostrado funcionar de forma verificable en Compose, CI, conformidad A2A TCK `MUST`, caos 7 × 50 y `make prod-smoke`.

## Decisión

Usamos **cada protocolo exactamente en la frontera para la que fue diseñado**, sin solapar responsabilidades:

| Dimensión | **MCP (`2026-07-28`)** | **A2A (`v1.0`)** | **Temporal (`1.32`)** |
|---|---|---|---|
| **Qué conecta** | Un agente con sus herramientas y fuentes de datos | Equipos y agentes autónomos opacos entre sí | Pasos internos, temporizadores y espera humana dentro de **un solo equipo** |
| **En `a2a-mesh`** | `diagnosis-worker` → `mesh-tools` (y `mesh-tools` → P4 `pregunta-dades`) | `console` / `mesh-intake` → `diagnosis-agent`; `diagnosis-worker` → `comms-agent` y `ops-agent` | Interno a `diagnosis` (`IncidentResponseWorkflow`, cola `diagnosis`) |
| **Estado y duración** | Llamadas cortas, sin estado (*stateless*), respuesta inmediata | Tareas con ciclo de vida (`submitted`, `working`, `input-required`, `completed`, `rejected`, `failed`) que pueden durar minutos u horas | Historial durable por días, reintentos con backoff, `heartbeat`, `Update` con validador y timers |
| **Descubrimiento y confianza** | Lista blanca fija de herramientas (`tools/list`, esquema de entrada/salida) | **Agent Card firmada** (JWS ES256 sobre RFC 8785 JCS) verificada contra claves fijadas (`trust.json`), anunciando skills y `securitySchemes` | Registro interno de workflows y actividades en código; no se expone fuera del equipo |
| **Autorización** | Token del llamante (por ejemplo OAuth2 `metrics:read` en P4) sobre recursos de lectura | **Doble credencial** en efectos laterales: OAuth2 RS256 por `aud` + scope de skill (`a2a:publish_notice`, `a2a:open_ticket`) **más** JWS ES256 humano ligado al payload exacto | Validador síncrono del `Update` antes de aceptar nada en el historial; payloads cifrados en cliente (AES-256-GCM) |
| **Durabilidad** | El llamante reintenta; las herramientas de consulta son idempotentes por lectura | Cada agente es durable por **idempotencia propia** en su BD (`drafted_messages`, `published_notices`, `tickets`, `used_jti`) | Replay determinista del historial (16 historiales congelados) y reconciliador `mesh-reconcile` |
| **Acoplamiento entre equipos** | Mínimo si las herramientas son de solo lectura y versionadas | Desacoplamiento total de lenguaje y runtime (Python ↔ Java ↔ Go); solo comparten contratos JSON Schema 2020-12 | Alto acoplamiento (colas, nombres de actividad, versionado con `workflow.patched`): **solo dentro de un equipo** |

### Regla práctica en cuatro preguntas

Antes de elegir protocolo para una nueva capacidad, responder en orden:

1. **¿Es una consulta o operación determinista sin identidad de equipo, sin ciclo de vida propio y con respuesta en segundos?** → **MCP** (ejemplo: `get_line_status`, `get_weather`, `query_metric` en P4).
2. **¿Pertenece a otro equipo o runtime, tiene su propia política/LLM/BD, necesita descubrimiento firmado, tareas consultables (`GetTask`) o debe verificar por sí misma una aprobación humana antes de ejecutar un efecto lateral?** → **A2A v1.0** (ejemplo: `comms-agent` en Java con `draft_notice`/`publish_notice`, `ops-agent` en Go con `propose_ticket`/`open_ticket`).
3. **¿Necesita sobrevivir a caídas de proceso durante horas, esperar decisiones humanas con escalado temporal y no repetir nodos LLM ya pagados?** → **Temporal dentro del agente orquestador**, nunca compartido como API pública entre equipos.
4. **¿Es un sistema heredado que ya expone una API REST idempotente con `Idempotency-Key`?** → **Adaptador tras puerto hexagonal** dentro del agente dueño del dominio (`TicketPort` en `ops-agent` hacia P2 `legacy-to-ai`, [ADR-0008](0008-adaptadores-a-hermanos-tras-puertos.md)), nunca exponer la API heredada directamente al LLM.

## Evidencia recogida durante la implementación

- **Por qué no «todo por MCP»**: durante la fase de caos (PR 14), matar `comms-agent` en medio de `draft_notice` o `publish_notice` demostró el valor de la semántica de tareas A2A (`SendMessage` con `messageId` estable + `GetTask` reanudable + estado terminal `TASK_STATE_REJECTED` diferenciado de `TASK_STATE_FAILED`). En MCP una llamada fallida no distingue entre rechazo de autorización criptográfica y caída de transporte sin inventar convenciones ad hoc, ni permite a un agente publicar su `AgentCard` firmada con `securitySchemes` por skill.
- **Por qué no «todo por A2A»**: envolver las 5 herramientas de solo lectura de Rodalies (`get_line_status`, `get_active_incidents`, `get_line_punctuality`, `get_weather`, `find_similar_tickets`) en agentes A2A habría añadido tarjetas firmadas, almacenes de tareas y máquinas de estado innecesarias donde un servidor MCP *stateless* (`mesh-tools`, ~74 MiB RSS) entrega datos acotados y auditables en milisegundos.
- **Por qué no «Temporal compartido entre Python, Java y Go»**: en la PR 14 subimos `DELEGATION_ATTEMPTS` de 4 a 6 solo en el orquestador Python sin tocar una sola línea ni redesplegar `comms-agent` (Java) ni `ops-agent` (Go). Con un clúster Temporal compartido entre equipos, cambios en payloads, codecs AES-256-GCM o colas de tareas acoplarían despliegues de los tres lenguajes y debilitarían el aislamiento de credenciales: un worker comprometido podría encolar efectos directamente en el dominio de otro equipo.
- **Límite de tres agentes**: mantener exactamente tres agentes A2A (`diagnosis`, `comms`, `ops`) evitó sobreingeniería, mantuvo la huella en ~1,58 GiB en reposo (~2,00 GiB tras 350 incidencias de caos) y permitió pasar el A2A TCK nivel `MUST` sobre el 100 % de los servidores de la malla (`diagnosis-agent` 67/0, `comms-agent` y `ops-agent` 66/1 con el único falso positivo upstream `DM-SERIAL-001`).

## Consecuencias

- Las preguntas de diseño de nuevas capacidades tienen una frontera inequívoca: **herramienta de lectura = MCP**; **capacidad autónoma o efecto lateral con política propia = agente A2A**; **durabilidad de flujo largo = Temporal interno al orquestador**.
- La trazabilidad distribuida cruza las tres capas con un único estándar (W3C `traceparent` en OpenTelemetry, [ADR-0010](0010-observabilidad-otel-y-privacidad.md)), produciendo una sola traza continua de ~93–94 spans desde la consola hasta el ticket y el aviso sin filtrar prompts ni tokens.
- Cualquier evolución futura (por ejemplo sustituir `comms-agent` por otro runtime o conectar `ops-agent` a otro gestor de tickets) queda contenida tras la Agent Card, el contrato JSON Schema 2020-12 y el puerto del agente.
