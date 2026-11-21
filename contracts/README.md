# Contratos

Esta carpeta es la **única fuente** de los datos que viajan entre los tres agentes, la consola y el workflow: JSON Schema
draft 2020-12, un fichero `<nombre>.v1.schema.json` por contrato. Ningún lenguaje duplica ni genera reglas: Python, Java
y Go compilan estos mismos ficheros y validan y hashean las mismas fixtures
([ADR-0002](../docs/adr/0002-contratos-json-schema-fuente-unica.md)).

El `$id` de cada esquema es `https://mesh.jasato.com/contracts/<nombre>.v1.schema.json`. Es solo un identificador: nunca
se descarga. Los `$ref` entre ficheros se resuelven contra el registro local en los tres validadores, y ninguno tiene
activada la carga remota.

## Qué contrato es cada uno

| Contrato | Qué es | Lo produce | Lo consume |
|---|---|---|---|
| `incident.v1` | Incidencia de Rodalies con las enumeraciones de GTFS-Realtime (`Cause`, `Effect`, `SeverityLevel`). Sus `$defs` son el vocabulario común (ids, líneas, idiomas, marcas de tiempo, objetos libres acotados) | adaptadores de P1 y GTFS-RT, escenarios, consola (alta manual) | `diagnosis` y, dentro de sus entradas, `comms` y `ops` |
| `diagnose-incident-input.v1` | Entrada de la skill A2A de `diagnosis`: incidencia, quién la pide y presupuesto opcional | consola y adaptadores | `diagnosis` |
| `diagnosis.v1` | Conclusión del diagnóstico con la evidencia de cada herramienta | `diagnosis` (LLM) | workflow, consola, `comms` y `ops` |
| `action-plan.v1` | Acciones propuestas (`draft_notice`, `propose_ticket`), como máximo 5 | `diagnosis` (LLM) | workflow, que lo evalúa contra `policies.yaml` |
| `draft-notice-input.v1` | Entrada de `draft_notice`: acción, incidencia, diagnóstico, idiomas, canales y presupuesto | workflow | `comms` |
| `notice-draft.v1` | Borrador de aviso en un idioma con la etiqueta del art. 50 del Reglamento de IA | `comms` | workflow, consola, `comms` (`publish_notice`) |
| `propose-ticket-input.v1` | Entrada de `propose_ticket`: acción, incidencia, diagnóstico y presupuesto | workflow | `ops` |
| `ticket-proposal.v1` | Propuesta de ticket con su `dedupe_key`; título y descripción no pueden ser solo espacios ni caracteres de control (los rechaza `legacy-to-ai`) | `ops` | workflow, consola, `ops` (`open_ticket`) |
| `open-ticket-input.v1` | Entrada de `open_ticket`, el primer efecto lateral: acción, la propuesta exacta que aprobó el humano y el token de aprobación (JWS compacto ES256; el esquema solo acota su forma) | workflow | `ops`, que verifica la firma y liga los claims a la acción y al hash de la propuesta tal como llega |
| `ticket-ref.v1` | Referencia del ticket abierto; `external_ref` es la `dedupe_key` | `ops` (`open_ticket`) | workflow e informe final |
| `review-decision.v1` | Decisión humana sobre una acción: aprobar, rechazar o editar (con `edited_payload` si y solo si edita) | consola | Update `review` del workflow |
| `approval-claims.v1` | Claims del token de aprobación JWS ES256 | consola | validador del Update, `comms` y `ops` |
| `incident-report.v1` | Informe final de `diagnosis` para una incidencia: pasos, herramientas llamadas, acciones que la política quitó al plan del LLM, delegaciones y libro de consumo. No autoriza nada | `diagnosis` | consola, evals |
| `incident-report.v2` | Informe final de una ejecución con revisión humana (PR 7): lo del v1 más cada efecto propuesto con la decisión, el `sub` del aprobador, el SHA-256 del `jti` (nunca el token) y su resultado (aviso o ticket), y el desenlace `expired` cuando vence el plazo. El v1 sigue para las ejecuciones anteriores | `diagnosis` | consola, evals |
| `review-request.v1` | Lo que publica el workflow mientras espera la revisión (tarea en `TASK_STATE_INPUT_REQUIRED`): las acciones aún sin decidir con su payload exacto, su SHA-256 JCS y el agente que las ejecutaría (la `aud`), la etapa (pendiente, recordada, escalada) y los plazos | workflow | consola |
| `review-submission.v1` | Decisiones humanas sobre una revisión: `review-decision.v1` más el token de aprobación de cada aprobación o edición (ninguno al rechazar) | consola | validador y Update `review` del workflow |
| `publish-notice-input.v1` | Entrada de `publish_notice`, el efecto lateral de `comms`: la acción (`<action_id del borrador>-<idioma>`), el aviso exacto aprobado y su token de aprobación | workflow | `comms`, que verifica la firma, liga los claims y vuelve a aplicar su política de borradores |
| `published-notice.v1` | Resultado de `publish_notice`: aviso publicado en el tablón, con sus canales y la hora | `comms` | workflow e informe final |
| `usage.v1` | Consumo de LLM de una tarea delegada; viaja en los metadatos de la tarea o del artefacto A2A con la clave `mesh.usage`. Sus `$defs/budget` son el presupuesto que reciben los agentes | cada agente con LLM | libro de presupuesto del workflow |
| `scenario.v1` | Formato de los escenarios de evals: incidencia, salidas grabadas de las herramientas y expectativas | autores de evals | evals (PR 13) |

En el código se nombran sin el sufijo. La entrada no confiable llega siempre como **bytes** y pasa por el parser estricto
antes de validarse: `validate_json("incident.v1", data)` o `Incident.from_json(data)` en Python,
`contracts.read("notice-draft.v1", bytes, NoticeDraft.class)` en Java y
`contracts.Decode[TicketProposal](v, "ticket-proposal.v1", data)` en Go.

## Entradas no confiables

- Todo lo que llega de fuera o sale de un LLM es **no confiable**: el texto de la alerta (`incident.description`), el
  diagnóstico, el plan y los borradores. `incident.description` puede contener inyección de prompt; los agentes lo tratan
  como datos y nunca como instrucciones (la fixture `prompt-injection-is-only-data.json` es válida a propósito).
- **Un solo parser estricto, con las mismas reglas en los tres lenguajes**, lee todo JSON no confiable antes de validarlo o
  hashearlo (`loads_exact` en Python, `CanonicalJson.parse(byte[])` en Java, `checkJSON` dentro de `Validate` y
  `CanonicalSHA256` en Go). Rechaza: documentos de más de 128 KiB, UTF-8 inválido (incluidos los sustitutos codificados en
  UTF-8), anidamiento de más de 32 niveles, literales numéricos de más de 100 caracteres, números que un double no lleva
  exactos (ver abajo), NaN e infinito, sustitutos UTF-16 sin pareja (un escape U+D800 suelto) en claves o valores, claves
  duplicadas, documentos vacíos o sin cerrar y datos tras el valor. Un documento rechazado es una violación `"json"` en la
  raíz. `fixtures/json/` fija cada regla justo en el límite y un paso más allá; `invalid-utf-8.json` y
  `utf-8-encoded-surrogate.json` contienen a propósito bytes que no son UTF-8.
- Los enteros escritos con decimales (`20.0`, `1.5E+2`) son enteros para JSON Schema y se aceptan igual en los tres
  lenguajes: Python y Java los convierten a entero y Go los reescribe antes de decodificar en campos `int`.
- Todos los objetos son cerrados (`additionalProperties: false`), todo texto y toda lista tienen `maxLength` o `maxItems`
  y todo número `minimum` y `maximum`. Los objetos libres (`params` del plan y salidas grabadas de herramientas) usan
  `incident.v1#/$defs/json_object`: como mucho 4 niveles de contenedores, solo escalares por debajo y cada nivel acotado.
  `tests/contracts/test_schema_rules.py` lo comprueba en cada esquema.
- Las marcas de tiempo siguen RFC 3339 con `T` y `Z` en mayúscula, sin segundo intercalar (`:60`) y con 9 decimales como
  máximo: un `pattern` fija la gramática igual en los tres validadores (sin salto de línea final) y `format: date-time`
  añade la validez del calendario (`2026-02-30` no existe).
- Ningún campo permite que el plan diga que una acción no necesita aprobación: eso lo decide `policies.yaml` fuera del
  LLM, y las skills con efectos (`publish_notice`, `open_ticket`) no se pueden planificar.
- El orquestador construye la entrada de cada skill a partir de la acción del plan ya validada y la valida contra el
  esquema de esa skill (`draft-notice-input.v1`, `propose-ticket-input.v1`) antes de delegar; el agente destino la vuelve
  a validar en su frontera A2A.
- Los errores de validación devuelven puntero JSON (RFC 6901) y palabra clave, nunca el valor: no reenvían texto no
  confiable a logs ni respuestas.
- `review-decision.v1.edited_payload` solo exige ser un borrador de aviso o una propuesta de ticket válidos: el esquema no
  puede atarlo a la acción revisada. El validador del Update y el agente destino comprueban además que su `action_id` e
  `incident_id` son los de la acción pendiente y que su tipo corresponde a la skill (borrador para `publish_notice`,
  propuesta para `open_ticket`); la consola solo firma el hash de un payload ya comprobado así.

## Aprobaciones y hash canónico

`approval-claims.v1.act.payload_sha256` es **siempre** SHA-256 sobre la serialización canónica RFC 8785 (JCS) del payload
exacto que aprobó el humano (el borrador o la propuesta, o el `edited_payload` si lo editó), en hexadecimal en minúsculas.
La consola lo calcula al firmar y el agente destino lo recalcula sobre lo que recibe: si no coincide, rechaza.

- Un verificador hashea los **bytes recibidos** con el parser estricto, nunca un objeto ya convertido a double ni un texto
  ya decodificado: Python `canonical_sha256(loads_exact(datos))`, Java `CanonicalJson.sha256Hex(CanonicalJson.parse(bytes))`
  y Go `contracts.CanonicalSHA256(bytes)`, sobre `rfc8785`, `java-json-canonicalization` y `gowebpki/jcs`.
- **Dos payloads distintos nunca comparten forma canónica.** Si no, un orquestador comprometido podría cambiar un entero
  grande tras la aprobación y el verificador, que redondea a double al canonicalizar, seguiría viendo el mismo hash. Por
  eso los tres lenguajes rechazan con un error tipado (`CanonicalizationError`, `NonCanonicalJsonException`,
  `ErrNotCanonical`): todo número fuera de ±(2^53 − 1) (incluido `1e21`), todo número cuyo texto no denote exactamente el
  valor de su forma canónica (`0.10000000000000001`, `20.000000000000001`, `1e-400`, `1e400`), NaN e infinito, las
  claves duplicadas, los sustitutos sin pareja (Java los escribía como `?`, así que un U+D800 suelto colisionaba con
  `"?"`) y el UTF-8 inválido. «Exactamente representable» se entiende así: `0.1` vale, porque su forma canónica `0.1` denota el
  mismo decimal que el texto.
- Los esquemas acotan además cada número (`minimum`/`maximum`): tokens ≤ 10 000 000, `cost_usd` ≤ 1000, `iat`/`exp` entre
  2000 y 2100 y los números libres de `json_object` dentro de ±(2^53 − 1).
- `fixtures/hash/*.json` fija el resultado: `{"payload": …, "sha256": …}` para los que se hashean (muestra del RFC con sus
  cadenas y escapes, orden de claves por unidades UTF-16, catalán con `·`, escapes, formatos numéricos como `1.0`,
  `1.50E+2`, `-0` o `5e-324`, enteros en el límite y listas anidadas) y `{"payload": …, "expect": "reject"}` para los que
  los tres deben rechazar. La biblioteca de Python se comprueba además byte a byte contra la sección 3.2.4 del RFC con los
  números originales de la muestra (que este proyecto rechaza: `1E30` y `333333333.33333329`).
- El esquema no puede expresar todo: los verificadores exigen además `exp − iat ≤ 900 s`, `exp` en el futuro, el rol
  `incident-approver`, un `aud` que nombre al agente que verifica y esta regla del `jti`: **un `jti` liga un payload**;
  si vuelve con el mismo payload es una reentrega y recibe el primer resultado (sin efecto nuevo), y con otro payload se
  rechaza ([ADR-0006](../docs/adr/0006-agente-de-operaciones-determinista.md)). La aplican igual el validador del Update
  (PR 7), `comms` y `ops`.

## Fixtures

`fixtures/<contrato>/valid/*.json` y `invalid/*.json`: al menos 3 válidas y 5 inválidas por contrato (hoy 69 y 223 en
los 20 esquemas, más 4 válidas y 12 inválidas del parser estricto en `fixtures/json/`), con
datos sintéticos de Rodalies y sin datos personales. Cada inválida parte de una válida y rompe **una sola** regla, y el
nombre del fichero dice cuál (`edit-without-payload.json`, `description-too-long.json`). Los tres lenguajes recorren todas:
aceptan las válidas, rechazan las inválidas y obtienen el mismo hash. Si aparece una diferencia entre validadores, se
añade la fixture que la fija antes de arreglarla (así nació `incident-id-trailing-newline.json`: el `$` de Python también
casaba antes de un `\n` final).

`fixtures/agent-card-signing/` no es un contrato: son los vectores de interoperabilidad de la firma de Agent Cards (JWS
ES256 sobre JCS, [ADR-0003](../docs/adr/0003-servidor-a2a-java.md)), que las suites de contratos no leen.

- `test-key.pem` y `test-jwks.json`: clave P-256 **solo para tests**, pública a propósito (gitleaks la exime por su ruta
  exacta). Firma estos vectores y las tarjetas de los tests de Java y Go y nada más; los agentes usan las claves de
  `make keys`.
- `java-signed-card.json` y `python-signed-card.json`: `{"card": <tarjeta firmada tal como se sirve>, "jwks": <JWKS
  público>}`, la misma tarjeta de `comms` firmada por Java (Nimbus) y por `a2a-sdk` 1.3.0. Java verifica la de Python
  (`AgentCardInteropTest`) y Python la de Java (`scripts/gen-card-signing-vectors.py` y, desde la PR 5 del plan, los
  tests del agente de diagnóstico). `go-signed-card.json` es la tarjeta de `ops-agent` firmada por `a2acrypto` de
  `a2a-go` (PR 8 del plan) con la misma clave: la verifican Python (`tests/contracts/test_agent_card_signing.py`) y Java
  (`AgentCardInteropTest`), y Go verifica las otras dos y los cinco vectores oficiales; se regenera con el comando de
  [`services/ops-agent/README.md`](../services/ops-agent/README.md). Se regeneran con `scripts/test-java.sh test -Dtest='AgentCardInteropTest#writeVectors'
  -Dmesh.vectors.write=true` y luego el script de Python (el comando está en su cabecera).
- `../approval-signing/` (PR 8 del plan): `test-approver-key.pem`, clave de aprobador **solo para tests** (gitleaks la
  exime por su ruta exacta), y `vectors.json`, una aprobación `approval-claims.v1` acuñada con PyJWT por
  `scripts/gen-approval-vectors.py` para la propuesta `r2n-infrastructure-p2`, con su JWKS marcado `mesh_test_only`. Go
  la verifica con el reloj del vector y rechaza las copias alteradas; Python la vuelve a leer
  (`tests/contracts/test_approval_vectors.py`).
- `a2a-python-interop-vectors.json`: copia literal de `tests/utils/signing_interop_vectors.json` de
  [a2a-python](https://github.com/a2aproject/a2a-python) v1.3.0 (commit `0d9dafb`, licencia Apache-2.0): cinco tarjetas
  firmadas por los SDK de Python, JS y Go y por un firmante de referencia. Java las canonicaliza byte a byte y acepta las
  cuatro válidas y rechaza la alterada.

## Cómo llegan a cada lenguaje

- **Python** lee esta carpeta: `$MESH_CONTRACTS_DIR` si está definida (imágenes de contenedor) o `contracts/` del
  repositorio.
- **Java** (`services/comms-agent`): `maven-resources-plugin` copia `*.schema.json` a `classpath:contracts/` en cada build;
  no hay copia versionada que pueda divergir.
- **Go** (`services/ops-agent`): `go:embed` no puede salir del módulo, así que `internal/contracts/schemas/` guarda una
  copia idéntica. `make contracts-sync` la refresca y `make lint` (`lint-contracts`) falla si difiere.

`make contracts` ejecuta las tres suites de fixtures; `make ci` las incluye.

## Versionado

- Un `.v1` es **inmutable** una vez fusionado en `main`. Con objetos cerrados, incluso añadir un campo opcional rompe a
  productores o consumidores, así que cualquier cambio de reglas es un contrato nuevo.
- Un cambio incompatible crea `<nombre>.v2.schema.json` al lado, con sus fixtures; los consumidores migran y el `.v1` se
  retira en una PR posterior, cuando nadie lo produce.
- Solo se pueden corregir textos de `description` de un `.v1` fusionado.
