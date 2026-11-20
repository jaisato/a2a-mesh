# ADR-0006: Agente de operaciones determinista en Go: reglas de tickets, verificación de la aprobación e idempotencia

- Estado: Aceptada
- Fecha: 2026-11-21

## Contexto

`ops` es el tercer agente (Go 1.27, `a2a-go` v2): propone tickets de soporte a partir de una incidencia diagnosticada
(`propose_ticket`) y los abre (`open_ticket`), que es **el primer efecto lateral de la malla**. El plan exige dos
credenciales por efecto (decisión 4 del diseño: token de servicio, que llega con la PR 9, y token de aprobación JWS
ES256 que firma la consola tras el login del humano) y un almacén de tickets propio por defecto (decisión 10), con
`legacy-to-ai` detrás del mismo puerto en el perfil `siblings`. Los agentes son durables por idempotencia: una doble
entrega produce un solo ticket. Por fuera debe comportarse como `comms` ([ADR-0003](0003-servidor-a2a-java.md)): solo
A2A 1.0, errores RFC 9457 sin eco, tope de 256 KiB, tarjeta firmada y `MESH_ENV` sin definir igual a producción.

## SDK

Versiones de `github.com/a2aproject/a2a-go/v2` en `proxy.golang.org` el 2026-11-21: v2.9.0 (2026-11-17) cae dentro de la
ventana de dos semanas; se fija **v2.8.0 (2026-11-06)**. Comprobado en su código: `a2asrv.NewJSONRPCHandler` implementa
el binding JSON-RPC de la spec 1.0 (métodos en PascalCase, `a2a.Version = "1.0"`, `A2A-Version` ausente se lee como 0.3
y recibe `VersionNotSupportedError`), y `a2acrypto.Signer`/`Verifier` firman y verifican la tarjeta (JWS RFC 7515 sobre
la forma RFC 8785 sin `signatures`, cabecera `{alg, kid, typ: JOSE, jku}`, resolución de clave por `kid` con el `jku`
marcado como no confiable). No arrastra OpenTelemetry (llega en la PR 12) y pide Go ≥ 1.26. Resto de módulos:
`jackc/pgx/v5` v5.12.0 (2026-10-31) y, solo en tests, `testcontainers-go` y su módulo `postgres` v0.45.0 (2026-11-05).
Imágenes: compila en `GO_IMAGE` y corre sobre `scratch`; la base de los tests es `postgres:17.11-bookworm` (2026-11-05,
fijada por digest en `docker/versions.env`).

## Decisión

### Sin LLM

`ops` es determinista a propósito: un ticket es un registro estructurado (categoría, prioridad, líneas, clave de
deduplicación) y no prosa; unas reglas versionadas se auditan y se prueban con tablas, y la misma entrada da siempre la
misma propuesta, que es lo que hace estable la `dedupe_key`; y hay un modelo menos en el bucle al que una alerta con
inyección de prompt pueda convencer. El texto libre del diagnóstico (salida de un LLM sobre texto no confiable) se copia
como dato y acotado, nunca como instrucción. Cada tarea lleva `mesh.usage` con `model: "rules"` y cero tokens y coste.

### Reglas de `propose_ticket` (`internal/tickets/policy.json`)

Las reglas viven en un fichero JSON embebido en el binario, no en el código; un test comprueba que cubre todos los
valores de las enumeraciones de `incident.v1`. `propose` es una función pura de la política y la entrada.

- **Categoría** desde `diagnosis.probable_cause` (lo concluye el diagnóstico, no la alerta):

  | Causa GTFS-RT | Categoría |
  |---|---|
  | `TECHNICAL_PROBLEM`, `MAINTENANCE`, `CONSTRUCTION` | `infrastructure` |
  | `WEATHER` | `weather` |
  | `STRIKE` | `staff` |
  | `ACCIDENT`, `DEMONSTRATION`, `POLICE_ACTIVITY`, `MEDICAL_EMERGENCY` | `third_party` |
  | `SPECIAL_EVENT`, `HOLIDAY`, `OTHER_CAUSE`, `UNKNOWN_CAUSE` | `other` |

  GTFS-RT no tiene causa de material rodante, así que `rolling_stock` nunca sale de las reglas; el humano puede editar la
  propuesta en la revisión (PR 7).
- **Prioridad**: gravedad (`incident.severity`) × alcance (una o dos líneas, o tres o más) × hora punta. Hora punta es de
  lunes a viernes de 06:30 a 09:30 y de 17:00 a 20:00 (fin excluido) en hora de `Europe/Madrid`, calculada desde
  `incident.detected_at` con las zonas horarias embebidas (cambios de horario incluidos).

  | Gravedad | Una o dos líneas, fuera de punta | Una o dos líneas, punta | Tres o más, fuera de punta | Tres o más, punta |
  |---|---|---|---|---|
  | `SEVERE` | P2 | P1 | P1 | P1 |
  | `WARNING` | P3 | P2 | P2 | P1 |
  | `INFO` | P4 | P4 | P4 | P3 |
  | `UNKNOWN_SEVERITY` | P3 | P3 | P2 | P2 |

- **Líneas afectadas**: las de la incidencia y, detrás, las que solo nombra el diagnóstico, sin repetir y como mucho 20.
- **Título y descripción** desde plantillas por idioma (`es` por defecto; `ca` y `en` disponibles cambiando `language`):
  categoría, líneas y efecto en el título; hora local, punta, retraso, causa y resumen del diagnóstico (marcado como
  generado por IA) en la descripción. Se recortan a 120 y 2000 puntos de código, como pide el contrato.
- **`dedupe_key`** = SHA-256 hexadecimal de la forma JCS de `{incident_id, category}`: un ticket por incidencia y
  categoría, la proponga la acción que la proponga. `proposal_id` = `tkp-` + el sufijo de `action_id`.
- La salida se valida contra `ticket-proposal.v1` antes de salir (falla cerrado). Un diagnóstico de otra incidencia, o
  una causa, gravedad o efecto sin regla, termina la tarea en `TASK_STATE_FAILED` con un código fijo.

### Verificación de la aprobación (`open_ticket`)

La entrada es `open-ticket-input.v1` (nuevo contrato): `action_id`, la propuesta exacta y la aprobación como JWS compacto
(como mucho 4096 caracteres, tres segmentos base64url y firma de 86). El agente la lee con el parser estricto desde los
**bytes recibidos**: la puerta HTTP guarda el cuerpo y el skill extrae el `data` de la única parte tal como llegó, así que
el hash nunca se calcula sobre lo que el SDK ya decodificó (que habría tragado claves duplicadas o sustitutos sueltos).
Antes de tocar el almacén comprueba, en este orden y con un código fijo por fallo:

| Comprobación | Código |
|---|---|
| tres segmentos base64url estrictos, cabecera JSON sin `crit`, firma de 64 bytes | `approval_malformed` |
| `alg` es `ES256` (ni `none`, ni HMAC, ni otra curva) | `approval_algorithm` |
| `kid` está en el JWKS fijado (`MESH_APPROVAL_JWKS_FILE`; cada `kid` debe ser la huella RFC 7638 de su clave; nunca se descarga nada y el `jku` se ignora) | `approval_unknown_key` |
| firma ES256 válida con esa clave | `approval_signature` |
| claims válidos contra `approval-claims.v1` con el parser estricto | `approval_claims` |
| `exp` en el futuro con 60 s de margen | `approval_expired` |
| `iat` no más de 60 s en el futuro | `approval_not_yet_valid` |
| `0 < exp − iat ≤ 900` | `approval_lifetime` |
| `aud` contiene `ops-agent` | `approval_audience` |
| `roles` contiene `incident-approver` | `approval_role` |
| `act.skill == "open_ticket"` | `approval_skill` |
| `act.action_id` es el `action_id` de la entrada | `approval_action` |
| `act.incident_id` es el de la propuesta | `approval_incident` |
| `act.payload_sha256` es el SHA-256 JCS de la propuesta recibida | `approval_payload` |
| el `action_id` de la propuesta es el de la entrada | `proposal_action_mismatch` |
| el `jti` no autorizó otra propuesta (lo comprueba el almacén) | `approval_jti_reused` |
| no hay otro ticket con esa `dedupe_key` y otra propuesta | `ticket_conflict` |

Cualquier fallo de la aprobación termina en **`TASK_STATE_REJECTED`** («el agente decidió no hacerlo»), con el código en
`metadata["mesh.reason"]` y en el mensaje de estado, sin repetir claims, token ni propuesta. Una entrada que no cumple su
contrato es `TASK_STATE_FAILED` con puntero y palabra clave (como en `comms`), y un fallo del almacén es `TASK_STATE_FAILED`
`ticket_store_unavailable`, que se puede reintentar sin riesgo.

### Idempotencia y `jti` de un solo uso

`TicketPort.Open` es idempotente por `dedupe_key`. Un `jti` autoriza **una propuesta**: si vuelve con esa misma propuesta
es una reentrega (el orquestador reintenta tras un corte) y devuelve el mismo `ticket-ref.v1` sin abrir nada; si vuelve
con otra, es una reutilización y se rechaza. Rechazar también la reentrega rompería la idempotencia que el plan exige, y
no autoriza ningún efecto nuevo: el token está ligado al hash exacto. Una segunda aprobación de la misma propuesta (otro
`jti`) también devuelve el mismo ticket, y una propuesta distinta con la misma `dedupe_key` es `ticket_conflict`.

- **Postgres**: `tickets` con `UNIQUE(external_ref)` (la `dedupe_key`) y `used_jti(jti PRIMARY KEY, external_ref, payload_sha256)`,
  escritos en una sola transacción READ COMMITTED: los dos `INSERT ... ON CONFLICT DO NOTHING` hacen que una entrega
  concurrente espere a que la primera confirme y luego lea sus filas; un `jti` reutilizado deshace también el ticket que
  la transacción acabase de insertar. El esquema se crea al arrancar.
- **En memoria**: las mismas reglas bajo un mutex. Pierde los tickets al reiniciar, así que el arranque lo rechaza salvo
  con `MESH_ENV=local` o `test`; sin `MESH_ENV` hace falta `MESH_TICKET_DATABASE_URL`.
- **`legacy-to-ai`**: el puerto existe como esqueleto (`tickets.Legacy`, siempre `ticket_port_unavailable`); el adaptador
  real (`POST /internal/v1/support-tickets` con `Idempotency-Key` = `dedupe_key`) llega en la PR 11.
- `ticket_id` = `tkt-` + 26 caracteres aleatorios; `opened_at` en segundos UTC, para que el ticket leído de Postgres sea
  idéntico al primero que se devolvió.

### Servidor A2A

Los mismos ajustes que `comms`, implementados alrededor de `a2asrv`:

- Rutas propias: `GET /.well-known/agent-card.json` (bytes exactos de la tarjeta firmada), `GET /.well-known/jwks.json`,
  `GET /healthz` y `POST /` (JSON-RPC). Todo lo demás es `application/problem+json` con `type`, `title` y `status`
  (`404`, `405` con `Allow`, `415` sin `application/json`, `413` por encima de 256 KiB, declarado o por trozos).
- La puerta responde ella misma `-32009` a todo lo que no traiga exactamente un `A2A-Version` 1.0 (cabecera, o parámetro
  de consulta como admite el SDK) y `-32004` a `SendStreamingMessage`, `SubscribeToTask` y `GetExtendedAgentCard`, que la
  tarjeta no ofrece. Después reescribe el `message` de todo error JSON-RPC, también los del SDK, por un texto fijo por
  código: el SDK repetía la versión pedida, el carácter que no parseaba o el id de tarea. `data` (el `ErrorInfo` del SDK)
  se conserva.
- No se usa `NewAgentCardEnforcer`: además de las capacidades, rechaza las partes cuyo tipo no esté en `inputModes`
  (`application/json`), y los escenarios del TCK envían texto; los skills ya exigen una única parte de datos.
- Almacén de tareas en memoria con un único dueño, `anonymous`: sin usuario autenticado el del SDK rechaza `ListTasks`.
  **TODO de la PR 9**: dueños reales con client credentials de Keycloak.
- La tarjeta se firma al arrancar con `a2acrypto.Signer` (clave ES256 de `MESH_AGENT_SIGNING_KEY_PATH`, `kid` = huella RFC
  7638, `jku` anunciado y nunca seguido) sobre `json.Marshal` de la tarjeta, que es justo lo que se sirve sin
  `signatures`. `open_ticket` se declara como efecto lateral en su descripción y con las etiquetas `side-effect` y
  `requires-approval`. Skill por `metadata["mesh.skill"]`, obligatorio porque hay dos.
- Escenarios del TCK por prefijo de `messageId` (`Conformance`), solo con `MESH_A2A_CONFORMANCE_SCENARIOS=true` y
  `MESH_ENV` local o test.

### Contenedor

Binario estático sobre `scratch` (sin shell ni gestor de paquetes), uid 10001, raíz de solo lectura y `ops-agent
-healthcheck` como healthcheck. La clave del aprobador es, hasta la PR 7, una **clave de test** que genera `make keys`
(`.local/keys/approver-test.pem`, con su JWKS público montado como `MESH_APPROVAL_JWKS_FILE`); la PR 7 la sustituye por la
clave de firma de la consola.

## Alternativas

- **Redactar el ticket con un LLM.** Descartado por lo dicho arriba; si hiciera falta prosa mejor, sería una sugerencia
  aparte que el humano acepta en la revisión, no el ticket.
- **Rechazar toda segunda presentación de un `jti`.** Descartado: el reintento tras un corte devolvería un rechazo en vez
  del ticket ya abierto, y el orquestador no podría distinguirlo de un ataque.
- **Descargar el JWKS de la consola por URL.** Descartado: el mismo problema que seguir el `jku` de una tarjeta; la clave
  se fija en un fichero.
- **`ticket_id` derivado de la `dedupe_key`.** Posible, pero un id aleatorio hace que la prueba de «mismo ticket» dependa
  de verdad del almacén y no de una función determinista.
- **Imagen distroless.** Válida; `scratch` basta (sin TLS saliente, zonas horarias embebidas) y no hay digest que fijar.

## Consecuencias

- El primer efecto lateral queda tras una aprobación verificada en el propio agente: un orquestador comprometido no
  puede abrir un ticket sin un token firmado por la clave fijada y ligado a esa propuesta exacta.
- La PR 6 trae el primer Postgres de Compose; mientras no esté en `main`, `ops` corre en Compose con el almacén en memoria
  (`MESH_ENV=local`) y el de Postgres se prueba con Testcontainers. Para los tests, `scripts/test-go.sh` da al contenedor
  de Go el socket de Docker y la red del host.
- Imagen de unos 22 MB; el contenedor usa unos 8 MiB de sus 64.
- TCK (`make conformance`): mismo resultado que `comms`, con el mismo falso positivo DM-SERIAL-001 sobre las claves de
  `mesh.usage` ([a2aproject/a2a-tck#275](https://github.com/a2aproject/a2a-tck/issues/275)).
