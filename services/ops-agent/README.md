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
| `MESH_APPROVAL_JWKS_FILE` | JWKS fijado de los aprobadores; cada `kid` es la huella RFC 7638 de su clave; nunca se descarga nada |
| `MESH_TICKET_DATABASE_URL` | Postgres del almacén de tickets; vacío usa memoria (solo `local` y `test`) |
| `MESH_A2A_CONFORMANCE_SCENARIOS` | `true` añade los escenarios del TCK (solo `local` y `test`) |

Hasta la PR 7 el aprobador es una **clave de test**: `make keys` crea `.local/keys/approver-test.pem` y su JWKS público
`.local/keys/approver-test.jwks.json`, que Compose monta como `MESH_APPROVAL_JWKS_FILE`. La PR 7 lo sustituye por la clave
de la consola.

## Desarrollo

No hay Go en el host: todo corre en la imagen fijada por digest de `docker/versions.env`.

```sh
scripts/test-go.sh lint            # gofmt y go vet
scripts/test-go.sh test            # go test -race con cobertura (mínimo 85 %); arranca Postgres con Testcontainers
scripts/test-go.sh audit           # govulncheck
make contracts-sync                # copia contracts/*.schema.json a internal/contracts/schemas/
make keys up check conformance down
```

`scripts/test-go.sh` da al contenedor el socket de Docker y la red del host para que Testcontainers levante un Postgres
desechable (`POSTGRES_IMAGE`). `make check` verifica la tarjeta servida con `a2a-sdk`, comprueba que una petición sin
`A2A-Version` recibe `-32009`, pide una propuesta, la aprueba con la clave de test, abre el ticket dos veces (mismo
`ticket_id`) y envía una propuesta alterada tras la aprobación (rechazada con `approval_payload`).

`contracts/fixtures/agent-card-signing/go-signed-card.json` es la tarjeta de `ops-agent` firmada aquí con la clave de test;
Python y Java la verifican en sus suites. Tras cambiar la tarjeta se regenera con

```sh
scripts/test-go.sh sh -c 'MESH_VECTORS_WRITE=true go test -run TestGoSignedVector ./internal/card/'
```

## Paquetes

| Paquete | Qué hace |
|---|---|
| `cmd/ops-agent` | configuración, arranque, parada ordenada y `-healthcheck` |
| `internal/server` | puerta HTTP (versión, tope, problem+json, mensajes de error fijos), skills y escenarios del TCK |
| `internal/tickets` | reglas de `propose_ticket` (`policy.json`) y `Port`: memoria, Postgres y el esqueleto de `legacy-to-ai` |
| `internal/approval` | verificación del token de aprobación |
| `internal/card` | tarjeta y su firma con `a2acrypto` |
| `internal/jose` | claves P-256, huellas RFC 7638 y JWKS fijados |
| `internal/contracts` | validación y hash canónico de los contratos compartidos |
| `internal/approvaltest` | acuña aprobaciones con claves desechables, solo para tests |
