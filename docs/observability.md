# Observabilidad

Guía operativa de trazas y métricas OpenTelemetry en `a2a-mesh` ([ADR-0010](adr/0010-observabilidad-otel-y-privacidad.md)).

## Convenciones comunes

| Servicio | `service.name` por defecto | Lenguaje | Fronteras que propaga |
|---|---|---|---|
| `console` | `mesh-console` | Python | UI / acción de operador → A2A cliente a `diagnosis-agent`, HTTP a `comms-agent` |
| `diagnosis-agent` | `mesh-diagnosis-agent` | Python | A2A servidor → Temporal `StartWorkflow` |
| `diagnosis-worker` | `mesh-diagnosis-worker` | Python | Temporal → MCP cliente, A2A cliente, LLM |
| `mesh-tools` | `mesh-tools` | Python | MCP servidor → HTTP a P1 y MCP a P4 |
| `comms-agent` | `mesh-comms-agent` | Java | A2A servidor → `invoke_agent` → LLM / `publish_notice` |
| `ops-agent` | `mesh-ops-agent` | Go | A2A servidor → `invoke_agent` → `open_ticket` → HTTP a P2 |
| `mesh-intake` | `mesh-intake` | Python | Sondeo HTTP a P1 → A2A cliente a `diagnosis-agent` |
| `siblings-relay` | `mesh-relay` | Python | Métricas de conexiones rechazadas (`mesh.relay.refused`) |

- **Entorno**: `deployment.environment.name` toma el valor de `MESH_ENV` (`production` si no está definido).
- **Propagación**: W3C Trace Context (`traceparent`) en todas las fronteras HTTP y en Temporal.
- **Activación**: si `OTEL_EXPORTER_OTLP_ENDPOINT` (y sus variantes por señal) está vacío, ningún servicio abre conexiones
  OTLP. Variables estándar soportadas en los tres lenguajes: `OTEL_SERVICE_NAME`, `OTEL_EXPORTER_OTLP_ENDPOINT`,
  `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`, `OTEL_TRACES_EXPORTER`,
  `OTEL_METRICS_EXPORTER`, `OTEL_TRACES_SAMPLER` (`parentbased_always_on` por defecto) y `OTEL_TRACES_SAMPLER_ARG`.
- **Correlación con negocio**: `incident-report.v1` e `incident-report.v2` incluyen el campo opcional `trace_id`
  (32 dígitos hexadecimales en minúscula) cuando la ejecución corre con trazado activo.

## Catálogo de spans, privacidad y métricas

### Spans principales

- Frontera A2A: `SendMessage`, `GetTask`, `CancelTask`, `ListTasks` (`a2a.method.name`, `a2a.protocol.version=1.0`,
  `a2a.task.id`, `a2a.task.state`).
- Flujo duradero Temporal: `StartWorkflow:IncidentResponseWorkflow` y `invoke_workflow IncidentResponseWorkflow`
  (con las actividades `gather_context`, `diagnose`, `plan_actions`, `delegate_notice`, `delegate_ticket`,
  `open_review`, `side_effect`, `report_reviewed`).
- Ejecución de agentes y modelos: `invoke_agent <agente>`, `chat <modelo>` (`gen_ai.request.model`,
  `gen_ai.response.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `observatory.cost.usd`,
  `observatory.feature`).
- Herramientas MCP: `tools/call` y `execute_tool <herramienta>` (`mcp.method.name`, `gen_ai.tool.name`).
- Revisión humana y efectos: `open_review`, `publish_notice` y `open_ticket` (`mesh.skill`, `mesh.result` con códigos
  fijos como `published`, `opened`, `approval_payload`, `approval_expired`, `unavailable`).

### Invariante de privacidad

Prompts, respuestas de LLM, textos de incidencias, borradores, propuestas, tokens de aprobación ES256, claims, NIF/NIE,
IBAN y mensajes de excepción **nunca** salen en trazas ni métricas:

1. Los tres lenguajes filtran todos los spans mediante un `SpanProcessor` / `SpanExporter` de lista blanca estricta
   (`a2a_mesh.telemetry.redaction`, `TelemetryRedaction`, `internal/telemetry/redaction.go`) y restringen los atributos
   de métricas mediante una vista (`View`).
2. `comms-agent` desactiva expresamente la captura de prompts y respuestas de Spring AI
   (`include-prompt=false`, `include-completion=false`).
3. El colector OTel (`docker/observability/otel-collector.yaml`) aplica además `transform/redact` como segunda barrera.

### Métricas

| Métrica | Tipo / unidad | Atributos permitidos | Emisor |
|---|---|---|---|
| `mesh.incidents.started` | Counter `{incident}` | — | `diagnosis-worker` |
| `mesh.incidents.completed` | Counter `{incident}` | `mesh.outcome` | `diagnosis-worker` |
| `mesh.review.wait` | Histogram `s` | `mesh.outcome` | `diagnosis-worker` |
| `mesh.escalations` | Counter `{escalation}` | `mesh.stage` (`reminded`, `escalated`, `expired`) | `diagnosis-worker` |
| `mesh.side_effects` | Counter `{effect}` | `mesh.skill`, `mesh.result` | `diagnosis-worker`, `comms-agent`, `ops-agent` |
| `gen_ai.client.token.usage` | Histogram `{token}` | `gen_ai.operation.name`, `gen_ai.request.model`, `gen_ai.response.model`, `gen_ai.token.type`, `observatory.feature` | `diagnosis-worker`, `comms-agent` |
| `mesh.llm.cost` | Counter `USD` | `gen_ai.operation.name`, `gen_ai.request.model`, `gen_ai.response.model`, `observatory.feature` | `diagnosis-worker`, `comms-agent` |
| `mesh.a2a.errors` | Counter `{error}` | `a2a.method.name`, `error.type` | `console`, `diagnosis-agent`, `diagnosis-worker`, `comms-agent`, `ops-agent` |
| `mesh.relay.refused` | Counter `{connection}` | `mesh.reason` (`peer_not_allowed`, `connection_cap`) | `siblings-relay` |

## Ejecución local con Jaeger v2

Levanta la malla junto con `otel-collector` y `jaeger` (UI publicada solo en loopback):

```bash
make keys up-observability
make check
make trace-check
```

- **Jaeger UI**: abre `http://127.0.0.1:18091` (puerto configurable con `MESH_JAEGER_PORT`).
- **Muestreo**: `docker/observability/otel-collector.yaml` aplica *tail sampling* (100 % errores, 100 % trazas > 3 s y
  un porcentaje base `OTEL_TAIL_SAMPLING_BASELINE_PCT`). `compose.observability.yaml` fija ese porcentaje base en `100`
  para que `make trace-check` y las pruebas locales nunca descarten trazas; para simular el muestreo de producción de
  Observatory (10 %), ejecuta `OTEL_TAIL_SAMPLING_BASELINE_PCT=10 make up-observability`.
- **Parada**:

```bash
make down-observability
```

### Cómo leer una traza de incidencia

1. Copia el campo `trace_id` del artefacto `incident-report.v2` (o el que imprime `make trace-check`) y búscalo en
   Jaeger UI (`Search` → `Lookup by Trace ID`).
2. La raíz es `mesh-diagnosis-agent` (`SendMessage` → `StartWorkflow:IncidentResponseWorkflow`).
3. Bajo ella cuelga `mesh-diagnosis-worker` (`invoke_workflow IncidentResponseWorkflow` y cada actividad: `gather_context`,
   `diagnose`, `plan_actions`, `delegate_notice`, `delegate_ticket`, `open_review`, `side_effect`, `report_reviewed`).
4. De `gather_context` cuelgan los spans de `mesh-tools` (`tools/call` y `execute_tool`); de las delegaciones y efectos
   cuelgan `mesh-comms-agent` (`SendMessage` → `invoke_agent comms-agent` → `chat <modelo>` / `publish_notice`) y
   `mesh-ops-agent` (`SendMessage` → `invoke_agent ops-agent` → `open_ticket`).
5. Comprueba en cualquier span que las etiquetas contienen únicamente códigos y contadores (nunca prompts, borradores ni
   tokens).

## Conectar con Observatory (P3)

`compose.observatory.yaml` es opcional y no se usa en CI. Requiere que Observatory esté levantado antes para que exista
su red `observatory_default` y su colector `otel-collector`.

1. Arranca Observatory en su repositorio:

```bash
cd /ruta/a/observatory
docker compose up -d
```

2. Levanta `a2a-mesh` unido a la red `observatory_default`:

```bash
cd /ruta/a/a2a-mesh
make bootstrap keys
docker compose --env-file docker/versions.env --env-file .env.local \
  -f compose.yaml -f compose.local.yaml -f compose.observatory.yaml \
  up --build --detach --wait --wait-timeout 300
```

3. Importa el panel [`docker/observability/grafana/a2a-mesh.json`](../docker/observability/grafana/a2a-mesh.json) en el
   Grafana de Observatory (`http://127.0.0.1:3001` → *Dashboards* → *New* → *Import*, datasource `prometheus`), o
   cópialo en `observatory/grafana/dashboards/`.

> **Nota sobre métricas en Observatory**: el colector actual de Observatory genera `observatory_duration_milliseconds_*`
> y `observatory_calls_total` a partir de las trazas (`spanmetrics`), por lo que el panel de latencia p95 por agente
> funciona de inmediato. Para poblar también las métricas OTLP `mesh_*` y `gen_ai_client_token_usage_*` en Prometheus de
> Observatory, basta con añadir `otlp` junto a `spanmetrics` en `service.pipelines.metrics.receivers` del
> `otel-collector.yaml` de Observatory.

4. Al terminar, para `a2a-mesh` con el mismo conjunto de ficheros:

```bash
docker compose --env-file docker/versions.env --env-file .env.local \
  -f compose.yaml -f compose.local.yaml -f compose.observatory.yaml \
  down --remove-orphans
```
