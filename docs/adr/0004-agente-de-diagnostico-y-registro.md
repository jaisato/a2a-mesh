# ADR-0004: Agente de diagnóstico (grafo listo para Temporal) y registro de agentes con claves fijadas

- Estado: Aceptada
- Fecha: 2026-11-20

## Contexto

`diagnosis` es el agente orquestador en Python: recibe una incidencia por A2A (skill `diagnose_incident`), reúne contexto
con herramientas MCP de solo lectura (`mesh-tools`), diagnostica, propone acciones y delega los borradores de aviso en
`comms` (Java, [ADR-0003](0003-servidor-a2a-java.md)). La PR 6 lo ejecutará sobre Temporal con `temporalio-langgraph`: el
grafo corre en el workflow, cada nodo es una actividad, las funciones de enrutado corren en el workflow y deben ser
deterministas, solo vale `InMemorySaver`, cada mensaje necesita id explícito y una actividad no puede llamar a
`interrupt()` más de una vez. Además el texto de las alertas es no confiable (puede traer inyección de prompt) y el plan
lo escribe un LLM, así que nada de lo que decida el modelo puede añadir efectos laterales, idiomas ni acciones fuera de
`policies.yaml`. Antes de delegar hay que saber que el agente al otro lado es quien dice ser.

## Decisión

**Grafo** (LangGraph 1.2, `StateGraph`): `gather_context → diagnose → plan_actions → delegate_drafts → report`, con una sola
función de enrutado, pura (`route_after_plan`: sin acciones salta a `report`).

- Pensado para Temporal desde ya: el estado es JSON plano (`TypedDict`), los campos acumulativos (`steps`, `usage`,
  `llm_calls`) son de solo añadir, cada nodo es función de su estado de entrada (sus únicos efectos son llamadas de lectura
  a herramientas, llamadas al LLM y una delegación idempotente por `action_id`), los mensajes llevan id explícito, no hay
  checkpointer persistente ni `interrupt()`. La PR 6 sustituye el `IncidentRunner` en proceso por el workflow sin tocar el
  servidor A2A.
- **Herramientas: primero deterministas, luego agénticas con tope.** `get_line_status` y `get_active_incidents` se llaman
  siempre para las líneas de la incidencia: el diagnóstico nunca depende de que el modelo se acuerde de mirar. Después el
  LLM puede pedir más contexto, con un máximo de 4 rondas y 4 llamadas pedidas (cuentan también las de herramientas que no
  existen), solo entre las que el servidor anuncia de solo lectura. Así la trayectoria es reproducible y acotada en coste.
- **Salidas del LLM como JSON validado contra el contrato** (`diagnosis.v1`, `action-plan.v1`), con un reintento de
  reparación que le devuelve los punteros y palabras clave rotos (nunca los valores) y, si falla, un diagnóstico o plan
  determinista de baja confianza (confianza 0,2; plan: un solo `draft_notice`). Se usa el modo JSON del endpoint
  compatible con OpenAI y nuestra validación, no `with_structured_output`: el esquema sigue siendo la única fuente de
  reglas. No se usa `create_agent` ni `langchain-mcp-adapters`: el bucle acotado cabe en un nodo y un adaptador pequeño
  sobre `mcp` 2.3 (protocolo 2026-07-28 sin estado) basta.
- **El plan pasa por la política fuera del LLM**: se descartan (y se registran) las skills desconocidas o con efectos, cada
  skill cabe como mucho `max_per_incident` veces (1) y el plan, 5 acciones. Los idiomas del aviso los fija la política
  por línea (ca + es; + en en la R2 Nord, que llega al aeropuerto) y los ids de acción los pone el grafo:
  `act-<sha256(incident_id)[:12]>-<skill>-<posición>`, inyectivos y estables entre reejecuciones.
- **La descripción de la incidencia es dato**: viaja entre delimitadores `UNTRUSTED_DATA` (con los centinelas
  neutralizados), igual que la salida de las herramientas; las heurísticas de inyección (adaptadas de `agentmesh`) solo
  marcan, y la marca queda en el informe.
- **Libro de presupuesto**: cada respuesta del LLM se apunta (`usage.v1`, estimado y marcado si la pasarela no informa) y
  el consumo de `comms` llega en su `mesh.usage`. Con menos de `llm_call_floor_tokens` (2000) disponibles, el paso de LLM
  usa su alternativa determinista; `comms` recibe lo que queda en `budget.remaining_tokens`. El límite por tarea es
  `MESH_TASK_TOKEN_BUDGET` (60 000 por defecto) o el presupuesto del llamante si es menor.
- **Informe final como contrato** (`incident-report.v1`): pasos, herramientas, marcas, descartes de la política,
  acciones delegadas y libro de consumo. Ningún campo puede decir que algo está aprobado.

**Registro de agentes con claves fijadas, sin TOFU.** `config/registry.yaml` nombra cada agente al que se puede delegar
(URL base, URL del JWKS y skills esperadas) y el fichero de confianza (`MESH_TRUST_FILE`, lo escribe `make keys`) fija,
por agente, los `kid` que pueden firmar su tarjeta. Una tarjeta solo se usa si su firma (JWS sobre JCS, verificada con
`a2a.utils.signing`) valida contra una clave del JWKS cuyo `kid` está fijado **y** es la huella RFC 7638 de esa clave (así
el JWKS no puede colar otra clave con un `kid` fijado), anuncia solo skills esperadas, se llama como el agente y ofrece una
interfaz JSON-RPC A2A 1.x en el origen configurado. El `jku` de la cabecera nunca se sigue. Tarjeta y JWKS se leen sin
compresión y con tope de 64 KiB, y la tarjeta verificada se cachea con TTL. Cualquier fallo es `UntrustedAgentError`.

**Servidor A2A** con `a2a-sdk` 1.3.0 (JSON-RPC, almacén de tareas en memoria hasta la PR 6): firma su tarjeta al arrancar
(ES256, `kid` = huella RFC 7638, JWKS en `/.well-known/jwks.json`), rechaza sin `A2A-Version: 1.x` con un error fijo que no
repite el valor recibido, rechaza la entrada que no cumple `diagnose-incident-input.v1` sin devolverla y termina con un
artefacto por contrato. El cliente hacia `comms` construye él mismo el transporte JSON-RPC con la cabecera fijada en
lugar de dejar que `ClientFactory` elija el de compatibilidad 0.3.

**Entornos**: como `comms`, `MESH_ENV` sin definir es producción y ahí se niegan el LLM doble y el mundo grabado
(sintético) de `mesh-tools`; solo `local` y `test` los permiten.

## Alternativas

- **TOFU (fiarse de la primera tarjeta vista).** Descartado: el primer contacto es justo cuando un atacante en la red o un
  contenedor equivocado puede presentar su clave, y en la PR 7 la consola firma aprobaciones a partir de lo que diga el
  registro.
- **Fijar solo el `kid` sin comprobar la huella.** Descartado: el JWKS lo sirve el propio agente, que podría publicar otra
  clave con el mismo `kid`.
- **Agente ReAct libre (`create_agent`) con todas las herramientas.** Descartado: trayectoria y coste no acotados, y un
  nodo con un bucle interno arbitrario encaja peor como actividad idempotente de Temporal.
- **`with_structured_output` o esquemas pydantic.** Descartado por ahora: duplicaría las reglas de `contracts/` y daría
  errores con otra semántica; la reparación con punteros del contrato es más precisa.
- **`langchain-mcp-adapters`.** No hace falta: el grafo solo lista herramientas de lectura y llama una con timeout.

## Consecuencias

- La PR 6 puede envolver los mismos nodos como actividades; el `IncidentRunner` ya separa servidor y ejecución.
- Una tarjeta nueva o una rotación de clave exige regenerar el fichero de confianza; no hay alta automática. **Rotación
  en local**: borrar la clave del agente (`.local/keys/<agente>.pem`) y ejecutar `make keys down up`. `make keys` genera
  la clave nueva y, como el fichero de confianza depende de las claves, vuelve a escribir `trust.json` con la huella
  nueva (la antigua deja de estar fijada); `down up` hace falta porque los contenedores en marcha conservan el secreto
  montado al crearlos (el agente seguiría firmando con la clave vieja) y el registro solo lee el fichero de confianza al
  arrancar. Las tarjetas ya verificadas se cachean como mucho `cache_ttl_seconds` (300 s).
- La política decide idiomas, canales permitidos, número de acciones e ids: un LLM persuadido por la alerta solo consigue
  descartes registrados en el informe.
- El modo JSON depende de que la pasarela acepte `response_format: json_object`; si no, el contrato rechaza la respuesta y
  actúa la alternativa determinista.
- `mesh-tools` responde hoy desde una instantánea con avisos reales de Renfe y datos sintéticos de rodalies-pulse
  ([`data/README.md`](../../data/README.md)); la PR 11 conecta las fuentes reales detrás del mismo puerto.
