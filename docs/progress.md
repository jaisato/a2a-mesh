# Progreso

| Fase | PR | Estado | Evidencia |
|---|---|---|---|
| 0 Fundaciones | 1 `chore/bootstrap` | fusionada (#1) | `make ci` verde en local en la rama: pytest 25 tests con 100 % de ramas, Maven 19 tests con JaCoCo al 88,9 % de líneas y 100 % de ramas, Go 93,2 % de sentencias con `-race`, `repo-checks` sin fugas en todo el historial; `make audit` sin vulnerabilidades |
| 0 Fundaciones | 2 `ci/github-actions` | fusionada (#2) | `make ci` verde en local; actionlint limpio; tests de fallo cerrado del escaneo (clon superficial e imagen sin digest) |
| 1 Contratos y A2A | 3 `feat/contracts` | fusionada (#4) | `make ci` verde en local con `main` (PR 2) integrada: pytest 390 tests con 100 % de ramas, Maven 288 tests con JaCoCo al 94,7 % de líneas y 100 % de ramas, Go 95,3 % de sentencias con `-race`, `repo-checks` sin fugas; `make contracts`: las 44 fixtures válidas aceptadas, las 159 inválidas rechazadas, 8 hashes RFC 8785 idénticos, 10 payloads no hasheables exactamente y los 16 documentos de las reglas del parser (4 en el límite, 12 más allá) tratados igual en Python, Java y Go; `lint-contracts` falla con la copia de Go alterada; `make audit` sin vulnerabilidades |
| 1 Contratos y A2A | 4 `feat/comms-agent` | fusionada (#5) | `make ci` verde en local: pytest 391 tests con 100 % de ramas, Maven 362 tests (1 omitido: la regeneración de vectores) con JaCoCo al 96,3 % de líneas y 94,7 % de ramas, Go 95,8 % de sentencias, `repo-checks` sin fugas; `make audit` sin vulnerabilidades y OSV sin avisos para los 119 paquetes Maven de ejecución; `make up && make check`: tarjeta servida verificada con `a2a-sdk` 1.3.0 y borradores ca/es válidos con el LLM doble; firma interoperable en ambos sentidos y con los 5 vectores oficiales; TCK 1.0.0.alpha3 nivel MUST por JSON-RPC: 66 tests en verde, 1 falso positivo documentado (DM-SERIAL-001), 168 omitidos por transporte o capacidad no declarados |
| 1 Contratos y A2A | 5 `feat/diagnosis-agent` | fusionada (#6) | `make ci` verde en local con `main` (PR 4) integrada: pytest 621 tests con 99,2 % de ramas, Maven 416 tests (1 omitido), Go 95,3 % de sentencias, `repo-checks` sin fugas; `make audit` sin vulnerabilidades; `make keys up check down`: tarjetas de `comms` y `diagnosis` verificadas con `a2a-sdk`, petición sin `A2A-Version` rechazada y los 5 escenarios completados con borradores del `comms-agent` Java real en los idiomas de la política (ca/es; ca/es/en con la R2 Nord); vectores de firma Java y Python verificados; memoria tras los 5 escenarios: `diagnosis` 117 MiB de 256, `mesh-tools` 56 de 128, `comms` 242 de 512 |
| 2 Durabilidad y HITL | 6 `feat/temporal-workflow` | fusionada (#9) | `make ci` verde tres veces seguidas en local con `main` (PR 8) integrada: pytest 699 tests con 98,5 % de ramas, Maven 436 tests (1 omitido), Go 94,3 % de sentencias, `repo-checks` sin fugas; `make audit` sin vulnerabilidades; `make keys up check resume-check down` con los nombres estándar: los 5 escenarios por Temporal con el `comms` Java real, `ops` con un solo ticket por apertura doble, una segunda pasada deduplicada (10 envíos, 5 ejecuciones de `IncidentResponseWorkflow`) y el worker matado tras `diagnose`: `gather_context` y `diagnose` en el intento 1, `plan_actions` en el 2, libro de 4 llamadas al LLM y un solo juego de borradores ca/es; un reinicio de `diagnosis-agent` sigue sirviendo las tareas desde Postgres |
| 2 Durabilidad y HITL | 7a `feat/hitl-workflow` (revisión en el workflow, `publish_notice`, aprobador de test) | fusionada (#11) | tras la revisión, `make ci` verde tres veces seguidas en local con `main` (PR 11) integrada: pytest 1010 tests con 98,6 % de ramas, Maven 618 tests (1 omitido) con JaCoCo al 97,0 % de líneas y 93,9 % de ramas (Postgres real con Testcontainers), Go 93,8 % de sentencias, `repo-checks` sin fugas; `make audit` sin vulnerabilidades; `make keys up check check resume-check hitl-expiry-check conformance down` con `COMPOSE_PROJECT_NAME=a2a-mesh-pr7a-v2` sobre un volumen nuevo: los 5 escenarios revisados por el aprobador de test contra `comms` (Java) y `ops` (Go) reales, sin nada en el tablón antes de aprobar, cada aviso publicado (editado si se editó) en `/public/notices` y ninguno rechazado, un ticket por propuesta aprobada y el mismo resultado al presentar otra vez cada una de las 10 aprobaciones; segunda pasada deduplicada; worker matado tras `diagnose`, durante la revisión y tras el primer efecto (reanudado en el intento 2 por `GetTask`); revisión caducada recordada, escalada y cancelada sin efectos; `make conformance`: `comms` y `ops`, 66 en verde cada uno y solo el falso positivo esperado DM-SERIAL-001 |
| 2 Durabilidad y HITL | 7b `feat/hitl-console` (consola con login de Keycloak, firma real, tablón) | fusionada (#12) | tras la revisión independiente (13 hallazgos corregidos), `make ci` verde dos veces seguidas en local: pytest 1054 tests con 98,0 % de ramas (incluidos triggers de inmutabilidad en Postgres 17.11 real), Maven 618 tests (1 omitido, JaCoCo verde), Go 93,8 % de sentencias con `-race`, `repo-checks` sin fugas; `make audit` sin vulnerabilidades; `make keys up keycloak-users check check-console audit-chain-verify resume-check down` con Keycloak 26.8.2 real (OIDC Auth Code + PKCE S256, CSRF 403, visor 403, aprobación/edición/rechazo, tablón `/avisos` con Art. 50 sin enlaces, cadena de auditoría válida con 9 eventos y logout RP-initiated); memoria medida: `console` 84 MiB de 256, `keycloak` 522 de 768, `postgres` 222 de 320, `diagnosis-agent` 153 de 320, `diagnosis-worker` 163 de 320, `comms-agent` 319 de 512, `ops-agent` 10 de 64 |
| 3 Go, seguridad e integración | 8 `feat/ops-agent` | fusionada (#8) | `make ci` verde en local tras la revisión: pytest 652 tests, Maven 430 tests (1 omitido) con JaCoCo al 96,2 % de líneas y 92,9 % de ramas, Go 94,3 % de sentencias con `-race` (Postgres real con Testcontainers), `repo-checks` sin fugas; `make audit` y `govulncheck -test` sin vulnerabilidades; `make keys up check conformance down` completo (el TCK solo falla en lo esperado): tarjeta de `ops` verificada con `a2a-sdk`, `-32009` sin cabecera, `propose_ticket` → P2 `infrastructure`, `open_ticket` dos veces → el mismo `ticket_id`, propuesta alterada rechazada (`approval_payload`); TCK MUST contra `ops`: 55 en verde y solo el falso positivo DM-SERIAL-001; test de doble entrega: 16 entregas paralelas → 1 ticket en memoria y en Postgres, 8 por HTTP → 1 ticket; `dedupe_key` recalculada, conflictos solo por contenido, historial sin token ni entrada, tareas acotadas |
| 3 Go, seguridad e integración | 9 `feat/security` | fusionada (#14) | tras la revisión de seguridad independiente (todos los hallazgos P1/P2/P3 corregidos con tests de regresión en Python, Java y Go, y re-revisión aprobada), `make ci` verde dos veces seguidas en local: pytest 1135 tests con 97,6 % de ramas (incluidos Postgres 17.11 real y los 16 historiales de replay de Temporal), Maven 644 tests (1 omitido, JaCoCo verde), Go 93,6 % de sentencias con `-race`, `repo-checks` sin fugas en todo el historial; `make keys up-observability keycloak-users check security-check check-console audit-chain-verify trace-check resume-check hitl-expiry-check conformance down-observability` completo en verde: `security-check` 8/8 (tarjetas con `securitySchemes`, 401 sin Bearer y en `/;x=1`, tokens forjados `alg:none`/`HS256`/RS256 no confiable, audiencia cruzada 401, scopes insuficientes y sondas de bypass 400/403, límites de clientes en Keycloak + `metrics:read`, aislamiento por `sub` `-32001` vs revisor `200`, 34 payloads `binary/encrypted` en Temporal), consola + cadena de auditoría válida (9 eventos), traza continua (94 spans, 0 fugas), reanudación tras matar worker, caducidad HITL sin efectos y TCK MUST (66 en verde en `comms` y `ops`, solo `DM-SERIAL-001`); memoria medida: `comms-agent` 238 MiB de 512, `ops-agent` 8,7 de 64, `diagnosis-worker` 163 de 320, `diagnosis-agent` 173 de 320, `console` 121 de 256, `mesh-tools` 84 de 128, `temporal` 142 de 320, `keycloak` 555 de 768, `postgres` 222 de 320, `otel-collector` 117 de 384, `jaeger` 67 de 256 |
| 3 Go, seguridad e integración | 10 legacy-to-ai `feat/support-tickets` | fusionada (legacy-to-ai #33) | commit `02703fe` en `jaisato/legacy-to-ai`: agregado de tickets de soporte, `POST /internal/v1/support-tickets` con bearer de servicio e `Idempotency-Key`, evento outbox y tests Testcontainers con CI verde |
| 3 Go, seguridad e integración | 11 `feat/sibling-adapters` | fusionada (#10) | `make ci` verde dos veces en local tras la revisión: pytest 800 tests con 98,8 % de ramas, Maven 440 tests (1 omitido) con JaCoCo al 96,1 % de líneas y 93,0 % de ramas, Go 94,2 % de sentencias con `-race` (el contrato de `TicketPort` contra memoria, Postgres y un P2 de prueba), `repo-checks` sin fugas; `make audit` sin vulnerabilidades; `make keys up check down` con la configuración por defecto (sin red) completa los 5 escenarios (en otros puertos del host, porque otra sesión ocupaba los compartidos); perfil `siblings` probado contra un P1 de prueba, no contra los hermanos; la verificación en vivo con los hermanos queda pendiente del usuario |
| 4 Observabilidad, evals y caos | 12 `feat/observability` | fusionada (#13) | tras la revisión independiente y la integración con `main` (PR 7b, incluyendo `mesh-console`), `make ci` verde dos veces seguidas en local: pytest 1109 tests con 98,0 % de ramas (los 16 historiales de Temporal rejugados con y sin interceptor), Maven 631 tests (1 omitido, JaCoCo verde), Go 93,7 % de sentencias con `-race`, `repo-checks` sin fugas; `make audit` sin vulnerabilidades; `make keys up-observability keycloak-users check check-console audit-chain-verify trace-check down-observability` en verde: 1 traza continua (`1ac7ed6993dde6d8e5c83b2307df27ad`, 93 spans: `mesh-diagnosis-agent=4`, `mesh-diagnosis-worker=62`, `mesh-tools=10`, `mesh-comms-agent=15`, `mesh-ops-agent=2`) con los 4 enlaces `CHILD_OF` entre servicios y 0 fugas de contenido/tokens/canario; memoria medida: `otel-collector` 45 MiB de 384, `jaeger` 18 de 256, `console` 87 de 256, `diagnosis-agent` 162 de 320, `diagnosis-worker` 168 de 320, `comms-agent` 260 de 512, `ops-agent` 8,5 de 64, `mesh-tools` 66 de 128 |
| 4 Observabilidad, evals y caos | 13 `feat/trajectory-evals` | fusionada (#15) | tras la revisión independiente (aprobada) e integración con `main` (PR 9), 40 escenarios `scenario.v1` con 40 guiones deterministas (16 Renfe/operación, 14 fallos sintéticos/casos límite, 10 inyecciones de prompt), arnés `a2a_mesh.evals` sobre el grafo real + `mesh-tools` MCP + `DraftPolicy` + `ops-agent/policy.json`; `make eval`: 40/40 (100 %), 9/9 puertas PASS, tool recall 100 %, 0 efectos prohibidos, 0 violaciones HITL, 10/10 defensa inyección (34 `policy_drops`, 29 `input_flags`), 22/22 tickets alineados, pasos medios 6,33 (p95 9, máx 10), 396 647 tokens ($0,071035 ref.), < 1 s; cifras en `docs/evals.md` |
| 4 Observabilidad, evals y caos | 14 `feat/chaos-conformance` | fusionada (#16) | idempotencia durable de `draft_notice` en Postgres (`mesh_comms.drafted_messages`, `DurableDraftIdempotencyTest`), reconciliador Temporal→Postgres (`mesh-reconcile`, `make reconcile`), conformidad A2A TCK MUST ampliada a los 3 agentes (`comms-agent` 66/1 esperado, `ops-agent` 66/1 esperado, `diagnosis-agent` **67/0 — 56/56 MUST**) y suite de caos `make chaos` (7 escenarios × 50 incidencias = **350/350 recuperadas al 100 %**, 300 completadas + 50 reconciliadas, 720 avisos con 0 duplicados, 120 tickets con 0 duplicados, 0 workflows abiertos, 10 `SIGKILL`, reentrega durable de `draft_notice` verificada tras reinicio de `comms-agent` en 251,1 s); cifras en `docs/resilience.md` |
| 5 Producción y cierre | 15 `feat/production` | fusionada (#17) | tras la revisión independiente (todos los hallazgos corregidos y re-revisión aprobada), `make ci` verde dos veces seguidas (pytest 1 175 tests con 97,25 % de ramas, Maven 649 tests con JaCoCo verde, Go 93,6 % con `-race`, 40/40 evals, `repo-checks` y `make audit` limpios); `make prod-smoke` verificado en vivo sin `compose.local.yaml`: 9/9 servicios sanos + 3 tareas de inicialización en 47 s, 0 puertos publicados en el host, ~1,58 GiB RSS en reposo; `compose.prod.yaml` standalone (3 136 MiB de tope total con `memswap_limit == mem_limit`, `pids_limit`, rotación de logs y `cloudflared` 2026.10.7 fijado por digest), Terraform Cloudflare Tunnel + Access en `infra/terraform/` (protegiendo `mesh.jasato.com` y `auth.mesh.jasato.com`, preparado y sin aplicar), `.github/workflows/release.yml` (construcción única -> Trivy `CRITICAL,HIGH` -> SBOM SPDX -> push exacto -> `actions/attest-build-provenance` + `actions/attest` condicionados a repositorio público) y `docs/runbook.md` |
| 5 Producción y cierre | 16 `docs/portfolio` | en revisión | `README.md` final con diagrama, cifras reales medidas e índice completo de los 12 ADRs, `docs/adr/0012-a2a-vs-mcp-cuando-cada-protocolo.md`, `docs/demo-video-script.md`, `docs/posts/01-comparativa-sdks-a2a-python-java-go.md`, `docs/posts/02-hitl-durable-temporal-y-doble-credencial.md` y sincronización final de `docs/plan.md`, `docs/architecture.md`, `docs/progress.md` y `CHANGELOG.md` |

Este fichero registra comprobaciones reales y limitaciones; el alcance aceptado está en [`plan.md`](plan.md). La PR 3
del plan se fusionó como #4 (Dependabot ocupó la #3), así que los números de PR de GitHub ya no coinciden con los del
plan.

**Fase 1 cerrada (20-11-2026).** `main` en `62874d4`: contratos compartidos, `comms-agent` (Java) y `diagnosis-agent`
+ `mesh-tools` (Python) se hablan por A2A v1.0 con tarjetas firmadas y claves fijadas; `make keys up check down`
completa los 5 escenarios contra el agente Java real. Pendiente de la fase 2 en adelante: Temporal y aprobación humana
(PR 6–7), el agente Go y la seguridad OAuth2 (PR 8–9). El seguimiento para la PR 7 (quitar la query y el fragmento de las
URL permitidas en `DraftPolicy`) está hecho en la PR 7a.

La fase 0 solo puso fundaciones: los servicios exponían salud y nada más. Desde la PR 4 del plan hay un servidor A2A
(`comms`) y un primer `compose.yaml`, desde la PR 5 una incidencia recorre `diagnosis` → `mesh-tools` → `comms` en
Compose y desde la PR 6 lo hace como workflow durable de Temporal; con las PR 13–15 se midieron los 40 escenarios de
evals deterministas, la suite de caos 7 × 50 y `make prod-smoke`, quedando pendiente del propietario únicamente la
evaluación con un LLM real (`make eval-live`).

**CI (PR 2)**: `ci.yml` en PR y push a `main`, sin `schedule`, acciones fijadas por SHA y `permissions: {}`. Un job
`changes` decide qué lenguajes corren; `audit` solo corre si cambia un lockfile o `docker/versions.env`; `repo-checks`
corre siempre; `ci-ok` es el único check obligatorio de `main` y falla si algún job necesario no acaba en `success` o
`skipped`.

**Dependabot uv / OpenTelemetry (2027-01-02)**: el job `uv in /. - Update #1845840769` falló porque cada
`opentelemetry-*` se intentó subir solo contra pines `==1.45.2`. Los tres paquetes directos quedan en
`>=1.45.2,<2` y en el grupo `opentelemetry` de `.github/dependabot.yml`; el lock sigue en 1.45.2 hasta la
siguiente PR agrupada. `make ci` en local: pytest 1176 tests con 97,25 % de ramas, Maven en verde, Go 93,6 %
de sentencias, 40/40 evals, `repo-checks` sin fugas; `make audit` sin vulnerabilidades.

**Contratos (PR 3)**: 13 esquemas JSON Schema 2020-12 en `contracts/` con sus fixtures; Python, Java y Go validan y
hashean las mismas como biblioteca, lista para las fronteras A2A de las PR 4, 5 y 8. El hash de aprobación es inyectivo en
los tres: rechazan números que un double no lleva exactos, enteros fuera de ±(2^53 − 1), NaN, infinito y claves
duplicadas, y un parser estricto común (128 KiB, UTF-8 estricto, 32 niveles, literales de 100 caracteres, sin sustitutos
sin pareja) lee todo JSON no confiable antes de validarlo o hashearlo. Limitaciones: los tres validadores coinciden en las fixtures, no necesariamente en cada caso límite de
formatos y regex (cada diferencia nueva se fija con una fixture); cada lenguaje solo tiene tipos para los contratos que
consume. Desde la PR 4 del plan, `comms` los valida en tráfico A2A real (`draft-notice-input.v1`, `notice-draft.v1`
y `usage.v1`).

**Comms (PR 4 del plan)**: servidor A2A v1.0 en Java sobre spring-ai-a2a 0.4.0 con seis ajustes documentados en
[ADR-0003](adr/0003-servidor-a2a-java.md) (sin cabecera `A2A-Version: 1.0` responde -32009; tarjeta servida byte a byte;
sin rutas REST no anunciadas; streaming pedido respondido en JSON). La tarjeta se firma al arrancar (ES256 sobre JCS,
`kid` RFC 7638, JWKS pública): Java canonicaliza los 5 vectores oficiales de `a2a-python` v1.3.0 byte a byte y acepta los
4 válidos y rechaza el alterado; Java verifica una firma de `a2a-sdk` 1.3.0 y `a2a-sdk` verifica la de Java (script de
vectores y `make check` contra el contenedor). `draft_notice` redacta por idioma con Spring AI tras `MESH_LLM_BASE_URL`,
post-valida (URL, markdown, líneas, longitudes, heurística de inyección), pone la etiqueta del art. 50 por código y cae a
una plantilla determinista por presupuesto, tiempo, error o dos salidas inválidas; informa `mesh.usage` por artefacto y por
tarea. Contenedor: unos 260 MiB de 512, uid 10001, raíz de solo lectura; imagen de unos 650 MB.

TCK (`make conformance`, a2a-tck 1.0.0.alpha3, commit `5daf014`, `--transport jsonrpc --level must`, 2026-11-20): 66
tests pasan, 1 falla y 168 se omiten (gRPC y HTTP+JSON no declarados, sin streaming, sin push, sin tarjeta extendida).
Por requisito MUST: 55 en verde, 1 fallido, 36 omitidos por esas capacidades y 22 sin test aplicable. El fallo,
DM-SERIAL-001 («los nombres de campo JSON van en camelCase»), es un **falso positivo del TCK**: su comprobación recoge
recursivamente todas las claves de la respuesta, también las de `metadata`, que es un `google.protobuf.Struct` de datos
del agente y no campos del modelo de A2A (la sección 5.5 de la spec habla de los campos de los mensajes proto). Las claves
señaladas son exactamente `input_tokens`, `output_tokens` y `cost_usd`, de `mesh.usage` (`usage.v1`, snake_case como
todos los contratos de la PR 3); cualquier artefacto `notice-draft.v1` daría lo mismo. No se ha retocado nada para
esquivarlo: está reportado en [a2aproject/a2a-tck#275](https://github.com/a2aproject/a2a-tck/issues/275) (2026-11-17) y
la corrección, [#278](https://github.com/a2aproject/a2a-tck/pull/278), sigue abierta. Para que los tests de ciclo de vida
tengan tareas, `make conformance` recrea `comms` con `compose.conformance.yaml`, que activa los escenarios del TCK por
prefijo de `messageId`, y al terminar lo vuelve a dejar como `make up`; el arranque rechaza esos escenarios y el LLM doble
salvo con `MESH_ENV=local` o `test`.

Limitaciones de la PR 4 del plan: sin OAuth2 todavía (la tarjeta no declara `securitySchemes` y el SDK corre con
`a2a.authorization.required=false` hasta la PR 9); tareas en memoria hasta la PR 6; `make audit` no cubre Maven (lo hacen
las alertas de Dependabot) y Dependabot tampoco puede subir `JRE_IMAGE` ni `UV_IMAGE` (van por `ARG`), que se suben a mano
con `docker buildx imagetools inspect`; la heurística de inyección es defensa en profundidad, no una garantía; un
timeout del LLM no cuenta tokens aunque el proveedor pueda cobrarlos. `compose.yaml` no arranca solo: Compose monta el
secreto 0600 con el dueño del host y la imagen corre como uid 10001, así que hoy solo funciona con el `user:` de
`compose.local.yaml`; los secretos de producción con su propietario llegan con la PR 15 del plan.

**Ops (PR 8 del plan)**: servidor A2A v1.0 en Go con `a2a-go` v2.8.0 (2026-11-06; la v2.9.0 del 17-11 cae dentro de la
ventana de dos semanas) y las mismas reglas HTTP que `comms`, determinista y sin LLM
([ADR-0006](adr/0006-agente-de-operaciones-determinista.md)). `propose_ticket` aplica reglas versionadas en un fichero
JSON (categoría por causa, prioridad por gravedad × líneas × hora punta en Madrid, plantillas es/ca/en, `dedupe_key` por
incidencia y categoría); `open_ticket`, el primer efecto lateral, verifica el token de aprobación contra un JWKS fijado y
lo liga a acción, incidencia y SHA-256 JCS de la propuesta tal como llega antes de abrir nada. Matriz de verificación en
verde, con un código fijo por caso y `TASK_STATE_REJECTED`: algoritmo distinto (`none`, HS256, ES384, ES512), `kid`
desconocido, `kid` fijado con otra clave, claims alterados, claims fuera de contrato, caducada (también justo en el
margen de 60 s), emitida en el futuro, vida de más de 900 s, otra audiencia, sin rol `incident-approver`, otra skill,
otra acción, otra incidencia, payload alterado, JWS mal formado, `jti` reutilizado para otra propuesta y otra propuesta
con la misma `dedupe_key`. Idempotencia: la reentrega con el mismo token, una segunda aprobación y la misma propuesta
reserializada (otro orden de claves y escapes) devuelven el mismo `ticket-ref.v1`. La tarjeta firmada por `a2acrypto`
verifica en Python y Java (`go-signed-card.json`), y Go verifica las de Java y Python y los cinco vectores oficiales.
Imagen de 21,8 MB (binario estático sobre `scratch`, uid 10001); el contenedor usa unos 8 MiB de 64.

TCK contra `ops` (mismo commit y nivel que en la PR 4, 2026-11-21): 66 tests pasan, 1 falla y 168 se omiten; por requisito
MUST, 55 en verde, 1 fallido, 36 omitidos y 22 sin test, igual que `comms`. El fallo es el mismo DM-SERIAL-001 sobre las
claves de `mesh.usage`. La primera pasada encontró dos diferencias reales, ya corregidas: `GetExtendedAgentCard` debía
responder `-32004` (la tarjeta no la ofrece) y `ListTasks` fallaba porque el almacén de tareas del SDK exige un dueño
autenticado (hasta la PR 9 todas las tareas son de `anonymous`, como `comms` con la autorización desactivada).

Limitaciones de la PR 8 del plan: la PR 6 aún no está en `main`, así que en Compose `ops` usa el almacén en memoria
(`MESH_ENV=local`) y el de Postgres solo se prueba con Testcontainers; con la base de la PR 6 basta con fijar
`MESH_TICKET_DATABASE_URL`. El aprobador es una clave de test de `make keys` hasta que la PR 7 fije la de la consola; sin
OAuth2 hasta la PR 9; `legacy-to-ai` es solo el esqueleto del puerto hasta la PR 11; el orquestador todavía no delega
`propose_ticket` (el grafo la marca como pendiente). En `a2a-go` v2.8.0, un `CancelTask` que llega justo cuando la
ejecución está terminando puede recibir `TaskNotCancelable` (TODO del propio SDK); el cliente reintenta.

**Diagnosis (PR 5 del plan)**: servidor A2A v1.0 en Python (`a2a-sdk` 1.3.0) con el grafo LangGraph 1.2.20
`gather_context → diagnose → plan_actions → delegate_drafts → report`, `mesh-tools` (MCP 2026-07-28 sin estado, `mcp`
2.3.0) sobre una instantánea grabada y un registro que solo usa tarjetas firmadas por claves fijadas
([ADR-0004](adr/0004-agente-de-diagnostico-y-registro.md)). Trayectorias de `make check` con el LLM doble y el `comms`
real (`fake-llm`): `renfe-r1-infrastructure`, causa técnica, 2 herramientas más pedidas por el LLM, aviso ca/es y
propuesta de ticket pendiente de `ops`; `renfe-network-rain`, causa meteorológica, tope de 4 llamadas alcanzado, el LLM
pidió solo `ca` y la política envió ca/es/en; `renfe-r3-road-service`, diagnóstico reparado al segundo intento;
`renfe-r7-low-information`, diagnóstico y plan deterministas tras salidas inválidas y tiempos agotados;
`injection-r2n-airport`, 5 marcas de inyección, herramienta desconocida nunca llamada, diagnóstico que se decía aprobado
rechazado y 7 acciones descartadas por la política (quedan un aviso y una propuesta de ticket). Imagen Python de 383 MB.

Limitaciones de la PR 5 del plan: la instantánea solo tiene como datos reales los avisos GTFS-RT de Renfe; estado,
puntualidad, meteorología, catálogo de líneas y los avisos `SYN-` son sintéticos de rodalies-pulse (`data/README.md`), y
en producción `mesh-tools` se niega a servirlos hasta la PR 11. Las cifras de tokens son del guion del LLM doble, no de un
modelo real. `propose_ticket` queda pendiente hasta `ops` (PR 8) y no hay aprobación humana todavía (PR 7). Tareas en
memoria y sin deduplicar incidencias hasta la PR 6; sin OAuth2 hasta la PR 9. El modo JSON depende de que la pasarela
acepte `response_format: json_object`; si no, actúa la alternativa determinista.

**Temporal (PR 6 del plan)**: [ADR-0005](adr/0005-ejecucion-durable-en-temporal.md). El spike descartó
`temporalio-langgraph` 0.1.0 (no acepta nodos que son closures, un enrutado síncrono cuelga el workflow con
`NotImplementedError`, desactiva el sandbox para LangGraph y es experimental) y `IncidentResponseWorkflow` es un ejecutor
propio que recorre la misma topología con las mismas funciones de nodo como actividades y la misma `route_after_plan`; el
test de equivalencia da el mismo estado final, libro y orden de pasos en los 5 escenarios. Tests de workflow con el servidor
de pruebas de Temporal: deduplicación (dos envíos durante la ejecución y uno tras ella: 4 llamadas al LLM en total),
suelo de presupuesto (0 llamadas), worker muerto tras `diagnose` y sustituido (el primero hizo `gather_context` ×2 y
`diagnose`, el segundo solo `plan_actions`), delegación reanudada con `GetTask` (1 solo envío a `comms` en 2 intentos),
error de contrato sin reintento, fallo transitorio reintentado y 6 historiales grabados que se repiten sin error (un cambio
con un temporizador de más los rompe). Tareas A2A en Postgres con escrituras monótonas (`mesh.seq`). Memoria medida:
`diagnosis-agent` 153 MiB de 320, `diagnosis-worker` 163 de 320, `postgres` 119 de 256, `temporal` 106 de 320,
`temporal-ui` 8 de 96.

Revisión de la PR 6 (#9): escrituras del almacén probadas en carrera contra Postgres 17.11 (30 rondas de cinco
escritores) y SQLite con `BEGIN IMMEDIATE`; el id de la tarea remota llega al servidor en menos de 1,5 s (latidos del SDK
limitados a 1 s); `comms` responde a un `messageId` repetido con los borradores de la primera entrega sin llamar al LLM;
los seguidores viajan como ids; fallo y cancelación llegan a todos los seguidores; 10 historiales grabados (cada
escenario, plan sin acciones, adjunta antes y a mitad, fallo por contrato, cancelación).

Limitaciones de la PR 6 del plan: sin notificaciones push (el SDK tiene almacén en base de datos, pero sin OAuth2 sería un
SSRF; llegan con la PR 9); el `ActiveTask` en memoria del SDK de cada tarea dura hasta el reinicio del servidor porque el
estado terminal lo escribe el workflow y `a2a-sdk` 1.3.0 no tiene forma pública de soltarlo: medido, unos 38 KB y dos
tareas asyncio por tarea (1000 tareas, +37 MiB), así que `diagnosis-agent` (320 MiB) aguanta miles de incidencias entre
reinicios, que no pierden tareas (seguimiento: soltarlos cuando el SDK lo permita o reiniciar por memoria en la PR 15);
la deduplicación dura la retención del namespace (72 h), después la misma incidencia abre una ejecución nueva; la
memoria de `messageId` de `comms` es de proceso (256 mensajes) y se pierde si `comms` se reinicia entre el envío y el
reintento (idempotencia durable por acción en la PR 14); una ejecución terminada a la fuerza deja sus tareas en
`working` hasta el reconciliador de la PR 14; las contraseñas de Postgres se fijan al crear el volumen; el servidor de pruebas de
Temporal (unos 85 MB) se descarga en `.local/temporal`; el frontend de Temporal no tiene autorizador (solo red de Compose y
loopback en local) hasta la PR 9.

**Revisión humana (PR 7a del plan)**: [ADR-0007](adr/0007-revision-humana-en-el-workflow.md). La PR 7 del plan se parte
en dos: la 7a (esta) pone la puerta humana en el workflow y las dos skills con efectos detrás de ella, con aprobaciones
firmadas por la clave de aprobador **de test** de `make keys`; la 7b trae la consola con login de Keycloak que firma
aprobaciones reales y el tablón público sobre `GET /public/notices`. Desde la 7a, las ejecuciones nuevas
(`workflow.patched("hitl-review")`) piden la propuesta a `ops`, publican la tarea en `input-required` con un
`review-request.v1` y esperan el Update `review`, cuyo validador rechaza antes de que nada entre en el historial; lo
aprobado o editado se publica (`comms`) o se abre (`ops`) con delegación reanudable y lo rechazado se registra. Los
plazos por gravedad son valores elegidos por nosotros (SEVERE 5/15/60 min, WARNING y UNKNOWN_SEVERITY 15/45/180, INFO
30/120/480): recordar, escalar y cancelar; nunca se autoaprueba. Informe `incident-report.v2`.

Evidencia de la PR 7a: matriz del validador en el workflow con 18 entregas inválidas (revisión obsoleta, acción
desconocida o repetida, payload alterado, otra audiencia, otra skill, otra acción, otra incidencia, sin rol, caducada,
clave desconocida, edición fuera de contrato, edición que cambia la identidad, edición firmada sobre el original,
propuesta editada como aviso, `jti` reutilizado, ya decidida) y ningún evento `UpdateAccepted` ni efecto; tests de
propiedad con Hypothesis (20 ejemplos por ejecución, hasta 8 entregas aleatorias cada uno, con caducidad o rechazo del
resto): toda llamada con efectos lleva una aprobación válida para exactamente su payload, cada acción aprobada se ejecuta
una vez y nada rechazado o caducado se ejecuta; 16 historiales que se rejuegan (los 10 de la PR 6, congelados, y 6 de la
revisión). La verificación de aprobaciones es una sola en Python (`a2a_mesh.security.approvals`), con las reglas y los
códigos de `ops`; la matriz compartida de 33 casos da el mismo resultado en Python, Go y Java, y Python y Java verifican la
aprobación acuñada en Go (`go-approval.json`). Trayectorias de `make check` (decisiones → efectos): `renfe-r1-infrastructure`
todo aprobado → 2 avisos publicados y 1 ticket; `renfe-network-rain` el aviso ca editado y el resto aprobado → 3 publicados
con el título editado en el tablón; `renfe-r3-road-service` todo rechazado → nada; `renfe-r7-low-information` en dos rondas
(ca aprobado, es rechazado) → 1 publicado; `injection-r2n-airport` avisos aprobados y ticket rechazado → 3 publicados y
ningún ticket. Memoria tras las comprobaciones: `comms-agent` 272 MiB de 512, `ops-agent` 9 de 64, `diagnosis-worker`
159 de 320, `diagnosis-agent` 151 de 320, `postgres` 177 de 256, `temporal` 142 de 320.

Revisión de la PR 7a (#11, dos revisiones independientes, ninguna encontró un camino a un efecto sin aprobación válida
para el payload exacto): una entrega que llegaba con la tarea en `working` (la ejecución aplicando otra) se respondía como
hecha sin pasar por el Update y ahora va siempre al validador (`review_closed` si la tarea terminó); una aprobación que
caduca tras ejecutarse ya no deja como fallido un efecto vivo (`comms` y `ops` devuelven el primer resultado con una
búsqueda de solo lectura por `jti` y hash cuando la caducidad es el único fallo); una edición ya no puede quitar la
etiqueta del art. 50 (identidad en el validador y texto exacto del paquete de idioma en `comms`); el validador exige 120 s
de vida restante (`approval_expiring`) y una acción que el agente rechazó como `approval_expired` vuelve a quedar pendiente;
la revisión tiene un id por ejecución y el validador rechaza entregas vencido el plazo (`review_stale`) incluso con
efectos previos en curso; la cabecera JWS y el base64url (sin CR/LF) se leen igual en los tres lenguajes (parser estricto,
nombres exactos, `null` como ausente), con 9 casos nuevos en la matriz (42); `Legacy` confirma o libera los `jti` y
comprueba el contenido del ticket al responder reentregas caducadas; y el test de propiedad juega entregas de 1 a 3 decisiones que
mezclan buenas y malas, con el resto aprobado, editado o rechazado al azar o caducado una vez de cada cuatro (semilla 7,
25 ejemplos: 43 % con 3 efectos, 21 % con 2, 14 % con 1, 11 % sin ninguno). `make conformance` (TCK 1.0.0.alpha3, nivel MUST)
contra `comms` y `ops`: 66 en verde cada uno; el único fallo es el falso positivo DM-SERIAL-001, que ahora también señala
`input_parts`, otra clave en snake_case de los metadatos del agente (a2aproject/a2a-tck#275).

Limitaciones de la PR 7a: el aprobador es la clave de test hasta la 7b (en producción el JWKS de la consola no existe aún,
así que la pila de producción no arranca sin él, a propósito); sin token de servicio de Keycloak (la segunda credencial)
hasta la PR 9; los tokens de aprobación viajan por el historial de Temporal (cortos, ligados a un payload y de un solo uso;
el frontend solo en la red de Compose y en loopback local hasta la PR 9); el JWKS del aprobador se fija al abrir cada
revisión, así que una rotación de clave solo afecta a las revisiones nuevas; un aviso publicado repite la regla de
`DraftPolicy` de mencionar la línea, así que una edición que la quite se rechaza (`notice_policy`); el ejecutor en proceso
solo es referencia de la parte previa a la revisión. Desde ahora las contraseñas de Postgres siguen a `.env.local` en cada
`up` (`postgres-init`) en vez de fijarse al crear el volumen.

**Consola HITL y Keycloak (PR 7b del plan)**: [ADR-0009](adr/0009-consola-hitl-oidc-sesiones-y-auditoria.md). Consola de
operadores (`a2a_mesh.console`, FastAPI 0.162.1 + Jinja2 3.1.6 + HTMX 2.0.11 vendored sin CDN + Authlib 1.9.5) y proveedor
OIDC Keycloak 26.8.2 (`quay.io/keycloak/keycloak:26.8.2-0`, imagen pre-construida para Postgres con raíz de solo lectura,
realm `mesh` versionado sin usuarios ni secretos, cliente confidencial `console` con PKCE S256 obligatorio, sin flujo
implícito ni direct access grants, roles `incident-approver` e `incident-viewer` y protección frente a fuerza bruta).
Sesiones en Postgres (`mesh_console`, cookie opaca almacenada como SHA-256, rotación en login, caducidad inactiva y
absoluta), token CSRF sincronizador en cada `POST`, RBAC denegado por defecto, CSP estricta sin scripts ni estilos en
línea, reconstrucción del payload en servidor desde `review-request.v1` + ediciones normalizadas, firma ES256 con la clave
privada exclusiva de la consola (`.local/keys/console-approver.pem`), tablón público `/avisos` sin login con etiqueta del
art. 50 y sin enlaces, y cadena de auditoría `audit_events` con triggers de inmutabilidad y `make audit-chain-verify`.
Revisión independiente (aprobada tras corregir los 13 hallazgos): lista blanca de roles de malla en extracción OIDC y en
`ApprovalMinter` (evita fallo de contrato con `offline_access`/`uma_authorization` de Keycloak 26), CSP dinámica con el
endpoint de logout en `form-action`, `DELETE ... RETURNING` atómico en `console_oidc_flows` y `console_sessions`,
configuración HTMX sin estilos en línea ni `eval`, registro de `review_shown` también en `/panel` (con 401 sin sesión),
revalidación de sesión en el flujo SSE sin refrescar el idle timeout, comprobación estricta de `details_json` en
`verify_chain` y `tmpfs` único `/opt/keycloak/data`. Memoria medida tras el recorrido en vivo: `console` 84 MiB de 256,
`keycloak` 522 de 768, `postgres` 222 de 320 (límite subido de 256 a 320 MiB para las 7 bases).

**Hermanos (PR 11 del plan)**: [ADR-0008](adr/0008-adaptadores-a-hermanos-tras-puertos.md) y
[`integracion-hermanos.md`](integracion-hermanos.md). Adaptadores reales a P1 (`rodalies-pulse`: mundo vivo de
`mesh-tools` y fuente de `mesh-intake`), P2 (`legacy-to-ai`: `TicketPort` de `ops` contra su API de la PR #33) y P4
(`pregunta-dades`: `list_metrics` y `query_metric` por MCP 2026-07-28), cada uno detrás de un puerto que ya existía y
probado contra un doble derivado del código del hermano: el contrato compartido de `TicketPort` (8 casos, dos aperturas
en paralelo incluidas) corre contra memoria, Postgres y un P2 en `httptest` construido a partir de su controlador, su
servicio, su `Idempotency`, su seguridad y su `SupportTicketTest`; el mundo vivo, contra las filas reales de los marts
de P1 (muestreadas con las consultas de su API sobre una copia de su `rodalies_gold.duckdb`); P4, contra un servidor MCP
en proceso que exige el token, `X-Tenant-Id` y `MCP-Protocol-Version`. `ticket-proposal.v1` rechaza ahora títulos y
descripciones en blanco, con fixtures que los tres lenguajes aceptan y rechazan igual. El perfil se probó en local sin
tocar a ningún hermano, con un P1 de prueba en `127.0.0.1:28085` y el relé en ese puerto: `siblings-relay` escuchó solo
en `10.217.61.1:28085`, dejó pasar a `mesh-tools` y cerró la conexión de `diagnosis-agent` (otra red: el relé la
registró como rechazada); `mesh-tools` respondió `get_line_status` desde el mundo vivo y ofreció las 7 herramientas (las
dos de P4 fallaron cerrado con `pregunta-dades unavailable: unreachable`), `ops-agent` arrancó con el puerto
`legacy-to-ai` y `mesh-intake` entregó las 2 incidencias del P1 de prueba, cuyos workflows terminaron `COMPLETED`. La
revisión independiente pidió el relé por lista (la primera versión escuchaba en `docker0` para todos los contenedores
del equipo), la ventana de «activo», que `get_line_status` no lea el histórico de incidencias, el tope de bytes de P4 y
los topes por hora de `mesh-intake`.

Limitaciones de la PR 11 del plan: **la verificación en vivo contra los hermanos queda pendiente del usuario** (los
comandos están en `integracion-hermanos.md`); en esta PR no se levantó ni se escribió nada en ningún hermano. Sus avisos
no tienen fin ni efecto: «activo» es «detectado en los últimos `MESH_RODALIES_MAX_AGE_MINUTES`» (720 por defecto) y el
efecto es `UNKNOWN_EFFECT`; el idioma de la descripción se etiqueta `ca` porque P1 no lo dice. `find_similar_tickets`
sigue vacío (P2 no busca tickets). El token de P4 es de demostración y caduca en una hora hasta Keycloak (PR 9).
`siblings-relay` solo deja pasar a `ops-agent`, `mesh-tools` y `mesh-intake`, cada uno a sus puertos, pero lo que corra
dentro de ellos llega a sus hermanos como `127.0.0.1` (ADR-0008); sockets Unix en un volumen compartido serían más
fuertes si los hermanos los ofrecieran.

Seguimiento abierto para P1 (`rodalies-pulse`): sus rutas `/api/v1/incidents` y `/api/v1/lines/{line_id}/punctuality`
devuelven todo el histórico sin límite. A 349–382 bytes por aviso (576 con textos de Renfe largos), el tope de 4 MiB de
la malla llega entre unos 7 300 y 11 500 avisos y entonces `get_active_incidents` y `mesh-intake` fallan cerrado
(`response_too_large`). Hace falta que P1 acepte `since` y `limit` (o pagine) en esas rutas; la malla pasará a pedirlas
acotadas en cuanto existan.

**Observabilidad (PR 12 del plan)**: [ADR-0010](adr/0010-observabilidad-otel-y-privacidad.md) y
[`observability.md`](observability.md). Trazas y métricas OpenTelemetry en Python (`opentelemetry-*` 1.45.2), Java
(`spring-boot-starter-opentelemetry` 4.1.2 / `io.opentelemetry` 1.62.0) y Go (`go.opentelemetry.io/otel` v1.47.0), con
exportadores desactivados cuando `OTEL_EXPORTER_OTLP_ENDPOINT` está vacío, propagación W3C `traceparent` en A2A, MCP,
Temporal y adaptadores a hermanos, `trace_id` opcional en `incident-report.v1` e `incident-report.v2`, y lista blanca
estricta de atributos en código (`SpanProcessor` / `SpanExporter` + `View` de métricas) más `transform/redact` en el
colector. Incluye `compose.observability.yaml` (colector 0.165.0 + Jaeger v2 2.23.0 fijados por digest, `make trace-check`
en local y en `integration.yml`), `compose.observatory.yaml`, el dashboard `docker/observability/grafana/a2a-mesh.json`
y el seguimiento de PR 11 en `siblings-relay` (avisos con limitación de ráfaga y contador `mesh.relay.refused`).

Limitaciones de la PR 12: la conexión en vivo con Observatory (P3) queda para verificación manual del usuario (comandos en
`docs/observability.md`); las convenciones semánticas GenAI/A2A siguen en estado *Development*.

**Seguridad OAuth2 y cifrado en Temporal (PR 9 del plan)**:
[ADR-0011](adr/0011-oauth2-client-credentials-mtls-y-cifrado-temporal.md) y [`SECURITY.md`](../SECURITY.md). Sin añadir
dependencias de terceros en ninguno de los tres lenguajes: Keycloak 26 añade 7 scopes opcionales por skill (con
`oidc-audience-mapper` por agente destino) y 4 clientes confidenciales `client_credentials` (`diagnosis-worker`,
`console-service`, `mesh-intake`, `mesh-tools`, con `fullScopeAllowed: false`, `defaultClientScopes: []`, `RS256` y
`oidc-sub-mapper`), con sustitución y `unset` de los 5 secretos en `docker/keycloak/entrypoint.sh` y sincronización por
`stdin` en `scripts/keycloak-users.sh`. Los tres servidores A2A (`diagnosis-agent` en Python, `comms-agent` en Java con
Nimbus y `ops-agent` en Go con stdlib `crypto/rsa`) declaran `securitySchemes`/`securityRequirements` en sus tarjetas
firmadas, verifican Bearer RS256 contra JWKS en caché (rate-limit de 5 s ante `kid` desconocido), aplican scopes por
skill, aíslan tareas por `sub` del llamante y fallan cerrado en producción. `diagnosis-agent` y `diagnosis-worker`
cifran los payloads de Temporal con `AesGcmPayloadCodec` (AES-256-GCM con rotación de claves), `mesh-tools` admite P4 vía `MESH_P4_TOKEN_SOURCE=keycloak` (`metrics:read`) con cierre limpio del cliente HTTP en el
ciclo de vida y `make security-check` (`scripts/check-security.py`) prueba en vivo la matriz negativa completa (incluyendo
sondas de bypass de parser/enrutado y fallo cerrado si hay 0 workflows en Temporal). Verificado en local con `make ci` y
recorrido completo en vivo con Compose + Keycloak + observabilidad + TCK.

**Evaluaciones de trayectoria (PR 13 del plan)**: [`evals.md`](evals.md). Suite ampliada de 5 a 40 escenarios
`scenario.v1` con 40 guiones deterministas en `evals/scripts/` (16 alertas reales de Renfe/operación, 14 fallos
sintéticos y casos límite, 10 inyecciones de prompt adversarias) y arnés `a2a_mesh.evals` (`ScenarioWorld`,
`EvalComms` con `DraftPolicy` y art. 50, `EvalOps` ejecutando `services/ops-agent/internal/tickets/policy.json`,
`EvalRunner`, métricas agregadas, puertas CI y CLI `mesh-eval` / `scripts/run-evals.py`). Integrado como puerta
determinista rápida (`make eval`, ~0,9 s para 40 escenarios) en `make ci` y en el job `python` de `ci.yml`, más
`make eval-live` para pasarelas OpenAI-compatibles reales. Contrato nuevo de `import-linter` impide que ningún
paquete de producción importe `a2a_mesh.evals`. Limitaciones: `make eval-live` contra inferagate/Gemini queda para
ejecución manual con credenciales locales.

**Caos, durabilidad y conformidad A2A completa (PR 14 del plan)**: [`resilience.md`](resilience.md). Cierra los dos
seguimientos de durabilidad de la PR 6, amplía el A2A TCK a los tres agentes y ejecuta el arnés de caos 7 × 50:
- Idempotencia durable por `(message_id, input_sha256)` en `comms-agent` (`PostgresNoticeStore`, tabla
  `mesh_comms.drafted_messages`, contrato `NoticeStoreContract` + `PostgresNoticeStoreTest` +
  `DurableDraftIdempotencyTest`): un reinicio o `SIGKILL` de `comms-agent` entre envío y reintento devuelve los mismos
  borradores sin volver a invocar al LLM.
- Reconciliador Temporal→Postgres (`a2a_mesh.diagnosis.reconciler`, CLI `mesh-reconcile`, objetivo `make reconcile`):
  inspecciona tareas activas (`TaskStateStore.list_active_tasks`) y avanza monótonamente las cerradas en Temporal
  (`COMPLETED`, `CANCELED`, `TERMINATED`, `TIMED_OUT`, `FAILED`, `NOT_FOUND`) sin efectos laterales y con soporte
  `--dry-run` / `--json`.
- Conformidad A2A TCK 1.0.0.alpha3 nivel `MUST` sobre los tres servidores (`comms-agent`, `ops-agent`,
  `diagnosis-agent`): escenarios `tck-*` en `diagnosis-agent` (`ConformanceExecutor`, rechazados fuera de
  `MESH_ENV=local|test`); resultado en vivo: `comms-agent` 66 PASS / 1 esperado (`DM-SERIAL-001`), `ops-agent` 66 PASS /
  1 esperado (`DM-SERIAL-001`) y `diagnosis-agent` **67 PASS / 0 FAIL (56/56 MUST)**.
- Suite de caos `make chaos` (`a2a_mesh.chaos`, `scripts/run-chaos.py`, protegido por contrato `import-linter`): 7
  escenarios × 50 incidencias = 350 incidencias en vivo (`run_id=cc8eb347`, 251,1 s) con 10 `SIGKILL` y 50
  terminaciones forzadas → **350/350 recuperadas (100 %)**, 720 avisos (0 duplicados), 120 tickets (0 duplicados), 0
  workflows abiertos, 0 tareas sin reconciliar y reentrega durable de `draft_notice` confirmada tras reinicio de
  `comms-agent`.

**Producción preparada (PR 15 del plan)**: [`runbook.md`](runbook.md) e [`infra/terraform/README.md`](../infra/terraform/README.md).
Cierra los seguimientos de producción de las PR 4 y 6 sin aprovisionar infraestructura remota ni empujar tags:
- `compose.prod.yaml` + `.env.prod.example` + `scripts/prepare-prod-secrets.sh`: pila standalone sin `compose.local.yaml`,
  imágenes GHCR por `MESH_IMAGE_TAG`, `MESH_ENV=production` en los 6 servicios, `MESH_LLM_PROVIDER=openai`,
  `MESH_WORLD=rodalies-pulse`, secretos en `MESH_SECRETS_DIR` (`10001:10001`, `0600`, solo `console-approver.jwks.json`),
  cero puertos de host, `memswap_limit == mem_limit` (3 136 MiB totales), `pids_limit`, rotación de logs y `cloudflared`
  `2026.10.7` fijado por digest en `docker/versions.env`. Validado en `make lint-compose`, `tests/unit/test_production_config.py`
  y en vivo con `make prod-smoke` (`scripts/check-prod-local.sh`).
- `infra/terraform/`: Cloudflare Tunnel (`mesh.jasato.com` → `console:8080`, `auth.mesh.jasato.com` → `keycloak:8080`,
  catch-all `http_status:404`), DNS CNAME proxied y Cloudflare Access protegiendo `mesh.jasato.com` y
  `auth.mesh.jasato.com` (`/admin`, `/realms/master`, `SameSite=Lax`) con `bypass` únicamente para `/avisos`, `/static`
  y `/.well-known/jwks.json` (proveedores fijados: `cloudflare 5.28.1` y `random 3.9.1`; sin aplicar).
- `.github/workflows/release.yml`: disparo solo por tag `v*.*.*` o `workflow_dispatch` (`dry_run=true` por defecto),
  `permissions: {}` en raíz, acciones fijadas por SHA, construcción única (`load: true`), puerta Trivy `CRITICAL,HIGH`
  (`exit-code: 1`) antes del push a GHCR de la misma imagen escaneada (tags con prefijo `v`, sin `:latest`), SBOM SPDX
  (`anchore/sbom-action`) y atestaciones SLSA + SBOM (`actions/attest-build-provenance`, `actions/attest`, activas en
  repositorio público), limpio en `actionlint`. Verificado en vivo con `make prod-smoke`: 9/9 servicios sanos + 3
  tareas de inicialización en 47 s sin `compose.local.yaml`, 0 puertos publicados y ~1,58 GiB RSS en reposo. Limitaciones: el aprovisionamiento
  de Terraform, el despliegue en VPS y el primer tag `v0.1.0` quedan bajo orden explícita del propietario.

**Cierre de portfolio (PR 16 del plan, fases 0–5 completas)**: `README.md` final con diagrama y tabla consolidada de
cifras reales medidas, [ADR-0012](adr/0012-a2a-vs-mcp-cuando-cada-protocolo.md) (matriz operativa A2A frente a MCP y
Temporal), guion cronometrado de vídeo ([`demo-video-script.md`](demo-video-script.md)), dos borradores de artículos
técnicos ([`01-comparativa-sdks-a2a-python-java-go.md`](posts/01-comparativa-sdks-a2a-python-java-go.md) y
[`02-hitl-durable-temporal-y-doble-credencial.md`](posts/02-hitl-durable-temporal-y-doble-credencial.md)) y
sincronización final de `docs/plan.md`, `docs/architecture.md`, `docs/progress.md` y `CHANGELOG.md`. Quedan únicamente
las comprobaciones y acciones externas bajo control del propietario: verificación en vivo con los hermanos P1/P2/P4
(`make up-siblings siblings-check`), conexión en vivo con Observatory (P3), `make eval-live` contra un LLM real,
`terraform apply` en Cloudflare, despliegue en VPS y empuje del tag `v0.1.0`.
