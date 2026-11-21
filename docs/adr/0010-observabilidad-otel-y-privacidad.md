# ADR-0010: Observabilidad OpenTelemetry, lista blanca de privacidad y muestreo

- Estado: Aceptada (PR 12 del plan, `feat/observability`)
- Fecha: 2026-11-21

## Contexto

Una incidencia de `a2a-mesh` cruza cinco servicios en tres lenguajes (`diagnosis-agent`, `diagnosis-worker` y
`mesh-tools` en Python; `comms-agent` en Java; `ops-agent` en Go) y tres protocolos (A2A v1.0 JSON-RPC, MCP Streamable
HTTP y Temporal gRPC), más `mesh-intake` y `siblings-relay` en el perfil `siblings`. Sin trazas distribuidas ni métricas
comunes, diagnosticar una latencia anómala, una delegación rechazada o el coste real por etapa exige cruzar registros de
cinco contenedores a mano.

Al mismo tiempo, los mensajes que circulan por la malla contienen texto de incidencias no confiable, prompts y respuestas
de modelos, borradores de avisos, propuestas de tickets y tokens de aprobación ES256 de un solo uso. Si cualquiera de
esos datos llega a una traza o a un evento de excepción, la telemetría se convierte en una fuga de credenciales y PII.

Además, la CI y el arranque por defecto (`make up`) deben seguir funcionando sin red externa ni dependencia de
Observatory (P3).

## Decisión

1. **Un único contexto W3C (`traceparent`) de extremo a extremo y `trace_id` en el informe.**
   - Toda frontera HTTP (A2A, MCP, `rodalies-pulse`, `pregunta-dades`, `legacy-to-ai`) y de Temporal
     (`temporalio.contrib.opentelemetry.TracingInterceptor`) propaga el contexto W3C `traceparent`.
   - En Java, donde `a2a-java` despacha `AgentExecutor` en hilos asíncronos y `NoticeService` llama al LLM en hilos
     virtuales, el contexto del span servidor se enlaza explícitamente por `messageId` y `Context.wrap` para que
     `SendMessage → invoke_agent comms-agent → chat <modelo> | publish_notice` forme un único árbol bajo el padre W3C.
   - `incident-report.v1` e `incident-report.v2` incorporan un campo opcional `trace_id` (`^[0-9a-f]{32}$`) para pasar
     directamente del informe de negocio a la traza en Jaeger o Observatory.

2. **Convenciones semánticas GenAI/A2A bajo estado *Development*.**
   - Las convenciones semánticas de OpenTelemetry para GenAI (`gen_ai.*`), agentes (`invoke_agent`), herramientas
     (`execute_tool`) y RPC/A2A/MCP siguen en estado *Development* (`semantic-conventions-genai`). En lugar de acoplar la
     malla a instrumentación automática inestable, cada servicio emite spans explícitos con un catálogo reducido y
     coherente entre Python, Java y Go: `SendMessage`/`GetTask` (`a2a.method.name`, `a2a.protocol.version`,
     `a2a.task.id`, `a2a.task.state`), `invoke_agent <agente>`, `chat <modelo>` (`gen_ai.request.model`,
     `gen_ai.response.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `observatory.cost.usd`,
     `observatory.feature`), `tools/call` / `execute_tool <herramienta>`, `open_review`, `publish_notice` y
     `open_ticket` (`mesh.skill`, `mesh.result`).
   - El prefijo `observatory.*` mantiene compatibilidad directa con los paneles y el conector `spanmetrics` de
     Observatory (P3).

3. **Privacidad por lista blanca estricta en código más defensa en profundidad en el colector.**
   - Los tres lenguajes aplican la misma lista blanca cerrada de claves (`RESOURCE_KEYS`, `SPAN_KEYS`, `EVENT_KEYS`,
     `METRIC_KEYS`) en un `SpanProcessor` / `SpanExporter` propio antes de que cualquier span salga del SDK, y una vista
     de métricas que descarta cualquier dimensión fuera de lista.
   - Toda cadena libre con espacios o fuera de formato código/identificador, todo NIF/NIE/IBAN español (con límites de
     palabra `\b` para no alterar UUID válidos) y toda descripción de estado de error se sustituyen por `redacted` o se
     vacían; en eventos de excepción solo sobrevive `exception.type` (nunca `exception.message` ni `exception.stacktrace`).
   - En `comms-agent`, Spring AI desactiva explícitamente la captura y el registro de prompts y respuestas
     (`spring.ai.chat.observations.include-prompt=false`, `include-completion=false`, `log-prompt=false`,
     `log-completion=false`) y el autoconfigurador OTLP de Spring Boot se apaga para que `TelemetryConfig` sea el único
     dueño del SDK.
   - El colector propio añade `transform/redact` con las mismas eliminaciones que Observatory (`gen_ai.prompt`,
     `gen_ai.completion`, `gen_ai.input.messages`, `gen_ai.output.messages`, `input.value`, `output.value`, etc.) como
     segunda barrera por si una dependencia futura añadiese atributos inesperados.

4. **Muestreo en dos niveles: *head* basado en padre + *tail* en el colector.**
   - En los servicios, `OTEL_TRACES_SAMPLER` usa `parentbased_always_on` por defecto para garantizar que ningún servicio
     aguas abajo corte una traza a medias.
   - En `docker/observability/otel-collector.yaml`, `tail_sampling` conserva el 100 % de las trazas con error, el 100 %
     de las trazas con latencia superior a 3 s y un porcentaje base configurable por `OTEL_TAIL_SAMPLING_BASELINE_PCT`
     (10 % en producción/Observatory; 100 % por defecto en `compose.observability.yaml` para que `make trace-check` nunca
     pierda la traza de prueba por azar).

5. **Sin exportadores por defecto; colector propio + Jaeger v2 en local y overlay opcional para Observatory.**
   - Si `OTEL_EXPORTER_OTLP_ENDPOINT` (y sus variantes por señal) está vacío, Python, Java y Go no instancian
     exportadores OTLP: `make up` y los tests unitarios no generan tráfico ni errores de conexión.
   - `compose.observability.yaml` añade `otel/opentelemetry-collector-contrib` y `jaegertracing/jaeger` v2 fijados por
     digest (Jaeger UI en `127.0.0.1:18091`) y permite validar la continuidad real entre los cinco servicios con
     `make trace-check` tanto en local como en `.github/workflows/integration.yml`.
   - `compose.observatory.yaml` conecta los mismos servicios a la red externa `observatory_default` de Observatory (P3) y
     exporta al colector de P3; `docker/observability/grafana/a2a-mesh.json` aporta el dashboard listo para importar.

6. **Determinismo en Temporal.**
   - Toda métrica emitida dentro de `IncidentResponseWorkflow` (`mesh.incidents.started`, `mesh.incidents.completed`,
     `mesh.escalations`) comprueba `if not workflow.unsafe.is_replaying():`, garantizando que los 16 historiales
     congelados de `tests/workflow/test_replay.py` se repiten sin fallos ni doble conteo.

## Alternativas

- **Usar instrumentación automática (agentes Java/Python) con lista negra de atributos.** Descartada: las librerías
  cambian nombres de atributos entre versiones y una lista negra falla abierta ante un atributo nuevo con contenido del
  prompt o del token.
- **Depender de Observatory (P3) para `make trace-check` y la CI.** Descartada: acoplaría la CI de `a2a-mesh` a otro
  repositorio, rompiendo el aislamiento fijado en ADR-0008.
- **Activar OTLP siempre apuntando a `localhost:4318`.** Descartada: ensucia los logs con errores de exportación en
  tests unitarios y en despliegues mínimos sin colector.

## Consecuencias

- Cada lenguaje mantiene su propio test de privacidad con exportador en memoria (`InMemorySpanExporter` /
  `tracetest.InMemoryExporter`) que recorre un escenario completo con secretos y PII plantados y verifica la lista blanca
  en todos los atributos, eventos, enlaces y métricas.
- Cuando las convenciones semánticas GenAI/A2A alcancen estado estable, actualizar los nombres de atributo requiere
  sincronizar las tres tablas `SPAN_KEYS` y el dashboard `a2a-mesh.json`, un coste acotado por estar centralizado en un
  fichero por lenguaje.
- `siblings-relay` gana además registros de aviso con limitación de ráfaga y el contador `mesh.relay.refused`
  (seguimiento de la PR 11).
