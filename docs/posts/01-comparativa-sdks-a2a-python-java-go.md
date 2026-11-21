# A2A v1.0 en producción con tres lenguajes: comparativa práctica de `a2a-sdk` (Python), `spring-ai-a2a` (Java) y `a2a-go` (Go)

*Borrador de artículo técnico — serie **a2a-mesh** (Proyecto 6 del portfolio).*

Cuando se habla de sistemas multiagente en artículos o charlas, casi siempre todo vive en el mismo proceso de Python. En una organización real ocurre lo contrario: el equipo de plataforma escribe en Python, el equipo de atención al cliente mantiene servicios en Java/Spring Boot y el equipo de operaciones prefiere binarios ligeros en Go. El protocolo **Agent2Agent (A2A v1.0)** nació precisamente para cruzar esas fronteras sin imponer un único runtime.

Para comprobar qué funciona de verdad hoy —y dónde duelen los SDKs actuales— construimos [**a2a-mesh**](../../README.md): un sistema multiagente políglota para gestionar incidencias ferroviarias de Rodalies con **tres servidores A2A v1.0 reales** hablando JSON-RPC, tarjetas firmadas con JWS ES256 sobre RFC 8785 (JCS), OAuth2 `client_credentials` por skill, OpenTelemetry y pruebas oficiales con el **A2A TCK 1.0.0.alpha3** (nivel `MUST`).

Estas son las cifras reales medidas y las lecciones prácticas de cada SDK.

---

## 1. Foto comparativa medida en `a2a-mesh`

| Dimensión | Python — `diagnosis-agent` | Java — `comms-agent` | Go — `ops-agent` |
|---|---|---|---|
| **SDK A2A fijado** | `a2a-sdk` `1.3.0` | `spring-ai-a2a` `0.4.0` (`a2a-java` `1.4.0.Final`) | `a2a-go` `v2.8.0` |
| **Runtime** | Python `3.13.18` (Starlette + Uvicorn) | Java `25` (Spring Boot `4.1.2`, Spring AI `2.0.2`) | Go `1.27.4` (binario estático sobre `scratch`) |
| **Tamaño de imagen** | ~383 MB | ~650 MB | **21,8 MB** |
| **Memoria RSS (reposo prod / tras 350 inc. caos)** | 158,5 MiB / 165,2 MiB (tope 320) | 259,2 MiB / 288,4 MiB (tope 512) | **13,7 MiB / 10,8 MiB** (tope 64) |
| **Firma nativa de Agent Card (JCS + ES256)** | Sí (`a2a.utils.signing` + vectores oficiales) | No (solo tipo `AgentCardSignature`; implementada con Nimbus + `CanonicalJson`) | Sí (`a2acrypto.Signer` / `Verifier`) |
| **Almacén de tareas** | `DatabaseTaskStore` en Postgres (extendido con `mesh.seq` monótono) | En memoria (tareas efímeras; borradores y avisos durables en Postgres) | Propio acotado en memoria (TTL + tope 1000; tickets y `used_jti` en Postgres) |
| **A2A TCK `1.0.0.alpha3` (`--level must`, JSON-RPC)** | **67 PASS / 0 FAIL** (`56/56 MUST`) | **66 PASS / 1 FAIL\*** (`55/56 MUST`) | **66 PASS / 1 FAIL\*** (`55/56 MUST`) |
| **Cobertura de tests en CI** | `1 175` tests (`97,25 %` ramas) | `649` tests (`JaCoCo ≥ 85 %` líneas y ramas) | `93,6 %` sentencias (`-race`) |

*\* El único fallo en Java y Go es el falso positivo upstream del TCK `DM-SERIAL-001` ([a2aproject/a2a-tck#275](https://github.com/a2aproject/a2a-tck/issues/275)), que inspecciona recursivamente las claves `snake_case` dentro de `metadata` (`google.protobuf.Struct`, donde nuestros agentes publican `mesh.usage`).*

---

## 2. Lo primero que te muerde en los tres lenguajes: `A2A-Version: 1.0`

El detalle más silencioso de la especificación A2A v1.0 es la compatibilidad hacia atrás: **si un cliente omite la cabecera `A2A-Version: 1.0`, los servidores de referencia interpretan la petición como A2A 0.3**. Eso puede degradar silenciosamente nombres de métodos, formatos de error o estructuras de tarjeta sin lanzar ningún fallo evidente en pruebas superficiales.

Nuestra regla de hierro en los tres servidores y en todos los clientes:
- Todo cliente envía siempre `A2A-Version: 1.0`.
- Los tres servidores rechazan explícitamente la ausencia de cabecera o cualquier otra versión con **`VersionNotSupportedError` (`-32009`)**, cubierto con tests de regresión dedicados en Python, Java y Go.

---

## 3. Radiografía de cada SDK

### 3.1 Python (`a2a-sdk` 1.3.0): el más completo en protocolo, con un detalle de memoria a vigilar

**Lo mejor:**
- Es el único de los tres que trae de serie firma y verificación de `AgentCard` con **vectores oficiales de interoperabilidad** (`signing_interop_vectors.json`), lo que nos sirvió de oráculo para verificar Java y Go byte a byte.
- Incluye `DatabaseTaskStore` sobre SQLAlchemy async (`asyncpg`), fácil de extender para garantizar escrituras monótonas (`mesh.seq` bajo `SELECT ... FOR UPDATE`) y aislamiento de propiedad por `sub`.
- Pasó **67/67 tests (`56/56 MUST`)** en el A2A TCK al añadir los escenarios `tck-*` detrás del guardia `MESH_ENV=local|test`.

**Las fricciones reales:**
- **Retención en memoria de `ActiveTask`**: en `a2a-sdk` 1.3.0, cuando el estado terminal de una tarea lo escribe un proceso externo (en nuestro caso, el worker de Temporal contra Postgres), el servidor A2A no tiene un método público para liberar el `ActiveTask` en memoria. Lo medimos empíricamente: ~38 KB y 2 corutinas por tarea (+37 MiB cada 1 000 tareas). Solución pragmática: como Postgres es la fuente de verdad, `compose.prod.yaml` acota `mem_limit: 320m` + `memswap_limit: 320m` + `restart: unless-stopped` y el runbook contempla reciclados limpios sin pérdida de estado.
- **Límites HTTP y errores**: hubo que añadir lectura acotada del cuerpo (256 KiB, `413` antes de leer completo) y respuestas RFC 9457 (`application/problem+json`) para que la puerta HTTP se comportara igual que Java y Go.

### 3.2 Java (`spring-ai-a2a` 0.4.0 sobre `a2a-java` 1.4.0.Final): productivo en Spring, pero exige 7 ajustes de frontera

`spring-ai-a2a` es un proyecto comunitario `0.x` que envuelve el `RequestHandler` oficial de `a2a-java` sobre Spring MVC. A pesar de que su README todavía mostraba `0.3.0`, el código real ya despacha A2A 1.0 con ProtoJSON.

**Los 7 ajustes de frontera necesarios ([ADR-0003](../adr/0003-servidor-a2a-java.md)):**
1. **Autorización de tareas por defecto**: `DefaultRequestHandler` deniega toda operación sobre tareas si no existe un `TaskAuthorizationProvider`; en producción activamos `a2a.authorization.required=true` con nuestro `CallerTaskAuthorizationProvider` y un `BearerAuthFilter` (Nimbus RS256, rechazo explícito de `PlainJWT`/`alg:none`).
2. **Serialización de la tarjeta firmada**: el controlador por defecto serializaba el record con campos 0.3 y `protectedHeader` en vez de `protected`, invalidando cualquier firma JWS. Montamos un `SimpleUrlHandlerMapping` de máxima precedencia que sirve los **bytes exactos firmados** (JCS + ES256 propios con Nimbus + `CanonicalJson`, verificados contra los 5 vectores oficiales de `a2a-python`) en `/.well-known/agent-card.json` y el JWKS en `/.well-known/jwks.json`.
3. **Puerta estricta de versión**: `VersionGatedMessageController` fuerza `-32009` sin `A2A-Version: 1.0`.
4. **Rutas REST no anunciadas**: desactivamos el `TaskController` (`/tasks/{id}` → `404`), ya que no es el binding HTTP+JSON ni se anuncia en la tarjeta.
5. **Streaming rechazado en JSON**: una petición con `Accept: text/event-stream` devolvía `406`; la convertimos en `UnsupportedOperationError` (`-32004`) en JSON, coherente con `capabilities.streaming: false`.
6. **Dependencia opcional de Spring AI**: `spring-ai-client-chat` es opcional en el POM del starter y debe declararse explícitamente para activar la autoconfiguración.
7. **Errores HTTP RFC 9457 y tope de tamaño**: sustituimos `BasicErrorController` por `ProblemErrorController` (`application/problem+json`, sin eco de la ruta) y `RequestSizeFilter` (413 por encima de 256 KiB antes de leer el cuerpo completo).

*Nota operativa bajo caos*: un contenedor Spring Boot 4 / Java 25 con 512 MiB de límite tarda ~15 s en recuperarse tras un `SIGKILL`. Durante nuestra suite de caos (PR 14), ese dato real descubrió que 4 reintentos de delegación con backoff exponencial (`2 + 4 + 8 = 14 s`) se quedaban un segundo cortos; subir `DELEGATION_ATTEMPTS` a 6 (~60 s) cerró el fallo sin tocar Java.

### 3.3 Go (`a2a-go` v2.8.0): el ganador en ligereza, limpieza y predictibilidad

Para `ops-agent` elegimos Go y **sin LLM** (reglas versionadas en `policy.json`): un ticket es un registro estructurado, no prosa, y quitar el modelo del bucle elimina una superficie entera de inyección de prompt ([ADR-0006](../adr/0006-agente-de-operaciones-determinista.md)).

**Lo mejor:**
- `a2asrv.NewJSONRPCHandler` y `a2acrypto.Signer`/`Verifier` son idiomáticos, ligeros y funcionan con la biblioteca estándar: incluso verificamos JWT RS256 de Keycloak únicamente con `crypto/rsa` y `crypto/sha256` (~460 líneas auditables en `internal/auth/bearer.go`, cero dependencias JWT de terceros).
- **21,8 MB sobre `scratch`** (sin shell ni gestor de paquetes) y **10,8 MiB de RSS** tras procesar 350 incidencias de caos con 2 `SIGKILL`. Arranca en menos de un segundo.

**Las dos fricciones que detectó el A2A TCK:**
1. `GetExtendedAgentCard` debía responder `-32004` (`UnsupportedOperationError`) cuando la tarjeta no declara esa capacidad.
2. El almacén de tareas por defecto del SDK exige dueño autenticado para `ListTasks`; implementamos un almacén acotado (`server.Tasks`, TTL + 1 000 tareas) que aísla por `sub` del Bearer OAuth2, mientras `internal/server/skills.go` (`digest()`) sustituye inputs y tokens por sus hashes `sha256` antes de persistir el historial.

---

## 4. Interoperabilidad real: dónde se esconden los bugs entre lenguajes

El mayor valor de construir un sistema políglota real no está en el «hola mundo» de cada SDK, sino en las fronteras criptográficas y de contratos:

- **Canonicalización JSON (RFC 8785 / JCS)**: nuestros tres lenguajes deben producir exactamente el mismo SHA-256 sobre el payload de una aprobación humana. Un entero mayor que `2^53 - 1`, un `NaN`, un surrogate UTF-16 suelto o una clave duplicada se comportan distinto según el parser por defecto de Python, Jackson o `encoding/json`. Lo resolvimos con un **parser estricto común** (128 KiB, UTF-8 estricto, 32 niveles, sin duplicados) y una batería compartida de `20` esquemas JSON Schema 2020-12 con `69` fixtures válidas, `223` inválidas (más `4`/`12` del parser estricto), `8` vectores positivos + `10` rechazados de JCS y `42` casos de verificación de aprobación que corren en Python, Java y Go en cada `make ci`.
- **Números en protobuf `Struct`**: A2A transporta `DataPart` como `google.protobuf.Struct`, donde todo número llega como `double` IEEE-754. En Java hubo que normalizar los dobles enteros seguros de vuelta a `long` (`DraftNoticeExecutor.exactNumbers`) antes de validar esquemas con propiedades `"integer"`.
- **Tarjetas firmadas cruzadas**: generamos vectores reales firmados por Python, Java y Go (`java-signed-card.json`, `python-signed-card.json`, `go-signed-card.json`) y verificamos la matriz 3 × 3 en CI.

---

## 5. Recomendación práctica si empiezas hoy con A2A v1.0

1. **Usa Python (`a2a-sdk`)** para el agente orquestador o cualquier agente rico en grafos/LLM y ecosistema de herramientas, vigilando la memoria del servidor si externalizas el estado de tareas.
2. **Usa Java (`spring-ai-a2a`)** si tu equipo ya vive en Spring Boot/Spring AI, pero **envuelve la frontera HTTP** (bytes exactos de la tarjeta firmada, puerta estricta `A2A-Version: 1.0`, RFC 9457, tamaño de cuerpo y filtro OAuth2 explícito).
3. **Usa Go (`a2a-go`)** para agentes deterministas, gateways de operaciones o servicios con efectos laterales de alta concurrencia y mínimo consumo: es el SDK más predecible y el más barato de operar.
4. **Pasa el A2A TCK (`--level must`) contra todos tus servidores desde el primer mes**: en nuestro caso encontró dos desviaciones reales de especificación que ningún test unitario propio había visto.
