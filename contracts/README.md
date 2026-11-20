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
| `ticket-proposal.v1` | Propuesta de ticket con su `dedupe_key` | `ops` | workflow, consola, `ops` (`open_ticket`) |
| `ticket-ref.v1` | Referencia del ticket abierto; `external_ref` es la `dedupe_key` | `ops` (`open_ticket`) | workflow e informe final |
| `review-decision.v1` | Decisión humana sobre una acción: aprobar, rechazar o editar (con `edited_payload` si y solo si edita) | consola | Update `review` del workflow |
| `approval-claims.v1` | Claims del token de aprobación JWS ES256 | consola | validador del Update, `comms` y `ops` |
| `usage.v1` | Consumo de LLM de una tarea delegada; viaja en los metadatos de la tarea o del artefacto A2A con la clave `mesh.usage`. Sus `$defs/budget` son el presupuesto que reciben los agentes | cada agente con LLM | libro de presupuesto del workflow |
| `scenario.v1` | Formato de los escenarios de evals: incidencia, salidas grabadas de las herramientas y expectativas | autores de evals | evals (PR 13) |

En el código se nombran sin el sufijo: `validate("incident.v1", data)` en Python, `contracts.read("notice-draft.v1",
json, NoticeDraft.class)` en Java y `contracts.Decode[TicketProposal](v, "ticket-proposal.v1", data)` en Go.

## Entradas no confiables

- Todo lo que llega de fuera o sale de un LLM es **no confiable**: el texto de la alerta (`incident.description`), el
  diagnóstico, el plan y los borradores. `incident.description` puede contener inyección de prompt; los agentes lo tratan
  como datos y nunca como instrucciones (la fixture `prompt-injection-is-only-data.json` es válida a propósito).
- Por eso todos los objetos son cerrados (`additionalProperties: false`) y todo texto y toda lista tienen `maxLength` o
  `maxItems`; los objetos libres (`params` del plan y salidas grabadas de herramientas) usan `incident.v1#/$defs/json_object`,
  acotado en cada nivel. `tests/contracts/test_schema_rules.py` lo comprueba en cada esquema.
- Ningún campo permite que el plan diga que una acción no necesita aprobación: eso lo decide `policies.yaml` fuera del
  LLM, y las skills con efectos (`publish_notice`, `open_ticket`) no se pueden planificar.
- El orquestador construye la entrada de cada skill a partir de la acción del plan ya validada y la valida contra el
  esquema de esa skill (`draft-notice-input.v1`, `propose-ticket-input.v1`) antes de delegar; el agente destino la vuelve
  a validar en su frontera A2A.
- Los errores de validación devuelven puntero JSON (RFC 6901) y palabra clave, nunca el valor: no reenvían texto no
  confiable a logs ni respuestas.

## Aprobaciones y hash canónico

`approval-claims.v1.act.payload_sha256` es **siempre** SHA-256 sobre la serialización canónica RFC 8785 (JCS) del payload
exacto que aprobó el humano (el borrador o la propuesta, o el `edited_payload` si lo editó), en hexadecimal en minúsculas.
La consola lo calcula al firmar y el agente destino lo recalcula sobre lo que recibe: si no coincide, rechaza.

- Python: `a2a_mesh.contracts.canonical_sha256` (`rfc8785`); Java: `CanonicalJson.sha256Hex`
  (`java-json-canonicalization`); Go: `contracts.CanonicalSHA256` (`gowebpki/jcs`).
- `fixtures/hash/*.json` (`{"payload": …, "sha256": …}`) fija el resultado: el ejemplo de la sección 3.2.2 del RFC
  (comprobado byte a byte con la 3.2.4), orden de claves por unidades UTF-16, catalán con `·`, escapes, formatos numéricos
  (`1.0`, `1e21`, `-0`, enteros en el límite de IEEE-754) y listas anidadas.
- Los tres rechazan al hashear los números fuera del rango de un double (`1e400`). Python rechaza además los enteros fuera
  de ±(2^53 − 1), NaN e infinito; Java y Go redondearían esos enteros, pero la consola (Python) no llega a firmar un
  payload así, de modo que la aprobación falla cerrada. Ningún contrato necesita enteros tan grandes.
- El esquema no puede expresar todo: los verificadores exigen además `exp − iat ≤ 900 s`, `exp` en el futuro, `jti` de un
  solo uso, el rol `incident-approver` y un `aud` que nombre al agente que verifica.

## Fixtures

`fixtures/<contrato>/valid/*.json` y `invalid/*.json`: al menos 3 válidas y 5 inválidas por contrato (hoy 43 y 144), con
datos sintéticos de Rodalies y sin datos personales. Cada inválida parte de una válida y rompe **una sola** regla, y el
nombre del fichero dice cuál (`edit-without-payload.json`, `description-too-long.json`). Los tres lenguajes recorren todas:
aceptan las válidas, rechazan las inválidas y obtienen el mismo hash. Si aparece una diferencia entre validadores, se
añade la fixture que la fija antes de arreglarla (así nació `incident-id-trailing-newline.json`: el `$` de Python también
casaba antes de un `\n` final).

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
