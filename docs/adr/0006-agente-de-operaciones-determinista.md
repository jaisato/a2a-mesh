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
| la `dedupe_key` es la que da la regla para su `incident_id` y `category` (se recalcula, nunca se confía en la recibida: si no, un productor podría usar una clave por llamada o la de otra incidencia) | `proposal_dedupe_key_mismatch` |
| el `jti` no autorizó otro payload (lo comprueba el almacén) | `approval_jti_reused` |
| no hay otro ticket con esa `dedupe_key` y otro contenido | `ticket_conflict` |

Cualquier fallo de la aprobación termina en **`TASK_STATE_REJECTED`** («el agente decidió no hacerlo»), con el código en
`metadata["mesh.reason"]` y en el mensaje de estado, sin repetir claims, token ni propuesta. Una entrada que no cumple su
contrato es `TASK_STATE_FAILED` con puntero y palabra clave (como en `comms`), y un fallo del almacén es `TASK_STATE_FAILED`
`ticket_store_unavailable`, que se puede reintentar sin riesgo.

### Idempotencia y regla del `jti`

**Un `jti` liga un payload**: si vuelve con el mismo payload es una reentrega (el orquestador reintenta tras un corte) y
recibe el primer resultado, el mismo `ticket-ref.v1`, sin abrir nada; con otro payload se rechaza
(`approval_jti_reused`). Rechazar también la reentrega rompería la idempotencia que el plan exige, y no autoriza ningún
efecto nuevo: el token está ligado al hash exacto. Es la regla de toda la malla: la aplican igual el validador del
Update (PR 7), `comms` y `ops`.

**La reentrega no caduca con el token** (revisión de la PR 7a): si un reintento llega después de `exp` + 60 s y la caducidad
es el **único** fallo (firma, `kid`, claims, vida, audiencia, rol, skill, acción, incidencia y hash del payload, todo
válido), el verificador devuelve los claims junto con `approval_expired` y el agente hace una búsqueda **de solo lectura**
por (`jti`, hash del payload): si ese `jti` ya ejecutó exactamente ese payload, devuelve el primer resultado (`ticket-ref.v1`
en `ops` con `used_jti`, `legacy_used_jti` o la memoria; `published-notice.v1` en `comms`); si no, `approval_expired`. Sin
esto, un corte largo dejaba registrado como fallido un efecto que sí había ocurrido. Un token caducado nunca autoriza nada
nuevo.

`TicketPort.Open` es idempotente por `dedupe_key` y compara **solo el contenido** (`incident_id`, `category`, `priority`,
`title`, `description` y `affected_lines`, como deduplica `legacy-to-ai` desde su PR #33), no `proposal_id` ni
`action_id`: el mismo contenido, reentregado, aprobado otra vez (otro `jti`) o propuesto por otra acción, es el mismo
ticket, y otro contenido con la misma `dedupe_key` es `ticket_conflict`. `TicketPort.Get` recupera un `ticket-ref.v1`
por su `external_ref` (la `dedupe_key`), y el estado que se devuelve es siempre el guardado.

- **Postgres**: `tickets` con `UNIQUE(external_ref)` (la `dedupe_key`) y `content_sha256`, y `used_jti(jti PRIMARY KEY, external_ref, payload_sha256)`,
  escritos en una sola transacción READ COMMITTED: los dos `INSERT ... ON CONFLICT DO NOTHING` hacen que una entrega
  concurrente espere a que la primera confirme y luego lea sus filas; un `jti` reutilizado deshace también el ticket que
  la transacción acabase de insertar. El esquema se crea al arrancar.
- **En memoria**: las mismas reglas bajo un mutex. Pierde los tickets al reiniciar, así que el arranque lo rechaza salvo
  con `MESH_ENV=local` o `test`; sin `MESH_ENV` hace falta `MESH_TICKET_DATABASE_URL`.
- **`legacy-to-ai`** (`MESH_TICKET_PORT=legacy-to-ai`, PR 11, [ADR-0008](0008-adaptadores-a-hermanos-tras-puertos.md)):
  `tickets.Legacy` llama a `POST /internal/v1/support-tickets` con `Idempotency-Key` = `dedupe_key`. `legacy-to-ai` solo
  guarda una referencia de la aprobación (`approval_ref`, el SHA-256 del token), así que el adaptador liga el `jti` en
  local (`legacy_used_jti` en Postgres, o en memoria), con la misma regla, antes de llamar.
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
- Almacén de tareas propio (`server.Tasks`, la interfaz `taskstore.Store` del SDK) con un único dueño, `anonymous`: sin
  usuario autenticado el del SDK rechaza `ListTasks`. **TODO de la PR 9**: dueños reales con client credentials de
  Keycloak. Mientras cualquiera puede leer las tareas, el historial guarda la entrada solo como `input_sha256` e
  `input_bytes`, y el token de aprobación como `approval_sha256`: nunca el token ni la propuesta. Está acotado: al crear
  una tarea se descartan las terminales de más de `MESH_A2A_TASK_TTL` (1 h por defecto) y después las más antiguas por
  encima de `MESH_A2A_MAX_TASKS` (1000); si las que quedan siguen en curso, la nueva se rechaza en vez de crecer. Cada
  tarea ocupa unos pocos KiB, así que 1000 caben de sobra en los 64 MiB del contenedor aunque las peticiones lleguen a
  256 KiB.
- La tarjeta se firma al arrancar con `a2acrypto.Signer` (clave ES256 de `MESH_AGENT_SIGNING_KEY_PATH`, `kid` = huella RFC
  7638, `jku` anunciado y nunca seguido) sobre `json.Marshal` de la tarjeta, que es justo lo que se sirve sin
  `signatures`. `open_ticket` se declara como efecto lateral en su descripción y con las etiquetas `side-effect` y
  `requires-approval`. Skill por `metadata["mesh.skill"]`, obligatorio porque hay dos.
- Escenarios del TCK por prefijo de `messageId` (`Conformance`), solo con `MESH_A2A_CONFORMANCE_SCENARIOS=true` y
  `MESH_ENV` local o test.

### Contenedor

Binario estático sobre `scratch` (sin shell ni gestor de paquetes), uid 10001, raíz de solo lectura y `ops-agent
-healthcheck` como healthcheck. En `compose.yaml` el JWKS del aprobador es el de la consola
(`.local/keys/console-approver.jwks.json`, que trae la PR 7b): si falta, la pila no arranca y nunca cae a una clave de
test. Solo `compose.local.yaml` monta la **clave de test** de `make keys` (`.local/keys/approver-test.pem` y su JWKS).

**Marca de clave de test.** `ops` rechaza al arrancar un `MESH_APPROVAL_JWKS_FILE` marcado como de test salvo con
`MESH_ENV=local` o `test`. Hay dos marcas: una clave del JWKS con el miembro `"mesh_test_only": true` (lo escribe
`scripts/write-jwks.py --test-only`, como hace `make keys`, y lo lleva el vector de `contracts/fixtures/approval-signing/`),
y un nombre de fichero con el término `test` separado por `-`, `_` o `.` (`approver-test.jwks.json`). En un contenedor
el secreto se monta como `/run/secrets/approval_jwks` (desde la PR 7a, el mismo para `ops`, `comms` y el worker de
`diagnosis`), así que allí cuenta la marca de la clave; un `kid` no puede
llevar la marca porque es la huella RFC 7638.

**Testcontainers.** Los tests del almacén de Postgres levantan un Postgres desechable (`POSTGRES_IMAGE`, fijado por
digest) con Testcontainers. Para eso `scripts/test-go.sh test`, y solo ese modo, da al contenedor de Go el socket de
Docker, que equivale a root en el host, y la red del host; `lint`, `audit` y cualquier otra orden corren sin ninguno de
los dos. Es la misma confianza que se da al resto del código de test del repositorio (en CI, al runner efímero), y
`testcontainers-go` es una dependencia solo de tests que `govulncheck -test` también revisa.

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
  (`MESH_ENV=local`) y el de Postgres se prueba con Testcontainers.
- Vector de interoperabilidad de la aprobación: `scripts/gen-approval-vectors.py` acuña con PyJWT, como hará la consola,
  una aprobación de una propuesta de las fixtures con una clave solo de test (`contracts/fixtures/approval-signing/`);
  Go la verifica con el reloj del vector y rechaza las copias alteradas, y Python la vuelve a leer.
- Imagen de unos 22 MB; el contenedor usa unos 8 MiB de sus 64.
- TCK (`make conformance`): mismo resultado que `comms`, con el mismo falso positivo DM-SERIAL-001 sobre las claves de
  `mesh.usage` ([a2aproject/a2a-tck#275](https://github.com/a2aproject/a2a-tck/issues/275)). `make conformance` pasa
  cuando los requisitos fallidos de cada agente son exactamente los de `config/tck-expected-failures.json`: falla con un
  fallo nuevo y también cuando un fallo esperado deja de fallar (hay que quitarlo del fichero).
- `COMPOSE_PROJECT_NAME` (por defecto `a2a-mesh`) da nombre al proyecto de Compose y a la etiqueta de las imágenes, para
  que dos worktrees no reconstruyan ni tumben la pila del otro; los puertos del host siguen siendo los mismos.
