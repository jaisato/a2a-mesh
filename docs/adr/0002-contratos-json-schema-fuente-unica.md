# ADR-0002: Contratos en JSON Schema como fuente única

- Estado: Aceptada
- Fecha: 2026-11-20

## Contexto

Los datos que cruzan las fronteras A2A (incidencia, diagnóstico, plan, entradas de skills, borradores, propuestas de
ticket, decisiones de revisión, claims de aprobación, consumo) los producen y consumen tres lenguajes: Python
(`diagnosis`, consola), Java (`comms`) y Go (`ops`). Casi todo es entrada no confiable: texto de alertas reales que puede
llevar inyección de prompt y salidas de LLM. Además, el token de aprobación liga el SHA-256 del payload exacto que vio el
humano (patrón de `agentmesh` ADR-0004: se firma el mensaje normalizado, no el borrador), así que los tres lenguajes
tienen que serializarlo byte a byte igual. Hace falta decidir dónde viven las reglas, cómo llegan a cada lenguaje, cómo
se tipan en Python y cómo se calcula el hash.

## Decisión

- **JSON Schema draft 2020-12 en `contracts/*.v1.schema.json` es la única fuente.** Ningún lenguaje genera, duplica ni
  relaja reglas: cada uno compila los mismos ficheros con un validador completo de 2020-12 y con `format` como aserción.
  `contracts/fixtures/` (válidas, inválidas con una regla rota cada una y vectores de hash) es el árbitro: los tres
  lenguajes las recorren todas en cada `make ci`.
- **Validadores**: Python `jsonschema` 4.26.0 con `referencing` 0.37.0 y `rfc3339-validator` 0.1.4 (sin él `jsonschema`
  se salta `date-time` en silencio); Java `com.networknt:json-schema-validator` 3.0.9 (la rama 3.x es la de Jackson 3, la
  de Spring Boot 4; la 2.x usa Jackson 2); Go `github.com/santhosh-tekuri/jsonschema/v6` v6.0.3. Los `$ref` se resuelven
  solo contra el registro local. En Python se corrige el ancla `$`, que casaba antes de un `\n` final, para que siga
  ECMA-262 como los otros dos.
- **Distribución**: Python lee `contracts/` del repositorio o `$MESH_CONTRACTS_DIR` (la imagen de la PR 15 copiará la
  carpeta y fijará la variable); Java la copia a `classpath:contracts/` en cada build con `maven-resources-plugin`; Go,
  que no puede embeber fuera de su módulo, embebe una copia idéntica en `internal/contracts/schemas/` que
  `make contracts-sync` refresca y `make lint` vigila.
- **Modelos Python con `dataclasses` congeladas, no pydantic.** Son vistas tipadas de solo lectura que `parse` construye
  después de validar contra el esquema; no validan nada por su cuenta. Así hay una sola fuente de reglas, ninguna
  dependencia nueva y ninguna coerción: las marcas de tiempo siguen siendo las cadenas RFC 3339 recibidas y lo que se
  hashea o reenvía es el valor validado, no un modelo re-serializado. Java usa records y Go structs con el mismo criterio
  (`read`/`Decode` validan antes de mapear).
- **Hash canónico**: `payload_sha256` es siempre SHA-256 sobre RFC 8785 (JCS) del texto recibido, que se rechaza si su
  forma canónica no lo identifica exactamente (ver Consecuencias): `rfc8785` 0.1.4 (Trail of Bits) en Python,
  `io.github.erdtman:java-json-canonicalization` 1.1 (publicada por uno de los autores del RFC) en Java y
  `github.com/gowebpki/jcs` v1.0.2 en Go.
- **Un parser estricto común** lee los bytes no confiables antes de validar o hashear, con las mismas reglas en los tres
  lenguajes: 128 KiB, UTF-8 estricto, 32 niveles, literales numéricos de 100 caracteres, números exactos, sin sustitutos
  sin pareja, sin claves duplicadas y un solo valor. Los parsers por defecto difieren justo ahí (Jackson cambiaba un
  sustituto suelto por `?`, `encoding/json` por U+FFFD, Python redondeaba los decimales), y cada diferencia es un payload
  que un lenguaje acepta y otro no, o dos payloads con el mismo hash.
- **Errores**: puntero JSON y palabra clave, nunca el valor, en los tres lenguajes.
- **Versionado**: un `.v1` fusionado es inmutable; un cambio incompatible es un `.v2` al lado.

## Alternativas

- **Modelos pydantic v2 como fuente** (generar el JSON Schema desde Python). Descartada: Java y Go dependerían de un
  esquema generado cuyo detalle (`anyOf` para opcionales, `$defs` con nombres de clase) cambia con pydantic, y las reglas
  quedarían repartidas entre tipos y validadores.
- **pydantic v2 como modelos además del esquema.** Descartada por ahora: valida por segunda vez con otra semántica (modo
  laxo, fechas convertidas a `datetime`) y añade cinco paquetes para lo que hoy son vistas de lectura. Llegará con
  `a2a-sdk` y FastAPI; los contratos se seguirán validando contra el esquema.
- **Generar código desde los esquemas** (`datamodel-code-generator`, `jsonschema2pojo`, `go-jsonschema`). Descartada: tres
  generadores más que fijar y auditar y código generado que revisar en cada PR, para unos pocos tipos estables.
- **Protobuf**. Descartada: A2A transporta JSON (`DataPart`), la firma de tarjetas y aprobaciones es JCS sobre JSON y las
  reglas de texto acotado son más directas en JSON Schema.

## Consecuencias

- Tres validadores pueden diferir en semántica fina (regex, formatos, números); las fixtures son la prueba y cada
  diferencia descubierta se fija con una fixture nueva antes de corregirla.
- La imagen de `comms` necesita el contexto de build en la raíz del repositorio para copiar `contracts/`; `ops` es
  autocontenido gracias a la copia embebida.
- La canonicalización tiene que ser inyectiva: si dos payloads distintos dieran los mismos bytes, uno podría sustituir al
  aprobado. Por eso los tres lenguajes rechazan números fuera de ±(2^53 − 1), números escritos con más precisión de la que
  guarda un double, NaN, infinito y claves duplicadas, los verificadores hashean el texto recibido y todo número de los
  esquemas tiene `minimum` y `maximum`.
- Añadir un contrato exige su esquema, al menos 3 fixtures válidas y 5 inválidas, `make contracts-sync` y, si un lenguaje
  lo consume, su tipo.
