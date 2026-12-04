# Política y modelo de seguridad — a2a-mesh

Este documento describe la arquitectura de seguridad de `a2a-mesh`, sus fronteras de confianza, el modelo de amenazas
STRIDE, la gestión de claves y la matriz de ataques cubierta por tests automatizados en Python, Java, Go y pruebas en
vivo (`make security-check`). Las decisiones de diseño asociadas están en
[ADR-0006](docs/adr/0006-agente-de-operaciones-determinista.md),
[ADR-0007](docs/adr/0007-revision-humana-en-el-workflow.md),
[ADR-0009](docs/adr/0009-consola-hitl-oidc-sesiones-y-auditoria.md) y
[ADR-0011](docs/adr/0011-oauth2-client-credentials-mtls-y-cifrado-temporal.md).

## 1. Principio rector: modelo de dos credenciales

Ningún efecto lateral del sistema (`publish_notice` en `comms-agent` u `open_ticket` en `ops-agent`) puede ejecutarse
con una sola credencial. Ambos agentes y el validador del `Update` de Temporal exigen de forma independiente:

1. **Credencial de servicio (OAuth2 `client_credentials`, RS256 de Keycloak):** autentica qué servicio realiza la llamada
   A2A (`sub`, `azp`/`client_id`), restringe el destino mediante audiencia exacta (`aud`) y limita la operación al scope
   de la skill concreta (`a2a:publish_notice`, `a2a:open_ticket`, etc.).
2. **Credencial de aprobación humana (JWS ES256 de la consola HITL):** emitida exclusivamente por `console` tras login
   OIDC + PKCE del operador con rol `incident-approver`, ligada al `incident_id`, `action_id`, `skill`, `aud`,
   `payload_sha256` (RFC 8785 JCS sobre los bytes recibidos), vida máxima de 900 s y `jti` de un solo payload.

Un compromiso de `diagnosis-worker` permite solicitar borradores o propuestas de solo lectura, pero **no** publicar un
aviso ni abrir un ticket sin un token ES256 firmado por la clave privada que solo posee `console`. A la inversa, robar
un token de aprobación humano no basta para invocar directamente a `comms-agent` ni `ops-agent` sin un token OAuth2 de
servicio con la audiencia y el scope de la skill.

## 2. Fronteras de confianza

```mermaid
flowchart LR
    browser["Navegador operador / viajero"] -- "OIDC Auth Code + PKCE S256" --> kc["Keycloak 26.8.2<br/>(realm mesh)"]
    browser -- "Cookie opaca SHA-256 + CSRF + CSP<br/>(o GET /avisos público)" --> console["console (FastAPI)<br/>clave privada ES256"]
    console -- "OAuth2 RS256<br/>aud=diagnosis-agent<br/>a2a:diagnose_incident / a2a:review_incident" --> diag["diagnosis-agent<br/>(Python)"]
    intake["mesh-intake<br/>(perfil siblings)"] -. "OAuth2 RS256<br/>aud=diagnosis-agent<br/>a2a:diagnose_incident" .-> diag
    diag -- "AES-256-GCM PayloadCodec" --> temporal["Temporal + Postgres"]
    temporal -- "AES-256-GCM PayloadCodec" --> worker["diagnosis-worker<br/>(Python)"]
    worker -- "OAuth2 RS256 + JWS ES256<br/>aud=comms-agent" --> comms["comms-agent<br/>(Java)"]
    worker -- "OAuth2 RS256 + JWS ES256<br/>aud=ops-agent" --> ops["ops-agent<br/>(Go)"]
    worker -- "MCP 2026-07-28<br/>solo lectura" --> tools["mesh-tools<br/>(Python)"]
    tools -. "OAuth2 RS256 metrics:read<br/>(o token estático local)" .-> p4["pregunta-dades (P4)"]
```

- **Frontera navegador ↔ `console` / `keycloak`:** OIDC Authorization Code + PKCE S256 obligatorio (flujo implícito y
  *direct access grants* desactivados), sesiones opacas en `mesh_console` almacenadas solo como SHA-256, rotación en
  login, caducidad inactiva y absoluta, token CSRF sincronizador en cada `POST`, CSP estricta (`frame-ancestors 'none'`,
  sin scripts ni estilos en línea), RBAC denegado por defecto (`incident-approver`, `incident-viewer`) y auditoría
  encadenada con triggers de inmutabilidad en Postgres.
- **Frontera servicio ↔ agente A2A:** JSON-RPC 2.0 sobre HTTP con `A2A-Version: 1.0` obligatoria, límite de cuerpo de
  256 KiB en los tres agentes (`diagnosis`, `comms` y `ops`), verificación OAuth2 Bearer RS256 contra el JWKS del realm
  de Keycloak (claves RSA ≥ 2048 bits), validación de audiencia y scope por método/skill en frontera y en profundidad en
  el ejecutor, aislamiento de tareas por dueño (`sub`) y respuestas RFC 9457 (`application/problem+json` +
  `WWW-Authenticate`) con códigos fijos sin eco de cabeceras ni tokens.
- **Frontera descubrimiento de agentes (`AgentCard`):** toda tarjeta se firma al arrancar con ES256 sobre RFC 8785 (JCS)
  incluyendo `securitySchemes` y `securityRequirements`. El registro fija cada `kid` (huella RFC 7638) en `trust.json`
  y nunca sigue el `jku` de la cabecera.
- **Frontera orquestador ↔ Temporal:** `AesGcmPayloadCodec` cifra cada `Payload` con AES-256-GCM antes de salir hacia
  Temporal y lo descifra en el cliente/worker. Un volcado de la base de Temporal o un acceso a su UI no expone texto de
  incidencias, prompts ni tokens de aprobación en claro.
- **Frontera hermanos (`compose.siblings.yaml`):** red puente dedicada (`10.217.61.0/29`) con IPs fijas y
  `siblings-relay` con lista blanca por origen y puerto destino ([ADR-0008](docs/adr/0008-adaptadores-a-hermanos-tras-puertos.md)).
- **Frontera telemetría:** lista blanca estricta de atributos/eventos/métricas en Python, Java y Go más
  `transform/redact` en el colector ([ADR-0010](docs/adr/0010-observabilidad-otel-y-privacidad.md)); prompts,
  respuestas, textos de incidencia, tokens Bearer y tokens de aprobación nunca llegan a trazas ni métricas.

## 3. Matriz de clientes, audiencias y scopes OAuth2 (Keycloak `realm-mesh.json`)

Todos los clientes de servicio son confidenciales (`publicClient: false`, `serviceAccountsEnabled: true`,
`standardFlowEnabled: false`, `implicitFlowEnabled: false`, `directAccessGrantsEnabled: false`,
`fullScopeAllowed: false`, `defaultClientScopes: []`, `access.token.signed.response.alg: RS256`,
`use.refresh.tokens: false`) e incluyen `oidc-sub-mapper` para emitir el `sub` de la cuenta de servicio sin arrastrar
scopes extra. Cada scope opcional de agente añade únicamente la audiencia destino mediante `oidc-audience-mapper`.

| Cliente Keycloak | Flujo permitido | Audiencia(s) emitida(s) | Scopes permitidos | Uso |
|---|---|---|---|---|
| `console` | Authorization Code + PKCE S256 | `console` | `openid`, `profile`, `email`, `roles` | Login humano de operadores (`approver`, `viewer`) |
| `diagnosis-worker` | `client_credentials` | `comms-agent`, `ops-agent` | `a2a:draft_notice`, `a2a:publish_notice`, `a2a:propose_ticket`, `a2a:open_ticket` | Delegación A2A desde actividades Temporal (pide un único scope por llamada) |
| `console-service` | `client_credentials` | `diagnosis-agent` | `a2a:diagnose_incident`, `a2a:review_incident` | Creación de incidencias, listado/consulta transversal y envío de revisiones desde `console` |
| `mesh-intake` | `client_credentials` | `diagnosis-agent` | `a2a:diagnose_incident` | Envío de incidencias desde `rodalies-pulse`; solo puede leer sus propias tareas |
| `mesh-tools` | `client_credentials` | *(P4)* | `metrics:read` | Lectura de métricas en `pregunta-dades` (P4) con `MESH_P4_TOKEN_SOURCE=keycloak` |

Rutas públicas (sin Bearer): `GET /.well-known/agent-card.json`, `GET /.well-known/jwks.json`, `GET /healthz`
(`diagnosis-agent`, `ops-agent`, `console`), `GET /actuator/health` (`comms-agent`), `GET /public/notices`
(`comms-agent`) y `GET /avisos` (`console`). Toda ruta no pública —en particular `POST /`— exige Bearer salvo cuando
`MESH_AUTH_DISABLED=true` se habilita explícitamente en `MESH_ENV=local|test` (usado únicamente en `make conformance` y
tests unitarios).

## 4. Modelo de amenazas STRIDE

| Categoría | Amenaza concreta | Mitigación implementada | Evidencia / verificación |
|---|---|---|---|
| **Spoofing** | Suplantar un agente o un servicio llamante (`alg: none`, HS256, clave RSA falsa, tarjeta falsificada). | Verificación RS256 fijada contra JWKS de Keycloak (`iss`, `aud`, `exp`, `iat`, `nbf`, `sub`); Agent Cards ES256 con `kid` fijado en `trust.json`; login OIDC + PKCE en `console`. | `test_security_oauth2.py`, `BearerTokenVerifierTest.java`, `bearer_test.go`, `test_agent_card_signing.py`, `check-security.py` |
| **Tampering** | Alterar un aviso o propuesta tras la aprobación humana; modificar payloads en Temporal o registros de auditoría en Postgres. | JWS ES256 ligado a `canonical_sha256` (RFC 8785) sobre los bytes recibidos + `jti` de un solo payload; AES-256-GCM autenticado (`key_id` en AAD) en Temporal; cadena SHA-256 + triggers inmutables en `audit_events`. | `contracts/fixtures/approval-signing/matrix.json` (42 casos × 3 lenguajes), `test_temporal_codec.py`, `make audit-chain-verify` |
| **Repudiation** | Negar quién aprobó, editó o rechazó una acción, o con qué contenido exacto. | Identidad OIDC verificada (`sub` + roles) en `console`, eventos `review_shown` / `decision_submitted` / `decision_rejected` en `audit_events` encadenado y registro de `approver` y `approval_jti_sha256` en `incident-report.v2`. | `tests/unit/console/test_audit.py`, `check-console.py` |
| **Information Disclosure** | Fuga de prompts, texto de incidencias, tokens Bearer o tokens de aprobación en trazas, errores HTTP, logs, historial A2A o BD de Temporal. | Lista blanca estricta OTel + `transform/redact`; errores RFC 9457 y JSON-RPC con códigos fijos sin eco; `RedactingTaskStore` (`comms`) y digests en historial (`ops`); `AesGcmPayloadCodec` en Temporal; secrets 0600 nunca impresos y `unset` en `docker/keycloak/entrypoint.sh`. | `test_telemetry_privacy.py`, `CommsTelemetryPrivacyTest.java`, `telemetry_test.go`, `test_temporal_codec.py`, `check-traces.py`, `check-security.py`, `gitleaks` |
| **Denial of Service** | Inundación de refrescos JWKS con `kid` aleatorios; cuerpos JSON gigantes; bucles infinitos del LLM o exceso de incidencias en `mesh-intake`. | Rate-limit de 5 s para refrescos por `kid` desconocido en Python, Java y Go; tope de 256 KiB en frontera HTTP y 128 KiB / 32 niveles en parser de contratos; presupuesto por tarea (`MESH_TASK_TOKEN_BUDGET`); tope `MESH_INTAKE_MAX_PER_HOUR` y 32 conexiones en `siblings-relay`. | `test_security_oauth2.py`, `BearerTokenVerifierTest.java`, `bearer_test.go`, `test_contracts_parser.py` |
| **Elevation of Privilege** | Usar token de `draft_notice` para `publish_notice`, de `propose_ticket` para `open_ticket`, de `mesh-intake` para aprobar o leer tareas ajenas, o saltar la revisión mediante inyección de prompt. | Scopes independientes por skill en Keycloak y en los tres servidores; aislamiento por `sub` en almacenes de tareas; `policies.yaml` fuera del LLM (`requires_approval`); doble credencial obligatoria en efectos laterales; fail-closed si falta configuración de seguridad en producción. | `test_diagnosis_server.py`, `BearerAuthMatrixTest.java`, `auth_test.go`, `test_task_state.py`, `check-security.py`, `test_workflow_properties.py` |

## 5. Custodia y rotación de claves

| Material criptográfico | Ubicación / origen | Quién tiene acceso | Rotación |
|---|---|---|---|
| Claves ES256 de Agent Card (`comms`, `diagnosis`, `ops`) | `.local/keys/<agente>.pem` (`0600`) | Solo el agente dueño; `diagnosis-worker` y `mesh-intake` reciben `trust.json` (solo huellas públicas) | Borrar `.pem` y ejecutar `make keys down up` |
| Clave privada ES256 de aprobaciones | `.local/keys/console-approver.pem` (`0600`) | **Solo `console`**; `diagnosis-worker`, `comms` y `ops` montan solo `console-approver.jwks.json` | Generar nueva clave, publicar ambas en el JWKS durante la ventana de transición (≤ 15 min) y retirar la antigua |
| Secretos de cliente OAuth2 (5 clientes) y contraseñas Postgres | `.env.local` (`0600`, generado por `make bootstrap`, nunca impreso) | Cada servicio recibe solo sus propias variables; `docker/keycloak/entrypoint.sh` hace `unset` antes de `exec` | Regenerar valor en `.env.local`, ejecutar `make keycloak-users` (sincroniza clientes en volúmenes existentes) y recrear el cliente afectado |
| Clave AES-256-GCM de Temporal | `MESH_TEMPORAL_CODEC_KEY` (64 hex = 32 bytes) + `MESH_TEMPORAL_CODEC_KEY_ID` (defecto `k1`) | Solo `diagnosis-agent` y `diagnosis-worker` | Mover el par anterior `k1:<hex>` a `MESH_TEMPORAL_CODEC_LEGACY_KEYS`, fijar nueva clave con `MESH_TEMPORAL_CODEC_KEY_ID=k2`, desplegar; retirar `k1` una vez superada la retención de 72 h del namespace |

**Fallo cerrado en producción:** con `MESH_ENV` sin definir o distinto de `local`/`test`, arrancan en error:
- `MESH_AUTH_DISABLED=true` en `diagnosis-agent`, `comms-agent` u `ops-agent`;
- ausencia de `MESH_AUTH_ISSUER` o `MESH_AUTH_JWKS_URL` en cualquiera de los tres agentes;
- ausencia de `MESH_OIDC_TOKEN_URL` / `MESH_OAUTH_CLIENT_SECRET` en `diagnosis-worker` o `mesh-intake`, o de
  `MESH_CONSOLE_SERVICE_CLIENT_SECRET` en `console`;
- ausencia de `MESH_TEMPORAL_CODEC_KEY` en `diagnosis-agent` o `diagnosis-worker`;
- cualquier JWKS de aprobador con `mesh_test_only: true` o nombre `*test*`.

## 6. Matriz de ataques y cobertura de tests

| # | Vector de ataque | Resultado exigido | Tests unitarios / integración |
|---|---|---|---|
| 1 | Petición A2A `POST /` sin cabecera `Authorization` | `401` RFC 9457 + `WWW-Authenticate: Bearer` | `test_diagnosis_server.py`, `BearerAuthMatrixTest.java`, `auth_test.go`, `check-security.py` |
| 2 | Esquema distinto de `Bearer` o JWT mal formado | `401` (`invalid_scheme` / `token_malformed`) | `test_security_oauth2.py`, `BearerTokenVerifierTest.java`, `bearer_test.go` |
| 3 | Token `alg: none` o algoritmo simétrico (`HS256`) | `401` (`disallowed_algorithm`) | `test_security_oauth2.py`, `BearerTokenVerifierTest.java`, `bearer_test.go`, `check-security.py` |
| 4 | Token RS256 firmado por clave desconocida o manipulado | `401` (`unknown_kid` / `invalid_token`) | `test_security_oauth2.py`, `BearerTokenVerifierTest.java`, `bearer_test.go`, `check-security.py` |
| 5 | Token real con `iss` incorrecto o `aud` de otro agente | `401` (`invalid_issuer` / `invalid_audience`) | `test_security_oauth2.py`, `BearerTokenVerifierTest.java`, `bearer_test.go`, `check-security.py` |
| 6 | Token caducado (`exp`), futuro (`nbf`) o sin `sub` | `401` (`token_expired` / `token_not_yet_valid` / `missing_subject`) | `test_security_oauth2.py`, `BearerTokenVerifierTest.java`, `bearer_test.go` |
| 7 | `a2a:draft_notice` intentando `publish_notice` (`comms`) | `403` (`insufficient_scope`, `WWW-Authenticate` con `insufficient_scope`) | `BearerAuthMatrixTest.java`, `check-security.py` |
| 8 | `a2a:propose_ticket` intentando `open_ticket` (`ops`) | `403` (`insufficient_scope`) | `auth_test.go`, `check-security.py` |
| 9 | `a2a:diagnose_incident` intentando enviar una revisión (`diagnosis`) | `403` (`insufficient_scope`) | `test_diagnosis_server.py`, `check-security.py` |
| 10 | Cliente Keycloak solicitando un scope fuera de su lista opcional | Keycloak `400 invalid_scope` | `test_keycloak_realm.py`, `check-security.py` |
| 11 | Lectura de tarea A2A propiedad de otro `sub` (sin rol de revisión) | `TaskNotFoundError` (`-32001`) / denegado | `test_task_state.py`, `test_diagnosis_server.py`, `BearerAuthMatrixTest.java`, `tasks_test.go`, `auth_test.go`, `check-security.py` |
| 12 | Ráfaga de `kid` desconocidos (JWKS DoS) | Como máximo 1 refresco por ventana de 5 s | `test_security_oauth2.py`, `BearerTokenVerifierTest.java`, `bearer_test.go` |
| 13 | Aprobación humana alterada, caducada, `jti` reusado, sin rol o clave de test | `TASK_STATE_REJECTED` / rechazo en validador Update | `contracts/fixtures/approval-signing/matrix.json`, `test_workflow_hitl.py`, `test_workflow_properties.py` |
| 14 | Tarjeta de agente sin firmar, alterada o con `kid` no fijado | Rechazada por registro y verificadores | `test_agent_card_signing.py`, `AgentCardInteropTest.java`, `card_test.go` |
| 15 | Payload de Temporal alterado, truncado, clave incorrecta o sin cifrar | Error en `AesGcmPayloadCodec.decode` (fallo cerrado) | `test_temporal_codec.py`, `test_check_security.py`, `check-security.py` |
| 16 | Inyección de prompt pidiendo abrir tickets o saltar aprobación | Herramienta desconocida bloqueada; política descarta acciones fuera de regla; sin efecto sin aprobación | `evals/scenarios/injection-r2n-airport.json`, `test_workflow_properties.py` |
| 17 | Arranque de producción con `MESH_AUTH_DISABLED=true` o sin secreto/clave | Excepción / código de salida distinto de 0 al arrancar | `test_diagnosis_server.py`, `test_diagnosis_worker.py`, `test_intake.py`, `test_temporal_codec.py`, `BearerAuthMatrixTest.java`, `main_test.go` |

## 7. Limitaciones conocidas y trabajo futuro

- **mTLS entre servicios:** en esta fase el transporte interno dentro de la red de Compose usa HTTP con autenticación
  OAuth2 RS256 y cifrado de payloads en Temporal; el cifrado de transporte mutuo (mTLS con SPIFFE/SPIRE o proxy de
  malla) queda documentado como capa de infraestructura futura en
  [ADR-0011](docs/adr/0011-oauth2-client-credentials-mtls-y-cifrado-temporal.md).
- **Frontend gRPC de Temporal:** corre sin autorizador propio (`TEMPORAL_ALLOW_NO_AUTH: "true"`) y solo se expone en la
  red interna de Compose (y en `127.0.0.1:18090` en `compose.local.yaml`); la confidencialidad e integridad de los
  payloads en reposo y tránsito descansan en `AesGcmPayloadCodec`.
- **`mesh-tools`:** permanece accesible solo en la red interna de Compose, restringido a herramientas de solo lectura y
  protegido por lista blanca de `Host` (`MESH_TOOLS_ALLOWED_HOSTS`).
- **Deduplicación compartida por `incident_id` en `diagnosis-agent`:** los clientes con `a2a:diagnose_incident`
  (`mesh-intake` y `console-service`) comparten espacio de nombres de `workflow_id` derivado del `incident_id`
  ([ADR-0005](docs/adr/0005-ejecucion-durable-en-temporal.md)). Enviar el mismo `incident_id` adjunta la nueva tarea A2A
  como seguidora del workflow ya en curso para evitar diagnósticos y efectos duplicados; el aislamiento de tareas por
  `sub` impide leer tareas ajenas, pero ambos servicios son clientes internos confiables dentro del mismo despliegue.
- **Exposición pública y secretos de producción:** preparados en la PR 15 (`#17`): `compose.prod.yaml` (cero puertos
  en el host, `cloudflared`), `infra/terraform/` (Cloudflare Tunnel + Access sobre `mesh.jasato.com` y
  `auth.mesh.jasato.com`), `scripts/prepare-prod-secrets.sh` y [`docs/runbook.md`](docs/runbook.md) (verificados en
  local con `make prod-smoke`, pendientes de aprovisionamiento por el propietario).

## 8. Reporte de vulnerabilidades

Ante cualquier hallazgo de seguridad, repórtalo de forma privada con un
[aviso de seguridad de GitHub](https://github.com/jaisato/a2a-mesh/security/advisories/new), sin incluir claves, tokens
reales ni ficheros `.env.local` en issues o comentarios de PR.
