# Progreso

| Fase | PR | Estado | Evidencia |
|---|---|---|---|
| 0 Fundaciones | 1 `chore/bootstrap` | fusionada (#1) | `make ci` verde en local en la rama: pytest 25 tests con 100 % de ramas, Maven 19 tests con JaCoCo al 88,9 % de líneas y 100 % de ramas, Go 93,2 % de sentencias con `-race`, `repo-checks` sin fugas en todo el historial; `make audit` sin vulnerabilidades |
| 0 Fundaciones | 2 `ci/github-actions` | fusionada (#2) | `make ci` verde en local; actionlint limpio; tests de fallo cerrado del escaneo (clon superficial e imagen sin digest) |
| 1 Contratos y A2A | 3 `feat/contracts` | fusionada (#4) | `make ci` verde en local con `main` (PR 2) integrada: pytest 390 tests con 100 % de ramas, Maven 288 tests con JaCoCo al 94,7 % de líneas y 100 % de ramas, Go 95,3 % de sentencias con `-race`, `repo-checks` sin fugas; `make contracts`: las 44 fixtures válidas aceptadas, las 159 inválidas rechazadas, 8 hashes RFC 8785 idénticos, 10 payloads no hasheables exactamente y los 16 documentos de las reglas del parser (4 en el límite, 12 más allá) tratados igual en Python, Java y Go; `lint-contracts` falla con la copia de Go alterada; `make audit` sin vulnerabilidades |
| 1 Contratos y A2A | 4 `feat/comms-agent` | fusionada (#5) | `make ci` verde en local: pytest 391 tests con 100 % de ramas, Maven 362 tests (1 omitido: la regeneración de vectores) con JaCoCo al 96,3 % de líneas y 94,7 % de ramas, Go 95,8 % de sentencias, `repo-checks` sin fugas; `make audit` sin vulnerabilidades y OSV sin avisos para los 119 paquetes Maven de ejecución; `make up && make check`: tarjeta servida verificada con `a2a-sdk` 1.3.0 y borradores ca/es válidos con el LLM doble; firma interoperable en ambos sentidos y con los 5 vectores oficiales; TCK 1.0.0.alpha3 nivel MUST por JSON-RPC: 66 tests en verde, 1 falso positivo documentado (DM-SERIAL-001), 168 omitidos por transporte o capacidad no declarados |
| 1 Contratos y A2A | 5 `feat/diagnosis-agent` | fusionada (#6) | `make ci` verde en local con `main` (PR 4) integrada: pytest 621 tests con 99,2 % de ramas, Maven 416 tests (1 omitido), Go 95,3 % de sentencias, `repo-checks` sin fugas; `make audit` sin vulnerabilidades; `make keys up check down`: tarjetas de `comms` y `diagnosis` verificadas con `a2a-sdk`, petición sin `A2A-Version` rechazada y los 5 escenarios completados con borradores del `comms-agent` Java real en los idiomas de la política (ca/es; ca/es/en con la R2 Nord); vectores de firma Java y Python verificados; memoria tras los 5 escenarios: `diagnosis` 117 MiB de 256, `mesh-tools` 56 de 128, `comms` 242 de 512 |
| 2 Durabilidad y HITL | 6 `feat/temporal-workflow` | en revisión | `make ci` verde tres veces seguidas en local con `main` (PR 8) integrada: pytest 699 tests con 98,5 % de ramas, Maven 436 tests (1 omitido), Go 94,3 % de sentencias, `repo-checks` sin fugas; `make audit` sin vulnerabilidades; `make keys up check resume-check down` con los nombres estándar: los 5 escenarios por Temporal con el `comms` Java real, `ops` con un solo ticket por apertura doble, una segunda pasada deduplicada (10 envíos, 5 ejecuciones de `IncidentResponseWorkflow`) y el worker matado tras `diagnose`: `gather_context` y `diagnose` en el intento 1, `plan_actions` en el 2, libro de 4 llamadas al LLM y un solo juego de borradores ca/es; un reinicio de `diagnosis-agent` sigue sirviendo las tareas desde Postgres |
| 2 Durabilidad y HITL | 7 `feat/hitl-console` | pendiente | — |
| 3 Go, seguridad e integración | 8 `feat/ops-agent` | en revisión | `make ci` verde en local tras la revisión: pytest 652 tests, Maven 430 tests (1 omitido) con JaCoCo al 96,2 % de líneas y 92,9 % de ramas, Go 94,3 % de sentencias con `-race` (Postgres real con Testcontainers), `repo-checks` sin fugas; `make audit` y `govulncheck -test` sin vulnerabilidades; `make keys up check conformance down` completo (el TCK solo falla en lo esperado): tarjeta de `ops` verificada con `a2a-sdk`, `-32009` sin cabecera, `propose_ticket` → P2 `infrastructure`, `open_ticket` dos veces → el mismo `ticket_id`, propuesta alterada rechazada (`approval_payload`); TCK MUST contra `ops`: 55 en verde y solo el falso positivo DM-SERIAL-001; test de doble entrega: 16 entregas paralelas → 1 ticket en memoria y en Postgres, 8 por HTTP → 1 ticket; `dedupe_key` recalculada, conflictos solo por contenido, historial sin token ni entrada, tareas acotadas |
| 3 Go, seguridad e integración | 9 `feat/security` | pendiente | — |
| 3 Go, seguridad e integración | 10 legacy-to-ai `feat/support-tickets` | pendiente | — |
| 3 Go, seguridad e integración | 11 `feat/sibling-adapters` | en revisión | `make ci` verde dos veces en local tras la revisión: pytest 800 tests con 98,8 % de ramas, Maven 440 tests (1 omitido) con JaCoCo al 96,1 % de líneas y 93,0 % de ramas, Go 94,2 % de sentencias con `-race` (el contrato de `TicketPort` contra memoria, Postgres y un P2 de prueba), `repo-checks` sin fugas; `make audit` sin vulnerabilidades; `make keys up check down` con la configuración por defecto (sin red) completa los 5 escenarios (en otros puertos del host, porque otra sesión ocupaba los compartidos); perfil `siblings` probado contra un P1 de prueba, no contra los hermanos; la verificación en vivo con los hermanos queda pendiente del usuario |
| 4 Observabilidad, evals y caos | 12 `feat/observability` | pendiente | — |
| 4 Observabilidad, evals y caos | 13 `feat/trajectory-evals` | pendiente | — |
| 4 Observabilidad, evals y caos | 14 `feat/chaos-conformance` | pendiente | — |
| 5 Producción y cierre | 15 `feat/production` | pendiente | — |
| 5 Producción y cierre | 16 `docs/portfolio` | pendiente | — |

Este fichero registra comprobaciones reales y limitaciones; el alcance aceptado está en [`plan.md`](plan.md). La PR 3
del plan se fusionó como #4 (Dependabot ocupó la #3), así que los números de PR de GitHub ya no coinciden con los del
plan.

**Fase 1 cerrada (20-11-2026).** `main` en `62874d4`: contratos compartidos, `comms-agent` (Java) y `diagnosis-agent`
+ `mesh-tools` (Python) se hablan por A2A v1.0 con tarjetas firmadas y claves fijadas; `make keys up check down`
completa los 5 escenarios contra el agente Java real. Pendiente de la fase 2 en adelante: Temporal y aprobación humana
(PR 6–7), el agente Go y la seguridad OAuth2 (PR 8–9). Seguimiento abierto para la PR 7: quitar la query y el fragmento
de las URL permitidas en `DraftPolicy` (hoy la lista blanca está vacía por defecto).

La fase 0 solo puso fundaciones: los servicios exponían salud y nada más. Desde la PR 4 del plan hay un servidor A2A
(`comms`) y un primer `compose.yaml`, desde la PR 5 una incidencia recorre `diagnosis` → `mesh-tools` → `comms` en
Compose y desde la PR 6 lo hace como workflow durable de Temporal; todavía no hay ninguna cifra de evals, caos o coste con
un LLM real.

**CI (PR 2)**: `ci.yml` en PR y push a `main`, sin `schedule`, acciones fijadas por SHA y `permissions: {}`. Un job
`changes` decide qué lenguajes corren; `audit` solo corre si cambia un lockfile o `docker/versions.env`; `repo-checks`
corre siempre; `ci-ok` es el único check obligatorio de `main` y falla si algún job necesario no acaba en `success` o
`skipped`.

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
