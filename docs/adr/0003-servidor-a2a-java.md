# ADR-0003: Servidor A2A de `comms` con spring-ai-a2a y firma propia de la Agent Card

- Estado: Aceptada
- Fecha: 2026-11-20

## Contexto

`comms` (Java 25, Spring Boot 4.1, Spring AI 2.0) tiene que ser un servidor A2A v1.0 (spec 1.0.1): binding JSON-RPC con
métodos `SendMessage`, `GetTask` y `CancelTask`, estados `TASK_STATE_*`, cabecera `A2A-Version: 1.0` obligatoria (sin
ella el servidor debe entender 0.3) y una Agent Card firmada en `/.well-known/agent-card.json`. Los servidores de
referencia de `a2a-java` son Quarkus; para Spring existe el proyecto comunitario `spring-ai-community/spring-ai-a2a`
(solo servidor), cuyo README aún muestra `protocolVersion("0.3.0")`. El SDK de Java tiene el tipo `AgentCardSignature`
pero no firma ni verifica; el de Python (`a2a-sdk`, `a2a.utils.signing`) sí, y trae vectores de interoperabilidad.

El plan pedía un spike con este orden de preferencia: (a) spring-ai-a2a 0.4.0, (b) los módulos servidor de `a2a-java`
cableados a mano en Spring MVC, (c) una implementación propia mínima del binding JSON-RPC.

## Evidencia del spike

Versiones comprobadas en `repo1.maven.org` el 2026-11-20: `spring-ai-a2a-server-autoconfigure` 0.4.0 (2026-10-23), que
fija `a2a-java` 1.4.0.Final (2026-09-28), Spring Boot 4.1.1 y Spring AI 2.0.1; usamos Boot 4.1.2 (2026-10-22) y Spring AI
2.0.2 (2026-10-22) por BOM, sin conflicto (parches). No se usan `a2a-java` 1.5.x (1.5.1 es del 2026-11-09), Spring AI
2.0.3 ni 2.1.0, ni Boot 4.2.0 (2026-11-19).

- **Habla 1.0 de verdad.** `MessageController` despacha por `A2A-Version`: `1.0` (o `1.0.x`) va al manejador v1.0 del
  SDK (ProtoJSON, métodos en PascalCase), una cabecera ausente o `0.3` va a la capa de compatibilidad 0.3 y cualquier otra
  versión recibe `VersionNotSupportedError` (-32009). Un test con llamada HTTP real (`A2aServerTest`) obtiene
  `TASK_STATE_COMPLETED` con artefactos, y el cliente del SDK de Python 1.3.0 (`make check`, que envía `A2A-Version: 1.0`)
  completa la misma ida y vuelta contra el contenedor. El `protocolVersion("0.3.0")` del README está desfasado.
- **Ajustes necesarios**, todos pequeños y cubiertos por tests:
  1. `DefaultRequestHandler` deniega toda operación sobre tareas (`TaskNotFoundError`, -32001) si no hay
     `TaskAuthorizationProvider`, salvo `a2a.authorization.required=false`. Hasta la PR 9 todos los llamantes son
     anónimos, así que va a `false`.
  2. El controlador de la tarjeta serializa el record del SDK con Jackson: `null` explícitos, campos 0.3 (`url`,
     `preferredTransport`, `additionalInterfaces`), una interfaz 0.3 añadida y `protectedHeader` en lugar de `protected`.
     No es el documento que se firma, así que un `SimpleUrlHandlerMapping` de máxima precedencia sirve los bytes exactos
     de la tarjeta firmada en `/.well-known/agent-card.json` y `/card`, y la JWKS en `/.well-known/jwks.json`.
  3. Sin cabecera, spring-ai-a2a atiende como 0.3; `VersionGatedMessageController` (el bean `MessageController`, que la
     autoconfiguración cede) responde `VersionNotSupportedError` a todo lo que no sea 1.0.
  4. Su `TaskController` REST (`/tasks/{id}`) no es el binding HTTP+JSON y la tarjeta no lo anuncia: responde 404.
  5. Una petición con `Accept: text/event-stream` (`SendStreamingMessage`) recibía un 406; ahora recibe en JSON el
     `UnsupportedOperationError` (-32004) del protocolo, coherente con `capabilities.streaming: false`.
  6. `spring-ai-client-chat` es opcional en su POM: sin declararlo, la autoconfiguración no se activa y no hay error.
  7. Los errores HTTP de Boot (`BasicErrorController`) devuelven `{timestamp, status, error, path}`: repiten la ruta y
     su clave `error` parece un error JSON-RPC. `ProblemErrorController` y los manejadores propios responden RFC 9457
     (`application/problem+json` con `type`, `title` y `status`, `Allow: GET` en 405) sin repetir nada de la petición, y
     `RequestSizeFilter` corta en 413 todo cuerpo de más de 256 KiB (`MESH_A2A_MAX_REQUEST_BYTES`), declarado o por
     trozos, antes de leerlo entero.

## Decisión

- **Opción (a): spring-ai-a2a 0.4.0** con los ajustes anteriores. (b) y (c) no hacen falta: spring-ai-a2a ya es el
  cableado de (b) y aporta el `RequestHandler` oficial (almacén de tareas, máquina de estados, errores del protocolo).
- **Binding**: solo JSON-RPC en la URL pública del agente (`MESH_AGENT_PUBLIC_URL`, en Compose
  `http://comms-agent:8080`, `POST /`). HTTP+JSON no viene gratis y no se anuncia. Sin streaming ni push.
- **Estado de tareas en memoria** (`InMemoryTaskStore`) hasta que la PR 6 fije el almacén en Postgres.
- **Firma propia de la tarjeta** con Nimbus JOSE + JWT 10.10 (2026-09-17) y el canonicalizador JCS de la PR 3
  (`CanonicalJson.canonicalBytes`, que falla cerrado ante números no exactos, NaN y claves duplicadas):
  - Clave EC P-256 en PEM PKCS#8 desde `MESH_AGENT_SIGNING_KEY_PATH`; se exige la clave pública embebida (la escriben
    `openssl genpkey` y `cryptography`) y se comprueba que pertenece a la privada antes de publicarla.
  - `kid` = huella RFC 7638 (SHA-256, base64url sin relleno) de la clave pública; cabecera protegida
    `{alg: ES256, typ: JOSE, kid, jku}` con `jku` = URL pública + `/.well-known/jwks.json`; JWS con la carga separada.
  - Los verificadores fijan la clave por `kid` (en el registro, contra `registry.yaml`; en `make check`, contra la huella
    de la clave local) y **nunca confían en `jku`**: la tarjeta anuncia un `jku` http solo para descubrimiento, y seguirlo
    dejaría a un atacante servir a la vez la tarjeta falsa y la clave que la «verifica».
  - Se firma al arrancar la forma canónica de la tarjeta tal como se sirve, que es el JSON proto3 del mensaje
    `AgentCard` v1.0 (`JsonFormat.printer()`). Campos omitidos y por qué (spec 8.4.1): `signatures` (se excluye siempre);
    `provider`, `documentationUrl`, `iconUrl`, `securitySchemes`, `securityRequirements`, `capabilities.extensions`,
    `skills[].securityRequirements` y `supportedInterfaces[].tenant` porque no se fijan (opcionales sin valor o
    repetidos vacíos). `capabilities.streaming`, `pushNotifications` y `extendedAgentCard` son `optional` fijados a
    `false` y por eso **sí** se incluyen. Después se quitan cadenas, listas y objetos vacíos como hace el SDK de Python;
    esa limpieza difiere de la spec para campos REQUIRED vacíos (a2aproject/A2A#2122), pero ningún campo REQUIRED de la
    tarjeta de `comms` está vacío, así que ambas lecturas dan los mismos bytes.
- **Fallos del skill como estados de tarea**: la petición JSON-RPC es válida aunque el `DataPart` no cumpla
  `draft-notice-input.v1`; el error de parámetros (-32602) es del protocolo y lo emite el SDK cuando los `params` no
  parsean. Entrada inválida, `mesh.skill` distinto de `draft_notice` e idioma sin soporte terminan en
  `TASK_STATE_FAILED` con el motivo en `status.message` (puntero y palabra clave, nunca el valor).
- **TODO de la PR 9**: la tarjeta no declara `securitySchemes` ni `securityRequirements` y no hay
  `TaskAuthorizationProvider`; llegan con OAuth2 client credentials de Keycloak (`aud` = agente, scope = skill), y
  entonces `a2a.authorization.required` vuelve a `true`.

## Interoperabilidad de la firma

- Los cinco vectores oficiales de `a2a-python` v1.3.0 (`signing_interop_vectors.json`, firmados por los SDK de Python,
  JS y Go y por un firmante de referencia) se canonicalizan en Java byte a byte igual que su `canonical_utf8_hex`; las
  cuatro firmas válidas verifican y la tarjeta alterada se rechaza (`AgentCardInteropTest`).
- Una tarjeta de `comms` firmada por `a2a-sdk` 1.3.0 con la clave de test verifica en Java, y la firmada por Java
  verifica en Python (`scripts/gen-card-signing-vectors.py`; en vivo, `make check` verifica la tarjeta servida por el
  contenedor con el verificador del SDK y la clave fijada por su huella).
- Alterar cualquier campo de la tarjeta firmada (nombre, versión, URL o versión de la interfaz, skill, capacidad,
  icono) rompe la verificación.

## Alternativas

- **(b) Módulos de `a2a-java` cableados a mano.** Descartada: es lo que spring-ai-a2a ya hace, y repetirlo son una
  docena de beans más que mantener sin ganar nada.
- **(c) Implementación propia del binding.** Descartada: más código propio en la frontera del protocolo (errores,
  estados, historial, cancelación) para un resultado peor probado que el `RequestHandler` del SDK oficial.
- **Quarkus con los servidores de referencia.** Descartada: el plan fija Spring Boot + Spring AI para `comms`.
- **Firmar con el SDK de Java.** No existe: solo trae el tipo de datos.

## Consecuencias

- Dependemos de un proyecto comunitario 0.x: tres beans propios (`MessageController`, el mapeo de la tarjeta y el
  `agentCard`) fijan el comportamiento que importa y los tests lo vigilan si una versión nueva lo cambia.
- spring-ai-a2a arrastra WebFlux, Reactor Netty, Gson, protobuf y Jackson 2 (versiones gestionadas por Boot); la
  imagen pesa unos 650 MB y el contenedor usa unos 260 MiB de sus 512.
- El TCK (`make conformance`) necesita comportamientos de ejecutor por prefijo de `messageId`; `ConformanceExecutor` los
  implementa y solo existe mientras corre el TCK (`compose.conformance.yaml`). Igual que el LLM doble, el arranque lo
  rechaza salvo con `MESH_ENV=local` o `test`, y sin `MESH_ENV` el agente se considera en producción.
- La única exigencia MUST que el TCK 1.0.0.alpha3 marca como fallida (DM-SERIAL-001) es un falso positivo: el TCK revisa
  también las claves de `metadata` (`google.protobuf.Struct`), no solo los campos del modelo. Está reportado arriba
  ([a2aproject/a2a-tck#275](https://github.com/a2aproject/a2a-tck/issues/275), 2026-11-17) con la corrección abierta en
  [#278](https://github.com/a2aproject/a2a-tck/pull/278); `usage.v1` sigue en snake_case. Detalle en
  [`progress.md`](../progress.md).
