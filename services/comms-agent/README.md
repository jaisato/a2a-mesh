# comms-agent

Agente de comunicación al viajero: servidor A2A v1.0 (Spring Boot 4.1, Spring AI 2.0, spring-ai-a2a 0.4.0) que redacta
borradores de aviso en catalán, castellano e inglés con la etiqueta del art. 50 del Reglamento de IA y publica un aviso
solo con un token de aprobación humana ligado a su texto exacto (`publish_notice`, su único efecto lateral). Decisiones
y evidencia del servidor y de la firma en [ADR-0003](../../docs/adr/0003-servidor-a2a-java.md); las reglas de la
aprobación y del `jti` son las del agente de operaciones ([ADR-0006](../../docs/adr/0006-agente-de-operaciones-determinista.md)).

## Protocolo

- **JSON-RPC** en la URL pública (`POST /`, en Compose `http://comms-agent:8080`), métodos `SendMessage`, `GetTask` y
  `CancelTask`. Toda petición necesita `A2A-Version: 1.0` (o `1.0.x`); sin ella (0.3) o con otra versión la respuesta
  es `VersionNotSupportedError` (-32009). Sin streaming ni notificaciones push.
- **Agent Card** firmada en `/.well-known/agent-card.json` (también `/card`) y la JWKS pública en
  `/.well-known/jwks.json`. Declara `securitySchemes.oauth2` (`clientCredentials`) y exige Bearer RS256 de Keycloak con
  audiencia `comms-agent` y scope por skill (`a2a:draft_notice`, `a2a:publish_notice`), con aislamiento de tareas por
  `sub` ([ADR-0011](../../docs/adr/0011-oauth2-client-credentials-mtls-y-cifrado-temporal.md)).
- Salud para contenedores en `/actuator/health` (`/liveness`, `/readiness`); ningún otro endpoint de actuator.
- Tablón público de avisos publicados en `GET /public/notices` (fuera de A2A, ver abajo).
- Errores HTTP en RFC 9457 (`application/problem+json` con `type`, `title` y `status`, sin repetir la ruta) y cuerpos de
  más de 256 KiB rechazados con 413 antes de leerlos.

## Skill `draft_notice`

- **Entrada**: un único `DataPart` con un payload `draft-notice-input.v1`. `mesh.skill` en los metadatos del mensaje
  elige el skill: `draft_notice` (también si falta) o `publish_notice`; cualquier otro valor termina en
  `TASK_STATE_FAILED`.
- **Salida**: tarea `TASK_STATE_COMPLETED` con un artefacto por idioma pedido, en el orden de la petición; cada uno es un
  `DataPart` que valida contra `notice-draft.v1`, con id de artefacto igual al `notice_id` (`ntc-<acción>-<idioma>`,
  determinista) y estos metadatos:

  | Clave | Valor |
  |---|---|
  | `mesh.contract` | `notice-draft.v1` |
  | `mesh.path` | `llm` o `template` |
  | `mesh.fallback_reason` | solo en `template`: `budget`, `timeout`, `llm_error` o `invalid_output` |
  | `mesh.usage` | `usage.v1` de ese idioma (intentos fallidos incluidos) |

  Los metadatos de la **tarea** llevan `mesh.usage` con el total (`usage.v1`), también en las tareas fallidas (a cero).
- **Fallos**: entrada que no cumple el contrato, un diagnóstico de otra incidencia o un idioma sin configuración terminan
  en `TASK_STATE_FAILED` con el motivo en `status.message` (puntero JSON y palabra clave del esquema, nunca el valor
  recibido).
- **Reentregas**: un `messageId` repetido con la misma entrada (el workflow reintenta la delegación tras un corte) recibe
  los borradores de la primera entrega sin volver a pagar el LLM. Si la primera sigue en curso, la repetición la espera
  como mucho `MESH_A2A_REPEAT_TIMEOUT` (45 s, menos que los 60 s del cliente A2A del orquestador) y después falla con un
  mensaje claro; una primera entrega que falla, aunque sea con un `Error` de la JVM, libera a las que esperan.

### Cómo se redacta

1. El LLM recibe por idioma un prompt de sistema (`src/main/resources/notice/system-<idioma>.txt`) y un prompt de
   usuario con los hechos validados (líneas, causa, efecto, retraso) seguidos del texto de la alerta y del diagnóstico
   como **dato no confiable**: un solo valor JSON entre marcadores `<<<UNTRUSTED_DATA` / `UNTRUSTED_DATA>>>` en el que
   `<` y `>` van escapados, de modo que nada de dentro puede cerrar el bloque. Temperatura 0,2 y `max_tokens` acotado por
   `budget.remaining_tokens` cuando existe. Nunca se registran prompts ni respuestas.
2. Salida estructurada (`{title, body}`) y post-validación de cada borrador: se quitan etiquetas, imágenes y enlaces
   markdown, URL de cualquier esquema (`https:`, `mailto:`, `javascript:`, `data:`, `tel:`…), referencias `//host`,
   correos y dominios sueltos (`host.tld/…`), salvo URL absolutas de la lista permitida (vacía por defecto) con el mismo
   esquema, host y puerto exactos y la ruta igual o por debajo; título ≤ 120 y cuerpo ≤ 1200; debe nombrar cada línea por
   su id; se rechaza el texto con forma de instrucción («ignore previous…», «system prompt», «ignora las
   instrucciones…»; heurística de defensa en profundidad, no una garantía). La etiqueta del art. 50 la pone el código
   desde la configuración (`ai_disclosure.generated` siempre `true`) y el borrador final se valida contra
   `notice-draft.v1`.
3. **Plantilla determinista** (`template-<idioma>.properties`, solo con campos validados, nunca texto de la alerta)
   cuando el LLM falla, tarda más de `MESH_NOTICE_LLM_TIMEOUT` (20 s), devuelve dos veces una salida inválida o el
   presupuesto restante baja de `MESH_NOTICE_MIN_REMAINING_TOKENS` (1500). La tarea se completa igual y
   `generated_by.model` vale `template`.
4. **Consumo**: tokens de los metadatos de la respuesta del LLM y coste con la tabla `mesh.notice.prices` (USD por
   millón de tokens por modelo; 0 si el modelo no está).

## Skill `publish_notice`

El único efecto lateral del agente: publica en el tablón un aviso **exactamente** como lo aprobó una persona.

- **Entrada**: un único `DataPart` con `publish-notice-input.v1`: `action_id` (el `action_id` del borrador, `-` y su
  idioma), el aviso aprobado (`notice-draft.v1`, quizá editado) y `approval`, el JWS compacto que firmó la consola.
- **Verificación**, en este orden y con los mismos códigos que `ops` (la matriz de
  `contracts/fixtures/approval-signing/matrix.json` se prueba entera): forma compacta estricta (`approval_malformed`),
  `alg` ES256 (`approval_algorithm`), `kid` de la JWKS fijada en `MESH_APPROVAL_JWKS_FILE` (`approval_unknown_key`; se
  lee al arrancar, cada `kid` es la huella RFC 7638 de una clave P-256 de la curva, el `jku` se ignora y nada se
  descarga), firma (`approval_signature`), claims `approval-claims.v1` con el parser estricto (`approval_claims`),
  `exp`/`iat` con 60 s de margen y vida ≤ 900 s (`approval_expired`, `approval_not_yet_valid`, `approval_lifetime`),
  `aud` con `comms-agent` (`approval_audience`), rol `incident-approver` (`approval_role`) y `act` ligado a
  `publish_notice`, al `action_id`, a la incidencia del aviso y al SHA-256 JCS del aviso tal como llega
  (`approval_skill`, `approval_action`, `approval_incident`, `approval_payload`). Después, el `action_id` debe ser el del
  aviso más su idioma (`notice_action_mismatch`) y la política de borradores debe dejar el aviso **igual** y aceptarlo
  (`notice_policy`): no se sanea nada, se rechaza, así que lo publicado es lo que se firmó (también debe nombrar cada
  línea por su id). La etiqueta del art. 50 debe ser `generated: true` con **exactamente** el texto que `draft_notice`
  pone en el idioma del aviso; otro texto, aunque sea el de otro idioma, es `notice_policy`.
- **Una vez por `notice_id`**: el almacén publica en una sola transacción el aviso y el `jti`. El mismo `jti` con el
  mismo hash (una reentrega) o una segunda aprobación del mismo aviso reciben el primer `published-notice.v1`; el `jti`
  con otro payload es `approval_jti_reused` y otro payload con un `notice_id` ya publicado es `notice_conflict`.
- **Aprobación caducada tras usarse**: si la caducidad es el único fallo (firma, claims, vida, `aud`, rol y `act`
  válidos), el almacén se consulta **solo en lectura** por `jti` y hash: si ese `jti` ya publicó exactamente este aviso,
  la reentrega recibe el primer `published-notice.v1` sin escribir nada; si no, `approval_expired`
  ([ADR-0006](../../docs/adr/0006-agente-de-operaciones-determinista.md)).
- **Salida**: tarea `TASK_STATE_COMPLETED` con un artefacto `published-notice` (`published-notice.v1`, validado antes de
  salir: `notice_id`, `incident_id`, `language`, `published_at` RFC 3339 UTC y `channels`).
- **Fallos**: la aprobación o la política terminan en `TASK_STATE_REJECTED`; la entrada fuera de contrato
  (`input_invalid`, con puntero y palabra clave), un mensaje que no es un solo `DataPart` (`input_not_one_data_part`),
  el almacén caído (`notice_store_unavailable`, reintentar es seguro) o una salida fuera de contrato
  (`output_off_contract`) en `TASK_STATE_FAILED`. El código va en `metadata["mesh.reason"]` y en el texto de estado
  (`publish_notice rejected: <código>`), nunca el token ni el texto del aviso. Toda tarea lleva `mesh.usage` a cero
  (`model: rules`).
- **Historial**: el SDK no guarda el mensaje de la petición en el historial de una tarea nueva, y el almacén de tareas
  (`RedactingTaskStore`) guarda cualquier mensaje que lleve un `approval` como su resumen (SHA-256 y tamaño de la
  entrada y SHA-256 del token), como `ops`: ninguna tarea guarda un token.

## Tablón público

`GET /public/notices?limit=N` devuelve los últimos avisos publicados, del más reciente al más antiguo:
`{"notices": [{"notice_id", "incident_id", "language", "title", "body", "lines", "channels", "ai_disclosure":
{"generated", "text"}, "published_at"}]}` y nada más (ni token, ni `jti`, ni hashes, ni `action_id`). No es A2A, así que
no pide `A2A-Version`; es de solo lectura (otro método recibe 405) y `limit` va de 1 a 100 (20 si falta): cualquier otro
valor, repetido incluido, es un 400 en RFC 9457.

## Almacén de avisos

Con `MESH_NOTICE_DATABASE_URL` (`jdbc:postgresql://postgres:5432/mesh_comms`, base del rol `mesh_comms`) los avisos
viven en Postgres; el agente crea al arrancar:

```sql
CREATE TABLE IF NOT EXISTS published_notices (
  notice_id text PRIMARY KEY, incident_id text NOT NULL, action_id text NOT NULL, language text NOT NULL,
  title text NOT NULL, body text NOT NULL, lines jsonb NOT NULL, channels jsonb NOT NULL,
  ai_disclosure text NOT NULL, payload_sha256 text NOT NULL, published_at timestamptz NOT NULL);
CREATE INDEX IF NOT EXISTS published_notices_newest ON published_notices (published_at DESC, notice_id DESC);
CREATE TABLE IF NOT EXISTS used_jti (
  jti text PRIMARY KEY, notice_id text NOT NULL REFERENCES published_notices (notice_id),
  payload_sha256 text NOT NULL);
CREATE TABLE IF NOT EXISTS drafted_messages (
  message_id text NOT NULL, input_sha256 text NOT NULL, drafts_json text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (message_id, input_sha256));
```

Cada publicación es una transacción READ COMMITTED con los dos `INSERT ... ON CONFLICT DO NOTHING`: una entrega
concurrente del mismo aviso espera a que la primera confirme y lee sus filas, y un rechazo deshace lo insertado. Sin URL
el almacén vive en memoria y se pierde al reiniciar, así que el arranque lo rechaza salvo con `MESH_ENV=local` o
`test`. La autoconfiguración de `DataSource` de Boot está desactivada (el almacén abre su propio pool) y ni la URL ni la
contraseña se registran.

## Configuración

| Variable | Por defecto | Uso |
|---|---|---|
| `MESH_AGENT_PUBLIC_URL` | `http://localhost:8080` | URL de la interfaz JSON-RPC y base del `jku` |
| `MESH_AGENT_SIGNING_KEY_PATH` | (obligatoria) | clave EC P-256 PEM PKCS#8 que firma la tarjeta |
| `MESH_AGENT_PORT` | `8080` | puerto HTTP |
| `MESH_LLM_PROVIDER` | `openai` (`fake` en Compose) | `openai` (endpoint compatible) o `fake` |
| `MESH_LLM_BASE_URL`, `MESH_LLM_API_KEY`, `MESH_LLM_MODEL` | — | inferagate o el endpoint compatible con OpenAI de Gemini |
| `MESH_LLM_FAKE_MODE` | `ok` | `ok`, `invalid` o `slow` para ensayar los caminos de respaldo |
| `MESH_NOTICE_LLM_TIMEOUT` | `20s` | tiempo máximo por llamada al LLM |
| `MESH_NOTICE_MIN_REMAINING_TOKENS` | `1500` | suelo del presupuesto por debajo del cual se usa la plantilla |
| `MESH_ENV` | `production` | `local` o `test` permiten el LLM doble, los escenarios del TCK, el almacén en memoria y una JWKS de prueba; cualquier otro valor los rechaza al arrancar |
| `MESH_APPROVAL_JWKS_FILE` | (obligatoria) | JWKS fijada de los aprobadores; una clave `mesh_test_only` o un nombre con `test` solo con `MESH_ENV=local` o `test` |
| `MESH_NOTICE_DATABASE_URL` | — (en memoria) | URL JDBC de Postgres del almacén de avisos |
| `MESH_NOTICE_DATABASE_USER`, `MESH_NOTICE_DATABASE_PASSWORD` | — | credenciales de esa base (nunca se registran) |
| `MESH_A2A_REPEAT_TIMEOUT` | `45s` | espera máxima de un `messageId` repetido a su primera entrega |
| `MESH_A2A_MAX_REQUEST_BYTES` | `262144` | tamaño máximo del cuerpo de una petición |
| `MESH_A2A_CONFORMANCE_SCENARIOS` | `false` | escenarios del TCK por prefijo `tck-*` (solo `compose.conformance.yaml`) |

Las etiquetas del art. 50 por idioma, los reintentos, el límite de tokens de salida, la temperatura, la lista de URL
permitidas y los precios viven en `application.yaml` (`mesh.notice.*`). Un idioma sin etiqueta no se admite.

## Firma de la tarjeta

Al arrancar se construye la tarjeta, se serializa como JSON proto3 del mensaje `AgentCard` v1.0, se canonicaliza con JCS
(RFC 8785) sin `signatures` y sin valores vacíos, y se firma con ES256 (RFC 7515, carga separada). La cabecera protegida
es `{alg: ES256, typ: JOSE, kid, jku}`, el `kid` es la huella RFC 7638 de la clave pública y la JWKS solo publica la
parte pública. Los vectores de `contracts/fixtures/agent-card-signing/` prueban que Java y el SDK de Python firman y
verifican los mismos bytes en ambos sentidos.

## Cómo ejecutarlo

```bash
make keys      # .local/keys/comms-agent.pem (0600, nunca se imprime ni se sobrescribe)
make up        # construye la imagen y levanta el stack (127.0.0.1:18301 en local)
make check     # verifica la tarjeta con a2a-sdk y hace una ida y vuelta de draft_notice con el LLM doble
make conformance  # TCK de A2A nivel MUST dentro de la red de Compose (recrea comms con los escenarios del TCK)
make down
```

Tests, Spotless y JaCoCo (líneas y ramas ≥ 85 %): `scripts/test-java.sh clean verify` (lo ejecuta `make ci`). Solo los
objetivos que ejecutan tests (`test`, `package`, `verify`, `install`) reciben el socket de Docker, la red del host y
`POSTGRES_IMAGE` fijada por digest: los tests del almacén levantan un Postgres desechable con Testcontainers.

La imagen (`Dockerfile`, contexto en la raíz del repositorio) compila con la imagen de Maven de `docker/versions.env` y
corre sobre `eclipse-temurin:25.0.4.1_1-jre-noble` fijada por digest, como uid 10001, con el sistema de ficheros raíz
de solo lectura (solo escribe en `/tmp`), `HEALTHCHECK` sobre el probe de liveness y heap al 60 % del límite del
contenedor. En local corre con tu uid (`compose.local.yaml`) para leer la clave `0600` montada como secreto; en
producción (`compose.prod.yaml`), `scripts/prepare-prod-secrets.sh` fija el propietario `10001:10001` en
`MESH_SECRETS_DIR`. Dependabot no lee imágenes pasadas por `ARG`: los digests de `docker/versions.env` se suben a mano
con `docker buildx imagetools inspect <imagen>:<tag>` (la línea `Digest:`).
