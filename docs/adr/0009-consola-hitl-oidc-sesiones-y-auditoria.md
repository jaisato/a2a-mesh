# ADR-0009: Consola HITL con OIDC + PKCE, custodia de la clave de aprobación y auditoría encadenada

- Estado: Aceptada
- Fecha: 2026-11-21

## Contexto

La PR 7a ([ADR-0007](0007-revision-humana-en-el-workflow.md)) introdujo la puerta humana en `IncidentResponseWorkflow` y
la verificación de tokens de aprobación ES256 en el validador del Update, en `comms-agent` (`publish_notice`) y en
`ops-agent` (`open_ticket`), firmando en local con la clave **de test** de `scripts/approve-test.py`. La PR 7b cierra la
fase 2 entregando la consola real de operadores (`a2a_mesh.console`), el proveedor OIDC (Keycloak 26.8.2 en modo
producción), el tablón público de avisos (`/avisos`) y un registro de auditoría inmutable con cadena de hashes.

## Decisión

### 1. Keycloak en modo producción y doble canal (navegador vs. red interna)

Keycloak corre en modo producción (`start --optimized --import-realm`, nunca `start-dev`) sobre su propia base de datos
Postgres (`keycloak`, rol propio sin privilegios) a partir de una imagen mínima (`docker/keycloak/Dockerfile`) que
ejecuta `kc.sh build --db=postgres --health-enabled=true` en tiempo de construcción para poder operar en ejecución con
raíz de solo lectura (`read_only: true`), sin capacidades y `tmpfs` dedicados para `/opt/keycloak/data/import` y
`/opt/keycloak/data/tmp`.

El fichero `docker/keycloak/realm-mesh.json` se versiona **sin usuarios ni secretos**: define el realm `mesh`, los roles
`incident-approver` e `incident-viewer`, protección frente a fuerza bruta, tiempos de vida acotados (access token 5 min,
sesión SSO 30 min inactiva / 8 h absoluta) y el cliente confidencial `console` (Authorization Code + **PKCE S256
obligatorio**, sin flujo implícito ni *direct access grants*). Al arrancar, `docker/keycloak/entrypoint.sh` valida e
inyecta en `tmpfs` únicamente `KEYCLOAK_CONSOLE_CLIENT_SECRET` y `MESH_CONSOLE_PUBLIC_URL`. En local, `make
keycloak-users` aprovisiona `approver` y `viewer` mediante `kcadm.sh` (con `--config /tmp/...`) guardando contraseñas
aleatorias en `.env.local` (modo 0600, nunca impresas).

Para el enrutado en Compose se separan explícitamente dos URLs:

- **Emisor visible por el navegador (`KC_HOSTNAME` / `MESH_OIDC_ISSUER`)**: `http://127.0.0.1:${MESH_KEYCLOAK_PORT:-18089}`
  en local (`https://...` obligatorio en producción). Se usa para las redirecciones del navegador (`/auth`, `/logout`) y es
  el valor exacto contra el que la consola verifica el claim `iss` del ID token y del access token.
- **Canal trasero interno (`MESH_OIDC_INTERNAL_URL`)**: `http://keycloak:8080/realms/mesh` en la red interna de Compose,
  con `KC_HOSTNAME_BACKCHANNEL_DYNAMIC=true`. La consola intercambia el código de autorización (`/token`) y descarga el
  JWKS (`/certs`) directamente por la red interna sin salir al host, pero sigue exigiendo `iss == MESH_OIDC_ISSUER`.

### 2. OIDC + PKCE, sesiones en Postgres, CSRF y autorización por defecto denegada

La consola utiliza `authlib` (`AsyncOAuth2Client` y `create_s256_code_challenge`) para la construcción de la URL de
autorización con PKCE S256 y el intercambio del código, y `PyJWT` para verificar la firma de ambos tokens contra el JWKS
de Keycloak con algoritmo fijado (`RS256`, rechazando `none` y cualquier algoritmo simétrico `HS*`), validando `iss`,
`aud`, `exp`, `iat`, `nonce` y la correspondencia de `sub` y cliente (`azp`/`aud`). Los roles se leen siempre del access
token verificado (`realm_access.roles`).

El estado de los flujos OIDC pendientes (`console_oidc_flows`) y las sesiones activas (`console_sessions`) viven en la
base de datos `mesh_console`. El navegador solo recibe una cookie opaca (`mesh_session`: `HttpOnly`, `SameSite=Lax`,
`Secure` cuando `MESH_CONSOLE_PUBLIC_URL` es HTTPS) cuyo valor en base de datos es únicamente su **SHA-256**: una fuga de
lectura de la base de datos no permite secuestrar sesiones vivas. Cada login rota la sesión previa y genera un nuevo
token CSRF sincronizador comprobado en tiempo constante en cada `POST` (`csrf_token` o cabecera `X-CSRF-Token`). El
cierre de sesión (`POST /auth/logout`, protegido por CSRF) borra la sesión en Postgres y redirige al *RP-initiated
logout* de Keycloak.

La autorización es **denegada por defecto**: `incident-viewer` solo puede leer (`/incidents`, detalle, SSE, `/audit`),
`incident-approver` puede crear incidencias de demostración y decidir revisiones, y cualquier otro usuario autenticado sin
ninguno de ambos roles recibe `403 Forbidden`.

### 3. Custodia de la clave de aprobación y reconstrucción en servidor

La clave privada ES256 de aprobación (`.local/keys/console-approver.pem`) se monta **exclusivamente** en el contenedor
`console` (`/run/secrets/console_approval_signing_key`). Ningún agente ni el worker de Temporal tienen acceso a ella; la
consola publica su mitad pública en `/.well-known/jwks.json` (sin marca `mesh_test_only`), y `make keys` escribe dos
ficheros JWKS fijados por huella RFC 7638:

- `.local/keys/console-approver.jwks.json` (montado en `compose.yaml` como `approval_jwks`): contiene únicamente la clave
  real de la consola. Producción solo confía en este fichero.
- `.local/keys/approver-local.jwks.json` (montado en `compose.local.yaml` como `approval_jwks`): combina la clave real de
  la consola y la clave de test marcada `"mesh_test_only": true`. Así funcionan a la vez `make check` y `make
  check-console` en local, mientras Python (`approver_jwks`), Go (`jose.TestOnly`) y Java (`PinnedKeys`) rechazan ese
  fichero fuera de `MESH_ENV=local|test`.

**Por qué firma la consola y verifican el workflow y los agentes:** separar quien autentica al humano (consola) de quien
orquesta (Temporal) y de quien ejecuta efectos (`comms`, `ops`) impide que un compromiso del orquestador o de un LLM
pueda fabricar aprobaciones. Al recibir una decisión, la consola nunca confía en campos ocultos de payload ni hashes:
vuelve a consultar el `review-request.v1` a `diagnosis-agent` (`GetTask`), normaliza las ediciones permitidas (título y
cuerpo de avisos; prioridad, título y descripción de tickets — patrón de `agentmesh.approvals`), valida el payload final
contra el contrato, recalcula su SHA-256 JCS y acuña un JWS ES256 de vida corta (`iss: "mesh-console"`, `sub` de
Keycloak, `exp <= 600 s`, `jti` UUIDv4). El validador del Update y el agente destino vuelven a verificar la firma y el
hash antes de tocar ningún efecto.

### 4. Interfaz HTMX/SSE, CSP estricta y tablón público `/avisos`

La interfaz usa FastAPI + Jinja2 (autoescape global, sin `| safe`) + HTMX 2.0.11 servido en local desde el paquete
(`static/htmx.min.js`, sin CDN). Las incidencias se listan mediante A2A `ListTasks` sobre `diagnosis-agent` (con filtro
por estado y paginación por cursor) y el detalle mantiene una línea temporal viva mediante Server-Sent Events
(`/incidents/{task_id}/events` sondeando `GetTask`) que refresca el fragmento HTMX `/incidents/{task_id}/panel`. Toda
respuesta lleva `Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self';
object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'`, `Referrer-Policy: no-referrer` y
`X-Content-Type-Options: nosniff`; no hay ningún `<script>`, `<style>` ni atributo `style=` en línea.

`/avisos` es público (sin login), lee `GET /public/notices` de `comms-agent`, escapa todo el texto en HTML, no renderiza
enlaces dentro de los avisos y muestra de forma visible el aviso de transparencia del art. 50 del Reglamento de IA.

### 5. Auditoría encadenada y migraciones SQL mínimas

`audit_events` en `mesh_console` sigue el diseño de `ai-act-as-code`: secuencia contigua `seq >= 1`, registro canónico
RFC 8785 (`canonical_json`), hash con separador de dominio (`a2a-mesh/console-audit/v1\n`) encadenado desde `GENESIS`, y
triggers en Postgres que serializan las inserciones con `pg_advisory_xact_lock`, validan secuencia/enlace/hash en
`BEFORE INSERT` y prohíben `UPDATE`, `DELETE` y `TRUNCATE` (`audit_events_immutable`). Nunca se guardan tokens JWS ni
`jti` en claro (solo `payload_sha256` y `approval_jti_sha256`). `make audit-chain-verify` (`mesh-audit-verify`) recalcula
toda la cadena y falla ante cualquier alteración de columnas, enlaces, huecos o registros no canónicos.

Se elige un ejecutor de migraciones SQL versionadas e idempotentes (`a2a_mesh.console.migrations`, tabla
`schema_migrations` con bloqueo consultivo en Postgres) frente a Alembic porque la consola posee únicamente tres tablas
pequeñas y los triggers de inmutabilidad: evita añadir otra dependencia y mantiene el arranque autocontenido tanto en
Postgres como en SQLite para los tests unitarios rápidos.

## Consecuencias

- La pila en Compose añade dos contenedores endurecidos (`keycloak` y `console`) y dos roles/bases Postgres
  (`keycloak`, `mesh_console`), todos inicializados idempotentemente por `postgres-init`.
- En local, los puertos publicados de la consola y Keycloak se parametrizan (`MESH_CONSOLE_PORT:-18087`,
  `MESH_KEYCLOAK_PORT:-18089`) para evitar colisiones con otros proyectos en el mismo host.
- Los tokens de servicio entre agentes (la segunda credencial de Keycloak) quedan para la PR 9; hasta entonces la consola
  y los agentes validan el token humano de aprobación sin autenticación de servicio en A2A.
