# ADR-0011: OAuth2 client credentials por skill, estrategia mTLS y cifrado de payloads en Temporal

- Estado: Aceptada (PR 9 del plan, `feat/security`)
- Fecha: 2026-11-21

## Contexto

Tras completar `comms-agent` (PR 4), `diagnosis-agent` (PR 5), la ejecución durable en Temporal (PR 6), la revisión
humana HITL y la consola con Keycloak OIDC (PR 7a/7b) y `ops-agent` en Go (PR 8), el sistema ya exigía un token de
aprobación humano ES256 ligado al payload exacto antes de ejecutar cualquier efecto lateral. Sin embargo, quedaban tres
brechas de seguridad abiertas de forma explícita hasta la PR 9:

1. **Llamadas servicio-a-servicio sin identidad ni scopes:** cualquier contenedor en la red de Compose podía invocar
   `POST /` en `diagnosis-agent`, `comms-agent` u `ops-agent`, sin distinguir si el llamante era `diagnosis-worker`,
   `console`, `mesh-intake` o un proceso comprometido, ni separar skills de solo lectura de skills con efectos laterales.
2. **Almacenes de tareas sin aislamiento real:** `comms-agent` corría con `a2a.authorization.required=false` y
   `ops-agent` asignaba todas las tareas al dueño `anonymous`, impidiendo aislar tareas por llamante.
3. **Payloads de Temporal en claro:** los argumentos y resultados de workflows y actividades —incluyendo texto de
   incidencias, borradores y tokens de aprobación ES256 mientras dura la revisión— se almacenaban serializados en JSON
   en las tablas `temporal` de Postgres y eran legibles desde la UI de Temporal.

Además, la solución debía cubrir Python, Java y Go **sin añadir nuevas dependencias de terceros** a `pyproject.toml`,
`services/comms-agent/pom.xml` ni `services/ops-agent/go.mod`.

## Decisión

1. **OAuth2 `client_credentials` con scopes opcionales por skill y audiencia dedicada en Keycloak 26.**
   - `docker/keycloak/realm-mesh.json` declara 7 scopes opcionales (`a2a:draft_notice`, `a2a:publish_notice` con
     audiencia `comms-agent`; `a2a:propose_ticket`, `a2a:open_ticket` con audiencia `ops-agent`;
     `a2a:diagnose_incident`, `a2a:review_incident` con audiencia `diagnosis-agent`; y `metrics:read` para P4) y 4
     clientes confidenciales (`diagnosis-worker`, `console-service`, `mesh-intake`, `mesh-tools`).
   - Cada cliente de servicio desactiva todos los flujos de usuario (`standardFlowEnabled: false`,
     `implicitFlowEnabled: false`, `directAccessGrantsEnabled: false`), fija `fullScopeAllowed: false`,
     `defaultClientScopes: []`, firma `RS256` sin *refresh tokens* y añade un `oidc-sub-mapper` explícito para que
     Keycloak 26 emita siempre el claim `sub` de la cuenta de servicio. El realm declara
     `CreateDefaultClientScopes: "true"` para conservar los scopes base (`basic`, `profile`, `email`) usados por el
     login OIDC de `console`.
   - `docker/keycloak/entrypoint.sh` valida (`^[A-Za-z0-9._-]+$`), sustituye en tmpfs y ejecuta `unset` de los 5 secretos
     de cliente antes de lanzar `kc.sh`; `scripts/bootstrap.sh` los genera en `.env.local` (`0600`) y
     `scripts/keycloak-users.sh` los sincroniza por entrada estándar (nunca por `argv`) en volúmenes reutilizados.

2. **Verificación Bearer fail-closed en los tres lenguajes sin dependencias nuevas.**
   - **Python** (`a2a_mesh.security.oauth2` con `PyJWT`, `cryptography` y `httpx`): `ClientCredentialsTokenSource` con
     caché por scope, margen de refresco de 30 s y `asyncio.Lock` por scope (también implementa el protocolo
     `TokenSource` de P4 para `MESH_P4_TOKEN_SOURCE=keycloak`); `BearerTokenVerifier` para `diagnosis-agent`.
   - **Java** (`com.jasato.mesh.comms.security` con `nimbus-jose-jwt`): `BearerTokenVerifier` usando `JWTParser.parse`
     (rechaza `PlainJWT`/`alg:none` como `disallowed_algorithm`) + `RSASSAVerifier`, `BearerAuthFilter` ordenado tras
     `RequestSizeFilter` y `CallerTaskAuthorizationProvider`.
   - **Go** (`services/ops-agent/internal/auth` con stdlib `crypto/rsa`, `crypto/sha256`, `net/http`): verificador RS256
     con JWKS en caché y puerta en `internal/server/server.go`.
   - Invariantes comunes en los tres lenguajes: algoritmo fijado a `RS256`, `kid` obligatorio, JWKS en caché 5 min con
     refresco limitado a 1 cada 5 s ante `kid` desconocido (mitigación de DoS contra Keycloak), comprobación exacta de
     `iss`, `aud`, `exp`, `iat`, `nbf` (margen 30 s), `sub` no vacío y scope requerido por método/skill. Errores en
     RFC 9457 (`application/problem+json`) con `WWW-Authenticate` y códigos fijos sin eco.
   - Todas las `AgentCard` declaran `securitySchemes.oauth2` (`clientCredentials`) y `securityRequirements` antes de
     firmarse con ES256.
   - `MESH_AUTH_DISABLED=true` se rechaza al arrancar fuera de `MESH_ENV=local|test` y solo se usa en
     `compose.conformance.yaml` (para que el TCK oficial de A2A corra sin Bearer) y en tests unitarios.

3. **Aislamiento real de tareas A2A por `sub` del llamante.**
   - `comms-agent` activa `a2a.authorization.required=true` y delega en `CallerTaskAuthorizationProvider` (denegación por
     defecto cuando la autenticación está activa).
   - `ops-agent` almacena el `sub` autenticado como propietario de cada tarea en `taskStore` y devuelve tarea no
     encontrada cuando otro `sub` solicita `GetTask`/`CancelTask` o filtra `ListTasks`.
   - `diagnosis-agent` puebla `ServerCallContext.user` con `caller.subject`: un cliente que solo tiene
     `a2a:diagnose_incident` (`mesh-intake`) únicamente puede leer sus propias tareas, mientras que `console-service`
     con `a2a:review_incident` conserva visibilidad transversal para la bandeja HITL.

4. **Cifrado de payloads de Temporal en cliente con AES-256-GCM (`AesGcmPayloadCodec`).**
   - `a2a_mesh.security.temporal_codec` implementa un `temporalio.converter.PayloadCodec` sobre `AESGCM` de
     `cryptography`: nonce aleatorio de 12 bytes por payload, metadatos `encoding=binary/encrypted` y
     `encryption-key-id=<id>` enlazado como AAD.
   - Soporta rotación sin interrupción mediante `MESH_TEMPORAL_CODEC_KEY`, `MESH_TEMPORAL_CODEC_KEY_ID` (defecto `k1`) y
     `MESH_TEMPORAL_CODEC_LEGACY_KEYS` (`id:hex,...`), y falla cerrado ante payloads sin cifrar, manipulados, truncados
     o con `key_id` desconocido.
   - Obligatorio fuera de `MESH_ENV=local|test`; en `compose.yaml` se cablea a `diagnosis-agent` y `diagnosis-worker`
     vía `x-diagnosis-env`, preservando la compatibilidad con los 17 tests de replay histórico sin cifrado previo.

5. **mTLS diferido a capa de infraestructura/malla.**
   - No se implementa una PKI artesanal ni rotación manual de certificados X.509 dentro del código de Python, Java y
     Go. La identidad y autorización por skill quedan garantizadas en la capa de aplicación mediante OAuth2 RS256 de vida
     corta, y la confidencialidad/integridad de los datos de workflow en Temporal mediante `AesGcmPayloadCodec`.
   - Cuando el despliegue requiera autenticación mutua a nivel de transporte (mTLS), se superpondrá en la capa de
     infraestructura (proxy sidecar / malla con SPIFFE/SPIRE o túnel TLS) sin modificar contratos A2A ni clientes.

## Alternativas

- **Implementar mTLS directamente en Python, Java y Go con certificados locales firmados por una CA propia.** Descartada:
  duplica gestión de truststores (PEM vs PKCS#12/JKS), añade complejidad operativa de rotación en tres runtimes y no
  sustituye la autorización fina por skill (`a2a:draft_notice` vs `a2a:publish_notice`), que OAuth2 ya resuelve de forma
  estándar y compatible con `AgentCard.securitySchemes`.
- **Usar tokens compartidos estáticos (`X-Api-Key`) entre servicios.** Descartada: no ofrece expiración automática,
  audiencia por agente, scopes por skill ni rotación por JWKS, y obliga a distribuir el mismo secreto a emisor y receptor.
- **Usar cifrado transparente en disco (TDE) en Postgres en lugar de `PayloadCodec`.** Descartada: no protege frente a
  lectura desde la UI de Temporal, el servidor Temporal ni consultas con credenciales de base de datos; el cifrado en
  cliente con `PayloadCodec` mantiene las claves exclusivamente en `diagnosis-agent` y `diagnosis-worker`.
- **Añadir librerías externas de verificación JWT en Go (`lestrrat-go/jwx` o `golang-jwt`).** Descartada: verificar
  RS256 contra un JWKS de Keycloak con la biblioteca estándar de Go (`crypto/rsa`, `crypto/sha256`, `encoding/json`)
  ocupa ~250 líneas auditables, evita nuevas dependencias y facilita el cumplimiento de la ventana de dos semanas y
  `govulncheck`.

## Consecuencias

- Todo script del host que invoque a los agentes contra `make up` (`check-comms.py`, `check-ops.py`,
  `check-diagnosis.py`, `approve-test.py`, `check-traces.py`, `check-console.py`, `check-siblings.py`) obtiene tokens
  reales de Keycloak desde `.env.local` con el scope mínimo necesario.
- `make security-check` (`scripts/check-security.py`, conectado en `.github/workflows/integration.yml`) verifica en vivo
  la matriz negativa completa en los tres lenguajes (ausencia de token, tokens forjados, audiencia cruzada, scope
  insuficiente, aislamiento de tareas, mínimo privilegio en Keycloak y cifrado en el historial de Temporal).
- El arranque de `comms-agent`, `ops-agent`, `diagnosis-agent` y `diagnosis-worker` en Compose depende ahora de
  `keycloak` sano (`service_healthy`), centralizando la emisión y verificación de identidades en un único realm.
- `make conformance` sigue corriendo el TCK oficial de A2A contra `comms-agent` y `ops-agent` desactivando OAuth2
  únicamente durante ese objetivo mediante `compose.conformance.yaml` y recreando ambos contenedores al terminar.
