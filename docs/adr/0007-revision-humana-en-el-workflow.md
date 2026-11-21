# ADR-0007: Revisión humana dentro del workflow: Update con validador, escalado sin autoaprobación

- Estado: Aceptada
- Fecha: 2026-11-21

## Contexto

El invariante del plan es que ningún efecto lateral ocurre sin un token de aprobación humana ligado al payload exacto
([ADR-0006](0006-agente-de-operaciones-determinista.md)). Hasta la PR 6 el workflow de `diagnosis`
([ADR-0005](0005-ejecucion-durable-en-temporal.md)) terminaba con borradores y una propuesta de ticket pendientes: nadie
los revisaba ni los ejecutaba. La PR 7 del plan se parte en dos:

- **PR 7a** (esta): la puerta humana dentro del workflow y las dos skills con efectos detrás de ella, `publish_notice` en
  `comms` y `open_ticket` en `ops`, con aprobaciones firmadas por la clave de aprobador **de test** de `make keys`.
- **PR 7b**: la consola con login de Keycloak que firma aprobaciones reales y el tablón público que lee
  `GET /public/notices` de `comms`.

## Decisión

### 1. Un Update con validador, no una señal

Tras los borradores, el workflow delega `propose_ticket` en `ops` (mismo cliente A2A y misma delegación reanudable que
`draft_notice`), publica sus tareas en `TASK_STATE_INPUT_REQUIRED` con un artefacto `review-request.v1` y espera el Update
`review(review-submission.v1)`. Una señal no puede rechazar nada: todo lo que llega entra en el historial. El **validador**
de un Update corre antes de aceptarlo, así que una entrega inválida no deja rastro (los tests lo comprueban buscando eventos
`WorkflowExecutionUpdateAccepted`) y el cliente recibe el motivo. El validador y el manejador ejecutan la misma función pura,
`a2a_mesh.diagnosis.review.check_submission`; el manejador solo anota las decisiones aceptadas y el bucle del workflow
ejecuta los efectos.

Cada payload es una acción: `publish_notice` por cada idioma de un aviso (`<action_id del borrador>-<idioma>`, porque un
`jti` liga un solo payload) y `open_ticket` por cada propuesta (su propio `action_id`, que `ops` exige igual al de la
propuesta). Cada acción lleva el agente que la ejecutaría, que es la `aud` que debe nombrar la aprobación. Las decisiones
pueden llegar por partes: lo aprobado se ejecuta en cuanto se acepta y el resto sigue esperando; repetir exactamente una
decisión ya aceptada no es un error y no añade nada; decidirla de otra forma se rechaza (`action_decided`).

### 2. Una sola verificación de la aprobación, con las reglas de `ops`

`a2a_mesh.security.approvals` aplica las reglas de `internal/approval` de Go con los mismos códigos y en el mismo orden:
ES256 y nada más, clave fijada cuyo `kid` es su huella RFC 7638 (`jku` y cualquier URL de clave se ignoran, no hay red),
base64url estricto, claims `approval-claims.v1` leídos con el parser estricto, margen de 60 s, vida máxima de 900 s, `aud`
= agente destino, rol `incident-approver`, y `act.skill`, `act.action_id`, `act.incident_id` y `act.payload_sha256` (JCS del
payload final) iguales a los de la acción. El JWKS del aprobador (`MESH_APPROVAL_JWKS_FILE`, obligatorio en el worker; una
clave marcada `mesh_test_only` o un fichero con `test` en el nombre solo arrancan con `MESH_ENV=local|test`) lo lee la
actividad que abre la revisión y queda en el historial: el validador verifica de forma determinista contra la clave fijada
al abrir, también al rejugar. `cryptography` pasa por el sandbox de Temporal porque importa su backend de OpenSSL de forma
perezosa y el sandbox no puede reimportarlo; la verificación es determinista igualmente. Una aprobación aceptada debe tener
aún `min_approval_seconds` (120 s, `policies.yaml`) antes de su `exp` (`approval_expiring`), para llegar válida al agente.

La cabecera protegida se lee igual en los tres lenguajes: un objeto JSON leído con el parser estricto (sin miembros
duplicados), con nombres exactos (RFC 7515: `CRIT` y `ALG` son miembros desconocidos, no `crit` ni `alg`), sin `crit`, y
`alg` y `kid` como cadenas o ausentes (`null` cuenta como ausente; otro tipo es `approval_malformed`). Java verifica la
firma con `SHA256withECDSAinP1363Format` del JDK (R || S de 64 bytes) y usa Nimbus solo para leer el JWK y calcular la
huella; Go con `crypto/ecdsa` y Python con `cryptography`.

`contracts/fixtures/approval-signing/matrix.json` (42 casos firmados para `open_ticket` y `publish_notice`, cada código de rechazo al menos una vez,
los bordes de la cabecera y del base64url sin CR/LF, y si la caducidad es el único fallo) lo comprueban Python, Go y Java con el mismo resultado esperado; `go-approval.json` es una
aprobación acuñada en Go que verifican Python y Java, y `vectors.json` (PR 8) la acuñada con PyJWT. Un mismo `jti` para dos
acciones de la misma revisión se rechaza en el validador (`approval_jti_reused`); entre ejecuciones lo garantizan los
almacenes de `comms` y `ops`.

### 3. Edición

`edit` lleva `edited_payload`; el esquema de `review-submission.v1` ya exige que sea un borrador o una propuesta válidos, y
el validador comprueba además que es del tipo de la acción (`edit_invalid`) y que conserva su identidad (`edit_identity`:
`notice_id`, `incident_id`, `action_id`, idioma, `ai_disclosure` y `generated_by` de un aviso, así que una edición no
puede quitar la etiqueta del art. 50 del Reglamento de IA; `proposal_id`, `incident_id` y `action_id` de una propuesta).
El hash que debe firmar la aprobación es el JCS del payload editado tal cual, y eso es lo que se envía. La opción más
simple que es correcta para los avisos: el aviso editado va a `publish_notice` de `comms`, que vuelve a aplicar su
`DraftPolicy` y **rechaza** (no corrige) un texto que no la cumple, porque publicar algo distinto de lo aprobado rompería
el invariante; además exige que `ai_disclosure.text` sea exactamente el de su paquete de idioma. Una propuesta editada que cambie la categoría sin recalcular la `dedupe_key` la rechaza `ops` (la recalcula).

### 4. Plazos: recordar, escalar, cancelar; nunca autoaprobar

Temporizadores duraderos (`workflow.wait_condition` con timeout, deterministas) desde que se abre la revisión, por la
gravedad GTFS-RT de la incidencia. Son valores **elegidos por nosotros** en `policies.yaml`, no una norma de Renfe:

| Gravedad | Recordatorio | Escalado | Cancelación |
|---|---|---|---|
| `SEVERE` | 5 min | 15 min | 60 min |
| `WARNING` y `UNKNOWN_SEVERITY` | 15 min | 45 min | 180 min |
| `INFO` | 30 min | 120 min | 480 min |

Al recordar y al escalar se vuelve a publicar la tarea en `input-required` con la etapa (`reminded`, `escalated`) en el
artefacto y en el mensaje de estado. Al vencer el último plazo (`deadline`), el validador rechaza toda entrega nueva con
`review_stale` contra `workflow.now()` —aunque haya efectos previos todavía en curso— mientras las decisiones ya aceptadas
antes del plazo terminan de ejecutarse; todo lo que nadie decidió se cancela (`decision: none`, `status: expired`) y la
ejecución termina con desenlace `expired`. **Nunca se aprueba por omisión**: la aprobación humana es
la única autoridad sobre un efecto, una aprobación desatendida sería indistinguible de una forjada, y cuando el plazo vence
la incidencia ya ha seguido su curso, así que no publicar ni abrir nada es el estado seguro. Los plazos se pueden acortar a
segundos con `MESH_REVIEW_TIMERS_SECONDS` (solo `local` y `test`) para `make hitl-expiry-check`.

### 5. Efectos y dos credenciales

Cada aprobación o edición aceptada se ejecuta con una delegación reanudable (`messageId` `msg-<workflow>-<skill>-<acción>`,
latido con el id de la tarea remota, `GetTask` antes de reenviar) que pasa por `PolicyEngine.authorize_delegation`: el
motor de políticas se niega en código a delegar una skill con efectos sin token, diga lo que diga el fichero, y además exige
al cargarlo que toda skill con efectos tenga `requires_approval`. El registro tiene que seguir resolviendo la skill al agente
para el que se aprobó; si no, el token no se envía. El agente destino lo vuelve a verificar todo y, si un reintento llega
con el token ya caducado, devuelve el primer resultado cuando ese `jti` ya ejecutó exactamente ese payload (búsqueda de
solo lectura, [ADR-0006](0006-agente-de-operaciones-determinista.md)). Si el agente lo rechaza como `approval_expired`
(no llegó a ejecutarse), la acción vuelve a estar pendiente y un humano puede aprobarla otra vez. El diseño pide **dos
credenciales** por efecto: el token de aprobación (desde esta PR) y un token de servicio de Keycloak con `aud` = agente y
scope = skill, que llega con la PR 9; hasta entonces solo viaja la aprobación.

### 6. Versionado, informe y frontera A2A

La revisión tiene un id por ejecución (`rev-<hash del workflow>-<sha256(run id)[:12]>`), así que una ejecución fallida que
se vuelve a arrancar con el mismo id de workflow abre otra revisión. El camino nuevo va tras
`workflow.patched("hitl-review")`: los 10 historiales grabados en la PR 6 quedan congelados (son
ejecuciones anteriores a la revisión y deben seguir rejugándose) y se añaden 6 de la revisión (todo aprobado, una edición,
todo rechazado, en dos partes, caducada y una entrega obsoleta). El informe pasa a `incident-report.v2` (el v1 cambia enums,
así que no bastaban campos opcionales): cada efecto con su decisión, el `sub` del aprobador, el SHA-256 del `jti` (nunca el
token) y el resultado; el v1 sigue para las ejecuciones antiguas. En la frontera A2A, `DiagnosisRequestHandler` atiende un
`SendMessage` a una tarea en `input-required`, o con un dato con forma de entrega (`review_id`) a cualquier tarea que siga
una ejecución, antes de la maquinaria de tareas del SDK: decide el validador, también mientras la tarea está en `working`
aplicando una entrega anterior, y una tarea terminada responde `review_closed`. Aceptado, devuelve la tarea; rechazado,
falla con `InvalidParams` y el código fijo como mensaje, sin eco; nunca se da por hecha una entrega que el Update no tomó. Así un rechazo no estropea la tarea activa del SDK y la
entrega, que lleva tokens, nunca llega al historial de la tarea.

## Consecuencias

- Ningún efecto sin aprobación queda probado en tres niveles: matriz del validador en el workflow (cada código), tests de
  propiedad con Hypothesis (entregas aleatorias contra el workflow con agentes dobles que registran cada llamada) y `make
  check` contra los agentes reales.
- Los tokens de aprobación viajan por el historial de Temporal (entrada del Update y de la actividad del efecto): quien lea
  el historial los ve. Lo aceptamos por ahora porque son de vida corta (≤ 900 s), ligados a un payload y de un solo uso, y el
  frontend de Temporal solo es accesible en la red de Compose y en loopback local; el endurecimiento previsto para la PR 9
  es un `PayloadCodec` que cifre los payloads del historial.
- Rotar la clave del aprobador exige reiniciar el worker (lee `MESH_APPROVAL_JWKS_FILE` al arrancar): las revisiones nuevas
  fijan la clave nueva y las abiertas conservan la que fijaron al abrirse; `comms` y `ops` vuelven a verificar cada token
  contra su propio fichero fijado.
- El ejecutor en proceso (LangGraph) sigue siendo la referencia de la parte previa a la revisión (los tests comparan estado,
  libro y pasos hasta ahí); la revisión solo existe en el workflow.
- La consola y el tablón público son la PR 7b; mientras tanto `scripts/approve-test.py` hace de aprobador con la clave de test.
