# Especificación de diseño — a2a-mesh

- Estado: aprobada
- Fecha: 2026-11-20
- Plan de fases y PR: [`../plan.md`](../plan.md)

Sistema multiagente A2A políglota con ejecución durable para gestionar incidencias de Rodalies: un agente de diagnóstico
en Python/LangGraph orquestado con Temporal, uno de comunicación al viajero en Java/Spring AI y uno de operaciones en Go,
con aprobación humana de todo efecto lateral.

## 1. Requisitos y cómo se cubren

| Requisito | Implementación |
|---|---|
| 3 agentes Python/LangGraph, Java/Spring AI, Go | `diagnosis` (LangGraph + Temporal), `comms` (Spring Boot + Spring AI + spring-ai-a2a), `ops` (Go + a2a-go v2) |
| Agent Cards A2A v1.0 firmadas + registro | Cada agente firma su tarjeta (JWS sobre JCS, RFC 7515/8785) y publica su JWKS; el registro de la consola solo admite tarjetas cuya firma valida contra claves fijadas en `registry.yaml` |
| OAuth2/mTLS | OAuth2 client credentials con Keycloak: audiencia por agente y scope por skill. mTLS queda documentado en un ADR como extensión |
| Temporal: reintentos, timeouts, aprobación humana | `IncidentResponseWorkflow` con actividades idempotentes, Updates con validador para aprobar y escalado por tiempo |
| Herramientas por MCP (P2 y P4) | Servidor propio `mesh-tools` (MCP 2026-07-28 sin estado) + clientes hacia P4 (`query_metric`) y P2 (`search_*`) |
| Presupuesto de tokens por tarea | Libro de consumo en el workflow (inferagate solo tiene presupuesto por clave y mes); los agentes delegados reciben el presupuesto restante y devuelven su consumo |
| Trazas OTel de extremo a extremo hacia P3 | SDK OTel en los 3 lenguajes, interceptor de Temporal, `traceparent` en A2A, convenciones GenAI + contrato `observatory.*` |
| Evals de trayectoria | Escenarios deterministas en CI (LLM grabado) + evals en vivo: herramienta correcta, pasos, coste, escalados |
| Chaos: agente caído a mitad | `make chaos` con 7 escenarios y reconciliador: 100 % de workflows terminados, 0 tickets o avisos duplicados |
| Demo y post | Vídeo matando un agente a mitad; ADR «A2A vs MCP»; post comparando los SDK A2A de Python, Java y Go |

## 2. Decisiones técnicas

Cada decisión tiene o tendrá su ADR en [`../adr/`](../adr/).

1. **A2A entre agentes, MCP para herramientas, Temporal dentro del orquestador**
   ([ADR-0001](../adr/0001-a2a-entre-agentes-mcp-herramientas-temporal-orquestador.md)). A2A es el contrato entre equipos
   (descubrimiento, auth, agentes opacos); Temporal es un detalle interno del equipo de diagnóstico. Descartado repartir
   actividades entre lenguajes en un clúster Temporal compartido: acopla equipos por colas y payloads y se salta el
   descubrimiento y la autorización de A2A. Los agentes Java y Go son durables por idempotencia, no por Temporal.
2. **LangGraph sobre Temporal con `temporalio-langgraph`**: el grafo corre en el workflow, cada nodo con LLM o
   herramientas es una actividad, el enrutado es determinista y el checkpointer es `InMemorySaver` (la durabilidad es el
   historial de Temporal). Matar el worker retoma desde el último nodo sin repagar tokens. Plan B si el spike de 1.0.0
   falla: el grafo completo en una actividad con reintento.
3. **Aprobación humana con Update + validador** (Temporal lo recomienda cuando el revisor espera respuesta). Nunca hay
   autoaprobación: al vencer el plazo se escala y, al vencer el segundo, se cancelan los efectos.
4. **Dos credenciales para cada efecto lateral**: token de servicio (Keycloak, `aud` = agente destino, scope = skill) y
   token de aprobación JWS ES256 que firma la consola tras el login OIDC del humano. Liga incidencia, acción, skill y
   `sha256` del payload exacto, caduca a los 15 min y su `jti` liga un solo payload (la reentrega con el mismo payload
   recibe el primer resultado; con otro, se rechaza: [ADR-0006](../adr/0006-agente-de-operaciones-determinista.md)). Lo
   verifican el validador del Update y el agente destino, de modo que un orquestador comprometido no puede aprobarse a
   sí mismo. Patrón heredado de `agentmesh` ADR-0004 (el HMAC firma el mensaje, no el borrador).
5. **Versión A2A explícita**: cabecera `A2A-Version: 1.0` en todos los clientes; sin ella un servidor cae a 0.3 sin
   error. Test de regresión en los tres lenguajes.
6. **Java**: Spring Boot 4.1 + Spring AI 2.0 + `spring-ai-a2a` 0.4.0 (solo servidor, que es lo que necesita `comms`).
   El SDK Java no firma tarjetas: firma propia JCS + JWS con Nimbus, validada contra los vectores de interoperabilidad
   del SDK Python. Se evitan las versiones publicadas el 19-11 (Boot 4.2.0, Spring AI 2.1.0) hasta que maduren.
7. **Estado de las tareas A2A en Postgres**: `SendMessage` devuelve la tarea en `working` al instante; el workflow
   publica cada cambio de estado (actividad idempotente) en el almacén de tareas y dispara notificaciones push. El
   streaming SSE es una comodidad, no la fuente de verdad. Lo fija el spike del PR 6.
8. **Un único Compose para local y producción** (convención de P2 y P3), sin k3s: Temporal Server con Postgres para
   persistencia y visibilidad SQL (sin Elasticsearch), Keycloak con realm versionado, Postgres con una base y un usuario
   por servicio.
9. **LLM tras una URL compatible con OpenAI** (`MESH_LLM_BASE_URL`): inferagate por defecto, Gemini directo como
   alternativa y un doble determinista en CI. Ningún modelo local pesado.
10. **Almacén de tickets propio por defecto** en `ops`, y adaptador `legacy-to-ai` en el perfil `siblings`.

## 3. Arquitectura

```
Consola (FastAPI + HTMX, OIDC) ──A2A──► diagnosis-agent (a2a-sdk) ──► Temporal: IncidentResponseWorkflow
   │  registro de Agent Cards firmadas                                   │  worker Python (LangGraph por nodos)
   │  firma de aprobaciones (JWS)                                        ├─ MCP: mesh-tools · P4 query_metric · P2 search
   │  tablón público de avisos                                           ├─ A2A ──► comms-agent (Java)  draft/publish_notice
   └─ Update «review» ◄── humano                                         └─ A2A ──► ops-agent (Go)      propose/open_ticket
                                                                                       └─► TicketPort: interno | legacy-to-ai
Keycloak (client credentials + OIDC) · Postgres · OTel Collector ──► Observatory (P3) o Jaeger local
Fuentes de incidencias: P1 `/api/v1/incidents` (perfil siblings) · alertas reales Renfe grabadas · escenarios sintéticos
```

Flujo: incidencia → workflow (id = `incident-<id>`, deduplica) → diagnóstico con herramientas → plan de acciones
validado por `policies.yaml` → delegación en paralelo (borradores de aviso ca/es[/en], propuesta de ticket) → tarea A2A
en `input-required` → el humano aprueba, edita o rechaza en la consola → publicar avisos y abrir ticket con su token de
aprobación → informe final con diagnóstico, acciones, referencia del ticket, coste y `trace_id`.

### Estructura del repositorio

| Ruta | Contenido |
|---|---|
| `pyproject.toml` · `uv.lock` · `.python-version` | paquete Python del equipo orquestador |
| `src/a2a_mesh/` | `contracts` · `diagnosis` (servidor A2A, worker, grafo) · `console` · `tools` (MCP) · `security` · `policies` · `telemetry` · `adapters` (P1, P2, P4, LLM), con fronteras comprobadas por import-linter |
| `services/comms-agent/` | Java: `pom.xml` propio, Spring Boot, skills de avisos, firma de tarjeta |
| `services/ops-agent/` | Go: `go.mod` propio, skills de tickets, `TicketPort` (interno \| legacy-to-ai) |
| `contracts/` | `*.v1.schema.json` + `fixtures/` compartidas por los 3 lenguajes |
| `policies/` · `evals/` · `chaos/` · `tests/{unit,workflow,integration}` | políticas, evals, caos y tests Python |
| `docker/` | `keycloak/realm.json` · `temporal/` · `otel/` · `postgres/init` · `versions.env` |
| `compose*.yaml` · `infra/terraform/` | Compose local, observabilidad y producción; túnel, CNAME y Access de Cloudflare |
| `scripts/` · `docs/` | `bootstrap.sh`, toolchains en contenedor; plan, progreso, diseño, ADR y guías |

Fronteras Python (import-linter): `contracts` no importa ningún otro paquete de `a2a_mesh`; los desplegables `console`,
`diagnosis` y `tools` no se importan entre sí; los bloques (`adapters`, `policies`, `security`, `telemetry`) nunca
importan un desplegable.

## 4. Seguridad

El detalle y el modelo de amenazas irán en `SECURITY.md` (PR 9).

- Tarjetas firmadas por agente con su clave ES256 (`make keys`, fuera de git); el registro fija `kid`/JWKS por agente.
- Tests negativos: tarjeta sin firmar o alterada, `kid` desconocido, token con otra audiencia o sin scope, aprobación
  caducada, reutilizada, de otra acción o con payload distinto, humano sin rol `incident-approver`, inyección de prompt
  en el texto de la alerta que pide abrir tickets o saltarse la aprobación.
- `policies.yaml` fuera del LLM: qué skills puede pedir el orquestador, cuáles exigen aprobación (todas las que tienen
  efectos), límites de acciones por incidencia e idiomas obligatorios por línea.
- Puntos de fallo inyectables (`MESH_FAULT_POINT`) solo para caos; el arranque en producción los rechaza.
- Prompts y completions nunca salen en las trazas; los secretos locales viven en `.env.local` (0600) y `.local/keys/`,
  ambos fuera de git.

## 5. Infraestructura local y de producción

- **Local**: `compose.yaml` (Postgres, Keycloak, Temporal, agentes, consola, mesh-tools) + `compose.local.yaml`
  (puertos en `127.0.0.1`) + `compose.observability.yaml` (collector + Jaeger, o exportar al Observatory con
  `OTEL_EXPORTER_OTLP_ENDPOINT`) + perfil `siblings`. Todos los servicios con healthcheck y `mem_limit`; arranque con
  `up --wait`. Unos 3 GB de RAM.
- **Puertos** (libres en todos los hermanos): consola 18087, Temporal UI 18088, Keycloak 18089, Jaeger 18091,
  `diagnosis` A2A 18092, `mesh-tools` 18093, `comms` 18301 y `ops` 18302 (los dos últimos solo en local).
- **Producción preparada, no aprovisionada** (como P2 y P3): `compose.prod.yaml` con límites de memoria, imágenes de
  GHCR por tag, `cloudflared` hacia `mesh.jasato.com` con Cloudflare Access en la consola y el tablón público.
  Cabe en el VPS compartido (≈ 3 GB). Coste propio: 0–5 €/mes de infraestructura + 5–15 €/mes de LLM.
- **Toolchains**: Python 3.13 con uv; Maven 3.9 sobre Temurin 25 y Go 1.27.4 en contenedores fijados por digest
  (`docker/versions.env`), igual que gitleaks, de modo que el host solo necesita uv, Docker, git y python3.
