# ops-agent

Agente A2A 1.0 de operaciones de a2a-mesh, en Go 1.27 con `a2a-go` v2.8.0: propone tickets de soporte para incidencias
de Rodalies y los abre tras una aprobación humana. Es determinista (sin LLM) y el responsable del primer efecto lateral de
la malla. Las decisiones están en [ADR-0006](../../docs/adr/0006-agente-de-operaciones-determinista.md).

## Skills

La skill se elige con `metadata["mesh.skill"]` del mensaje, que debe llevar **una sola parte de datos**.

| Skill | Entrada | Salida | Efecto |
|---|---|---|---|
| `propose_ticket` | `propose-ticket-input.v1` | un artefacto `ticket-proposal.v1` | ninguno |
| `open_ticket` | `open-ticket-input.v1`: `action_id`, la propuesta exacta aprobada y el token de aprobación (JWS ES256) | un artefacto `ticket-ref.v1` | abre el ticket, idempotente por `dedupe_key` |

Todas las tareas terminan al momento y llevan `mesh.usage` (`usage.v1`, `model: "rules"`, cero tokens). Una entrada que
no cumple su contrato termina en `TASK_STATE_FAILED` con puntero y palabra clave; una aprobación inválida, en
`TASK_STATE_REJECTED` con un código fijo en `metadata["mesh.reason"]` (tabla en el ADR). Nada de la entrada vuelve en
los errores.

## Configuración

| Variable | Valor |
|---|---|
| `OPS_AGENT_ADDR` | dirección de escucha; `127.0.0.1:18302` por defecto, `:8080` en la imagen |
| `MESH_ENV` | sin definir es producción; `local` o `test` permiten el almacén en memoria y los escenarios del TCK |
| `MESH_AGENT_PUBLIC_URL` | URL de la interfaz JSON-RPC que anuncia la tarjeta (`http://ops-agent:8080`) |
| `MESH_AGENT_SIGNING_KEY_PATH` | clave EC P-256 PKCS#8 que firma la tarjeta (`make keys`) |
| `MESH_APPROVAL_JWKS_FILE` | JWKS fijado de los aprobadores; cada `kid` es la huella RFC 7638 de su clave; nunca se descarga nada. Si está marcado como de test (una clave con `"mesh_test_only": true` o el término `test` en el nombre del fichero), solo se acepta con `MESH_ENV=local` o `test` |
| `MESH_TICKET_DATABASE_URL` | Postgres del almacén de tickets; vacío usa memoria (solo `local` y `test`) |
| `MESH_TICKET_PORT` | `internal` (por defecto: el almacén propio) o `legacy-to-ai` (los tickets se abren en P2; el almacén solo guarda la regla del `jti`) |
| `MESH_LEGACY_URL` | con `legacy-to-ai`: URL base de P2 (`http://host.docker.internal:18081` en el perfil `siblings`) |
| `MESH_LEGACY_TENANT_ID` | con `legacy-to-ai`: UUID del tenant de P2 en el que se abren los tickets |
| `MESH_LEGACY_TOKEN_FILE` | con `legacy-to-ai`: fichero con `SUPPORT_TICKETS_SERVICE_TOKEN` de P2 (32 caracteres o más); se lee al arrancar y nunca se registra |
| `MESH_A2A_CONFORMANCE_SCENARIOS` | `true` añade los escenarios del TCK (solo `local` y `test`) |
| `MESH_A2A_MAX_TASKS` | tope de tareas A2A guardadas (1000 por defecto); al crear una se descartan antes las terminales más antiguas |
| `MESH_A2A_TASK_TTL` | vida de una tarea terminal (duración de Go, `1h` por defecto) |

`compose.yaml` monta como `MESH_APPROVAL_JWKS_FILE` el JWKS de la consola (`.local/keys/console-approver.jwks.json`):
sin él la pila no arranca. En local, `compose.local.yaml` monta `.local/keys/approver-local.jwks.json` (clave de la
consola + clave de test marcada `mesh_test_only`, rechazada fuera de `MESH_ENV=local|test`).

El historial de las tareas guarda la entrada solo como `input_sha256`/`input_bytes` y el token como `approval_sha256`,
y el servidor exige Bearer OAuth2 RS256 de Keycloak (`aud: ops-agent`, scopes `a2a:propose_ticket` / `a2a:open_ticket`)
aislando las tareas por `sub` del llamante ([ADR-0011](../../docs/adr/0011-oauth2-client-credentials-mtls-y-cifrado-temporal.md)).

## Desarrollo

No hay Go en el host: todo corre en la imagen fijada por digest de `docker/versions.env`.

```sh
scripts/test-go.sh lint            # gofmt y go vet
scripts/test-go.sh test            # go test -race con cobertura (mínimo 85 %); el único modo con acceso a Docker
scripts/test-go.sh audit           # govulncheck
make contracts-sync                # copia contracts/*.schema.json a internal/contracts/schemas/
make keys up check conformance down
```

Solo `scripts/test-go.sh test` da al contenedor el socket de Docker y la red del host, para que Testcontainers levante un
Postgres desechable (`POSTGRES_IMAGE`); el resto de órdenes corre sin ellos. `make check` verifica la tarjeta servida con `a2a-sdk`, comprueba que una petición sin
`A2A-Version` recibe `-32009`, pide una propuesta, la aprueba con la clave de test, abre el ticket dos veces (mismo
`ticket_id`) y envía una propuesta alterada tras la aprobación (rechazada con `approval_payload`).

`contracts/fixtures/agent-card-signing/go-signed-card.json` es la tarjeta de `ops-agent` firmada aquí con la clave de test;
Python y Java la verifican en sus suites. Tras cambiar la tarjeta se regenera con

```sh
scripts/test-go.sh sh -c 'MESH_VECTORS_WRITE=true go test -run TestGoSignedVector ./internal/card/'
```

`contracts/fixtures/approval-signing/vectors.json` es una aprobación acuñada en Python con PyJWT (como hará la consola)
con una clave solo de test; `internal/approval` la verifica con el reloj del vector. Se regenera con
`uv run --frozen python scripts/gen-approval-vectors.py`.

## Paquetes

| Paquete | Qué hace |
|---|---|
| `cmd/ops-agent` | configuración, arranque, parada ordenada y `-healthcheck` |
| `internal/server` | puerta HTTP (versión, tope, problem+json, mensajes de error fijos), skills y escenarios del TCK |
| `internal/tickets` | reglas de `propose_ticket` (`policy.json`) y `Port`: memoria, Postgres y el adaptador de `legacy-to-ai` (`legacy.go`, con tests de contrato contra un doble de P2) |
| `internal/approval` | verificación del token de aprobación |
| `internal/card` | tarjeta y su firma con `a2acrypto` |
| `internal/jose` | claves P-256, huellas RFC 7638 y JWKS fijados |
| `internal/contracts` | validación y hash canónico de los contratos compartidos |
| `internal/approvaltest` | acuña aprobaciones con claves desechables, solo para tests |
