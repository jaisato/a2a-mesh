# Agentes que no duplican efectos ni actúan sin permiso: HITL durable con Temporal y doble credencial criptográfica

*Borrador de artículo técnico — serie **a2a-mesh** (Proyecto 6 del portfolio).*

La principal razón por la que los agentes con efectos laterales no llegan a producción no es la calidad del modelo: es la **falta de garantías ante fallos y la falta de control sobre las acciones irreversibles**. Cuando un agente redacta avisos públicos a viajeros y abre tickets de operaciones, dos preguntas deciden si el sistema es desplegable o un riesgo inaceptable:

1. *¿Qué pasa si un proceso muere con `SIGKILL` a mitad del flujo o en medio de una llamada de red?*
2. *¿Qué impide que una inyección de prompt —o incluso un orquestador comprometido— publique un aviso o abra un ticket sin que un humano haya aprobado exactamente ese contenido?*

En [**a2a-mesh**](../../README.md) respondimos a ambas preguntas con una arquitectura de tres capas: **ejecución durable con Temporal + Update validado**, **doble credencial criptográfica verificada en el agente destino** e **idempotencia durable en cada base de datos**, verificada con una suite de caos de **7 escenarios × 50 incidencias = 350 incidencias reales**.

---

## 1. Por qué no usamos un wrapper mágico de LangGraph sobre Temporal

Nuestro primer instinto fue evaluar `temporalio-langgraph` (`0.1.0`) para ejecutar el grafo de diagnóstico directamente en Temporal. Un spike de 24 horas lo descartó con evidencia concreta ([ADR-0005](../adr/0005-ejecucion-durable-en-temporal.md)):
- No aceptaba nodos definidos como closures con dependencias inyectadas.
- Un enrutado síncrono colgaba el workflow con `NotImplementedError`.
- Desactivaba el sandbox determinista de Temporal para todo el grafo.

En su lugar construimos `IncidentResponseWorkflow`: un workflow Temporal explícito y 100 % determinista que ejecuta **exactamente las mismas funciones puras de nodo y el mismo enrutado (`route_after_plan`)** que el grafo LangGraph. Un test de equivalencia garantiza que ambos producen el mismo estado final, el mismo libro de tokens y el mismo orden de pasos, y **16 historiales grabados** se rejuegan en cada `make ci` para impedir cambios no deterministas.

```mermaid
flowchart LR
    A["SendMessage<br/>(diagnose_incident)"] --> B["Temporal Workflow<br/>incident-&lt;sha256[:16]&gt;"]
    B --> C["Actividades LLM/MCP<br/>(gather → diagnose → plan)"]
    C --> D["Delegación solo lectura<br/>draft_notice (Java)<br/>propose_ticket (Go)"]
    D --> E["TASK_STATE_INPUT_REQUIRED<br/>+ timers remind/escalate/expire"]
    E -- "Update review<br/>(validador síncrono)" --> F{"¿Aprobación ES256<br/>válida para el payload?"}
    F -- "No" --> G["Rechazo antes de entrar<br/>al historial"]
    F -- "Sí" --> H["side_effect<br/>OAuth2 RS256 + JWS ES256"]
    H --> I["comms-agent (Java)<br/>publish_notice"]
    H --> J["ops-agent (Go)<br/>open_ticket"]
```

---

## 2. Doble credencial: el orquestador nunca puede autoaprobarse

Un fallo clásico de diseño en sistemas HITL es que la consola guarde un booleano `approved = true` en su base de datos y le diga al agente «ejecuta». Si alguien compromete el orquestador o engaña al modelo con una inyección de prompt, nada impide invocar la skill con efectos laterales.

En **a2a-mesh**, `publish_notice` (Java) y `open_ticket` (Go) exigen **dos credenciales independientes** en cada petición:

1. **Identidad de servicio (OAuth2 `client_credentials`, RS256 de Keycloak)**: prueba *qué servicio llama* (`sub`), *a qué agente* (`aud = comms-agent` u `ops-agent`) y *con qué permiso mínimo* (`scope = a2a:publish_notice` o `a2a:open_ticket`).
2. **Aprobación humana firmada (JWS ES256 de la consola)**: solo el proceso `console` tiene acceso a la clave privada `.pem` tras el login OIDC + PKCE del humano con rol `incident-approver`. La consola lo emite con `10 min` de vida (`600 s`, `MESH_APPROVAL_TTL_SECONDS`) y los verificadores imponen un techo duro de `15 min` (`exp - iat <= 900 s`), lleva un `jti` único y **liga el SHA-256 canónico (RFC 8785 / JCS) del payload exacto** que el humano aprobó o editó.

### La regla clave del `jti` y las reentregas caducadas

Dos detalles sutiles que aprendimos durante las revisiones adversariales:

- **Un `jti` liga un payload, no «un único intento HTTP»**: si un `SIGKILL` corta la respuesta tras escribir en Postgres y Temporal reintenta la actividad, el mismo `jti` con el **mismo `payload_sha256`** devuelve el resultado ya guardado (idempotencia). El mismo `jti` con cualquier otro payload se rechaza (`approval_jti_reused`) y deshace la transacción.
- **Reentrega tras caducar el token**: si el corte duró más de 10 minutos y el reintento llega con `approval_expired` como *único* error (firma, `kid`, audiencia, rol, skill, acción, incidencia y hash del payload siguen siendo válidos), el agente consulta en solo lectura `used_jti`: si ese `jti` ya ejecutó exactamente ese payload, devuelve el primer resultado; si nunca se ejecutó, rechaza con `approval_expired`. Un token caducado nunca autoriza un efecto nuevo, pero tampoco marca como fallido un efecto que sí ocurrió.

Además, el workflow usa un **Temporal Update con `@review.validator`**: cualquier aprobación manipulada, caducada o que altere la etiqueta obligatoria del art. 50 del Reglamento de IA se rechaza **antes de escribir un solo evento en el historial de Temporal**. Y si nadie responde, los temporizadores durables recuerdan, escalan y al vencer el plazo cancelan las acciones pendientes — **nunca hay autoaprobación**.

---

## 3. Las seis capas que hacen imposible duplicar o perder una tarea

La durabilidad no viene de una sola pieza; viene de alinear seis mecanismos complementarios:

1. **Deduplicación de incidencias en Temporal**: `workflow_id = incident-<sha256(incident_id)[:16]>` con `USE_EXISTING` y `ALLOW_DUPLICATE_FAILED_ONLY`. Dos alertas repetidas siguen el mismo workflow.
2. **Payloads cifrados en cliente (`AesGcmPayloadCodec`)**: el historial de Temporal en Postgres almacena únicamente `binary/encrypted` con nonce de 96 bits y rotación sin caída (`MESH_TEMPORAL_CODEC_LEGACY_KEYS`).
3. **Estado A2A monótono + reconciliador**: `TaskStateStore` en `mesh_diagnosis` aplica `mesh.seq` bajo `SELECT ... FOR UPDATE` e impide resucitar estados terminales (`COMPLETED`, `FAILED`, `CANCELED`, `REJECTED`) aunque llegue tarde una actividad retrasada. Si un operador termina un workflow a la fuerza, `mesh-reconcile` (`make reconcile`) avanza atómicamente todas las tareas atascadas a estado terminal sin ejecutar efectos laterales.
4. **Idempotencia durable de borradores (`mesh_comms.drafted_messages`)**: `PostgresNoticeStore` persiste `(message_id, input_sha256) → drafts_json`. Si `comms-agent` muere y reinicia entre el primer envío y el reintento de Temporal, devuelve los mismos borradores con **0 llamadas extra al LLM**.
5. **Transacciones `READ COMMITTED` con `ON CONFLICT DO NOTHING`**: tanto `mesh_comms.published_notices` (`PRIMARY KEY (notice_id)`) como `mesh_ops.tickets` (`UNIQUE (external_ref)`) escriben el efecto y `used_jti` en una sola transacción. En tests de concurrencia, 16 entregas paralelas producen exactamente 1 ticket.
6. **Delegación reanudable por `GetTask`**: antes de reenviar un efecto lateral, el worker consulta el `task_id` remoto guardado en el último `heartbeat` de Temporal.

---

## 4. Caos en vivo: 350 incidencias, 10 `SIGKILL` y el bug real que encontró

Para validar que esto no era teoría, construimos `make chaos`: **7 escenarios de fallo × 50 incidencias = 350 incidencias** contra la pila completa de Compose con OAuth2 real y cifrado Temporal activo (`docs/resilience.md`).

| Escenario | Qué se mata / inyecta | Recuperadas | Avisos (dup) | Tickets (dup) | Workflows abiertos |
|---|---|---:|---:|---:|---:|
| `worker-after-diagnose` | `SIGKILL` a `diagnosis-worker` tras diagnóstico | 50 / 50 | 120 (0) | 20 (0) | 0 |
| `worker-during-review` | `SIGKILL` a `diagnosis-worker` durante espera HITL | 50 / 50 | 120 (0) | 20 (0) | 0 |
| `worker-mid-side-effects` | `SIGKILL` a `diagnosis-worker` en mitad de efectos | 50 / 50 | 120 (0) | 20 (0) | 0 |
| `comms-kill-mid-draft-and-publish` | 3× `SIGKILL` a `comms-agent` + prueba de replay durable | 50 / 50 | 120 (0) | 20 (0) | 0 |
| `ops-kill-mid-ticket` | 2× `SIGKILL` a `ops-agent` en propuesta y apertura | 50 / 50 | 120 (0) | 20 (0) | 0 |
| `diagnosis-and-tools-kill` | `SIGKILL` simultáneo a `diagnosis-agent` + `mesh-tools` | 50 / 50 | 120 (0) | 20 (0) | 0 |
| `force-terminate-and-reconcile` | 50 terminaciones forzadas en Temporal + `mesh-reconcile` | 50 / 50 | 0 (0) | 0 (0) | 0 |
| **Total** | **10 `SIGKILL` + 50 terminaciones forzadas (251,1 s)** | **350 / 350 (100 %)** | **720 (0)** | **120 (0)** | **0** |

### El bug real que solo apareció al endurecer el caos

En la primera versión del arnés comprobábamos que las tareas acabaran `TASK_STATE_COMPLETED` y que no hubiera duplicados. Durante la revisión adversarial endurecimos el arnés para exigir también **completitud exacta de efectos laterales** (`published_notices == expected_notices` y `incident-report.v2` con `outcome == "completed"`).

Al instante saltó un fallo real en lotes cortos matando `comms-agent`: `DELEGATION_ATTEMPTS = 4` con backoff exponencial (`2 + 4 + 8 = 14 s`) agotaba todos los reintentos justo **un segundo antes** de que Spring Boot 4 terminara su arranque en frío (~15 s), degradando silenciosamente el informe a `outcome = "partial"` sin borradores. Subir `DELEGATION_ATTEMPTS` a `6` (~60 s de ventana total, 100 % compatible con los 16 historiales de replay) cerró el fallo de raíz.

Esa sola captura justificó toda la inversión en pruebas de caos con aserciones de completitud y no solo de ausencia de errores.
