# comms-agent

Agente de comunicación al viajero: servidor A2A v1.0 (Spring Boot 4.1, Spring AI 2.0, spring-ai-a2a 0.4.0) que redacta
borradores de aviso en catalán, castellano e inglés con la etiqueta del art. 50 del Reglamento de IA. Solo redacta:
publicar un aviso exige aprobación humana y llega en una PR posterior. Decisiones y evidencia del servidor y de la firma
en [ADR-0003](../../docs/adr/0003-servidor-a2a-java.md).

## Protocolo

- **JSON-RPC** en la URL pública (`POST /`, en Compose `http://comms-agent:8080`), métodos `SendMessage`, `GetTask` y
  `CancelTask`. Toda petición necesita `A2A-Version: 1.0` (o `1.0.x`); sin ella (0.3) o con otra versión la respuesta
  es `VersionNotSupportedError` (-32009). Sin streaming ni notificaciones push.
- **Agent Card** firmada en `/.well-known/agent-card.json` (también `/card`) y la JWKS pública en
  `/.well-known/jwks.json`. Aún sin `securitySchemes`: OAuth2 llega con la PR 9.
- Salud para contenedores en `/actuator/health` (`/liveness`, `/readiness`); ningún otro endpoint de actuator.
- Errores HTTP en RFC 9457 (`application/problem+json` con `type`, `title` y `status`, sin repetir la ruta) y cuerpos de
  más de 256 KiB rechazados con 413 antes de leerlos.

## Skill `draft_notice`

- **Entrada**: un único `DataPart` con un payload `draft-notice-input.v1`. Si el mensaje lleva `mesh.skill` en sus
  metadatos, debe valer `draft_notice` (es el único skill); si falta, se asume.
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
- **Fallos**: entrada que no cumple el contrato, `mesh.skill` distinto, un diagnóstico de otra incidencia o un idioma sin
  configuración terminan en `TASK_STATE_FAILED` con el motivo en `status.message` (puntero JSON y palabra clave del
  esquema, nunca el valor recibido).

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
| `MESH_ENV` | `production` | `local` o `test` permiten el LLM doble y los escenarios del TCK; cualquier otro valor los rechaza al arrancar |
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

Tests, Spotless y JaCoCo (líneas y ramas ≥ 85 %): `scripts/test-java.sh clean verify` (lo ejecuta `make ci`).

La imagen (`Dockerfile`, contexto en la raíz del repositorio) compila con la imagen de Maven de `docker/versions.env` y
corre sobre `eclipse-temurin:25.0.4.1_1-jre-noble` fijada por digest, como uid 10001, con el sistema de ficheros raíz
de solo lectura (solo escribe en `/tmp`), `HEALTHCHECK` sobre el probe de liveness y heap al 60 % del límite del
contenedor. En local corre con tu uid para leer la clave 0600 montada como secreto (por eso `compose.yaml` no arranca
solo hasta la PR 15). Dependabot no lee imágenes pasadas por `ARG`: los digests de `docker/versions.env` se suben a mano
con `docker buildx imagetools inspect <imagen>:<tag>` (la línea `Digest:`).
