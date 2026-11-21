# ADR-0005: Ejecución durable del diagnóstico en Temporal con un ejecutor propio del grafo

- Estado: Aceptada
- Fecha: 2026-11-21

## Contexto

La PR 6 hace durable el flujo de `diagnosis` ([ADR-0004](0004-agente-de-diagnostico-y-registro.md)): si el worker muere a
mitad de una incidencia, otro debe seguir desde el último nodo terminado sin volver a pagar tokens, una incidencia repetida
no puede abrir un segundo flujo y el estado de las tareas A2A tiene que sobrevivir a un reinicio del servidor. El diseño
(decisión 2) daba por hecho `temporalio-langgraph`: el grafo corre en el workflow y cada nodo es una actividad. Dentro de la
ventana de dos semanas solo hay la 0.1.0 (2026-10-07); la 1.0.0 salió el 2026-11-17. El grafo de la PR 5 ya se pensó para
esto: estado JSON, enrutado puro, ids de mensaje explícitos, sin checkpointer ni `interrupt()`.

Se compararon dos opciones con un spike (temporalio 1.35.0, servidor de pruebas del SDK y servidor de desarrollo):

- **(A) `temporalio-langgraph` 0.1.0** (`LangGraphPlugin`).
- **(B) Ejecutor propio**: el workflow recorre la misma topología, ejecuta cada función de nodo existente como actividad y
  usa la misma función de enrutado.

Evidencia de (A):

1. **No acepta el grafo de la PR 5.** `LangGraphPlugin(graphs=...)` falla al construirse: `ValueError: Cannot identify task
   build_graph.<locals>.gather_context: closures/local functions are not supported`. Los nodos tendrían que ser funciones de
   módulo, y sus dependencias (modelo, `mesh-tools`, registro, cliente A2A) no caben en el contexto de LangGraph, que viaja
   serializado en la entrada de la actividad: habría que pasarlas por variables globales del worker.
2. **Un enrutado síncrono cuelga el workflow.** LangGraph ejecuta las funciones de enrutado síncronas con
   `run_in_executor`, que el bucle de eventos del workflow no implementa (`NotImplementedError`): la tarea de workflow falla
   y se reintenta para siempre. `route_after_plan` tendría que ser `async`.
3. **Con esos dos cambios funciona**: en un grafo de juguete con la misma forma, matar el worker durante el segundo nodo dejó
   las llamadas en 1 (primer nodo), 2 (el nodo matado y su reintento), 1 y 1, y el `Replayer` reprodujo el historial de 29
   eventos sin error.
4. **Sandbox**: el plugin deja pasar sin aislar `langchain`, `langchain_core`, `langgraph`, `langsmith` y `numpy`.
5. **Madurez**: la propia biblioteca se declara experimental; la 0.1.0 es la primera versión y la 1.0.0 cambia la API y está
   fuera de la ventana.
6. **Delegación**: `delegate_drafts` es un nodo; para tener una actividad por acción con latidos que lleven el id de la
   tarea remota y reanudación con `GetTask`, el nodo tendría que llamar a la API de actividades de Temporal desde
   `graph.py` o partirse.
7. `mypy --strict` no es un obstáculo: los tipos del plugin pasan (los errores del spike eran del código del spike).

## Decisión

**(B): ejecutor propio.** `IncidentResponseWorkflow` (`a2a_mesh.diagnosis.workflow`, cola `diagnosis`) recorre
`gather_context → diagnose → plan_actions → [delegate_drafts] → report` llamando como actividades a las mismas funciones de
nodo (`nodes(deps)` de `graph.py`), decide con la misma `route_after_plan` y comparte con el grafo el bucle de delegación
(`delegate_all`), cuya llamada por acción es la actividad `delegate_notice`. El merge del estado usa los mismos reductores
que LangGraph (se leen de las anotaciones de `IncidentState`). El grafo de LangGraph sigue existiendo como ejecutor de
referencia en proceso (`InProcessRunner`) y un test ejecuta los cinco escenarios por los dos ejecutores y exige el mismo
estado final, el mismo libro de consumo y el mismo orden de pasos, de modo que la topología no puede divergir.

- **Ids y deduplicación**: el workflow es `incident-<sha256(incident_id)[:16]>` y se arranca con
  `id_conflict_policy=USE_EXISTING` y `id_reuse_policy=ALLOW_DUPLICATE_FAILED_ONLY`. Una incidencia repetida se adjunta al
  workflow en curso (señal `attach`: la nueva tarea A2A pasa a seguirlo; los seguidores viajan como ids, sin el mensaje,
  para que las cargas no crezcan) y, si ya terminó, la tarea se completa con su resultado; una ejecución fallida o
  cancelada se puede relanzar. La deduplicación dura lo que el namespace guarda el historial cerrado (72 h en
  `temporal-namespace`): pasado ese plazo el id queda libre y la misma incidencia abre una ejecución nueva, que vuelve a
  diagnosticar y a pedir borradores (los avisos siguen sin publicarse sin aprobación humana, y `comms` y `ops` deduplican
  por acción a partir de la PR 7–8).
- **Actividades**: los nodos laten cada 2 s (timeout de latido de 20 s, para detectar un worker muerto) y se reintentan con
  backoff si algo escapa del nodo; los fallos del LLM ya caen dentro del nodo en la alternativa determinista
  (ADR-0004) y un error de contrato se eleva como no reintentable. La delegación usa un `messageId` fijado por (workflow,
  acción), late con el id de la tarea remota y, al reintentar, primero hace `GetTask` sobre ese id y solo reenvía si `comms`
  no la conoce; el último de sus cuatro intentos informa la acción como fallida. El worker limita la retención de latidos
  del SDK a 1 s (por defecto, 0,8 × el timeout de latido: 16 s) y el primer latido periódico sale a los 2 s, así que el
  id de un envío rápido es el primer latido y llega al servidor en menos de un segundo: un worker muerto justo después del
  envío deja el id para el reintento. Si muere durante el envío
  (antes de conocer el id), el reintento reenvía el mismo `messageId` y `comms` responde con los borradores de la primera
  entrega sin volver a llamar al LLM (`RepeatedMessages`: últimos 256 mensajes en memoria, clave `messageId` + entrada;
  una repetición en curso espera a la primera). `propose_ticket` sigue pendiente (PR 7–8).
- **Estado en el workflow**: el estado, con el libro de presupuesto, vive en el workflow; el código del workflow es
  determinista (`workflow.now()`, sin E/S).
- **Tareas A2A en Postgres**: `SendMessage` valida, arranca o se adjunta al workflow y devuelve la tarea en `working` al
  instante. El almacén es el `DatabaseTaskStore` de `a2a-sdk` (SQLAlchemy async + asyncpg, base `mesh_diagnosis`) con
  escrituras monótonas: cada estado lleva `mesh.seq` (0 para el SDK, 1… para el workflow) y una escritura con secuencia menor
  que la guardada se descarta, así que los reintentos y las repeticiones de `publish_task_state` son idempotentes y un
  guardado tardío del SDK no hace retroceder la tarea. `GetTask` lee del almacén.
- **Worker** propio (`diagnosis-worker`, misma imagen) y Temporal Server 1.32.2 sobre Postgres con visibilidad SQL, sin
  Elasticsearch, en el mismo Compose. `MESH_FAULT_POINT` (`worker.after:<nodo>`, `delegation.after_send`) detiene el worker
  en un punto como si el proceso hubiera muerto; solo se admite con `MESH_ENV=local|test`.
- **Fin de la ejecución**: completada, fallida (error de contrato o reintentos agotados) o cancelada, el workflow publica
  el estado final a todos sus seguidores, también a los que se adjuntan mientras lo escribe. Una ejecución terminada a la
  fuerza (`terminate`) no ejecuta código y deja sus tareas en `working` hasta el reconciliador de la PR 14.
- **Revisión humana (PR 7)**: el hueco queda en el workflow entre `plan_actions`/`delegate_drafts` y `report`, donde un
  Update con validador esperará la aprobación.
- **Cambios del workflow**: el código que corre en el workflow es `workflow.py` y, de `graph.py`, `route_after_plan`,
  `delegate_all`, `_action` y `_PENDING_AGENT`; cambiar lo que deciden es cambiar el workflow. Los historiales de
  `tests/workflow/histories/` (cada escenario, plan sin acciones, tarea adjunta antes y a mitad, fallo por contrato y
  cancelación) se repiten en cada `make ci`. Un cambio que deja de repetirlos se hace con `workflow.patched("<id>")`: la
  rama nueva bajo `if workflow.patched(...)` y la vieja en el `else` mientras queden ejecuciones abiertas que la usaron;
  se graban historiales nuevos (`python -m tests.workflow.record_histories`) conservando los viejos, se despliega, y
  cuando ya no quedan ejecuciones abiertas de antes (o ha pasado la retención de 72 h) se cambia a
  `workflow.deprecate_patch("<id>")`, se borra la rama vieja y, en otro despliegue, la llamada.

## Alternativas

- **(A) `temporalio-langgraph` 0.1.0**: descartada por los puntos 1, 2, 4, 5 y 6. Habría obligado a reescribir los nodos
  como funciones de módulo con dependencias globales y el enrutado como `async`, a confiar en una 0.1.0 experimental que
  desactiva el sandbox para LangGraph y a meter Temporal dentro de `graph.py` para la delegación.
- **`temporalio-langgraph` 1.0.0 con excepción en `exclude-newer-package`**: no hacía falta, porque (B) cumple todo con
  código propio pequeño y versiones dentro de la ventana; se puede reconsiderar cuando madure.
- **Plan B del diseño (el grafo entero en una actividad)**: descartado: un worker muerto repetiría todos los nodos y sus
  tokens, justo lo que la PR debe evitar.
- **Notificaciones push en el almacén de base de datos**: `a2a-sdk` tiene `DatabasePushNotificationConfigStore`, pero no se
  activa todavía: hasta la PR 9 cualquier llamante sin autenticar podría registrar una URL y hacer que el agente la llame
  (SSRF), y las notificaciones saldrían de la actividad del worker, no del SDK. La tarjeta sigue con
  `push_notifications=false`; se activará con OAuth2 y una lista de URL permitidas.

## Consecuencias

- Matar el worker a mitad no repite nodos terminados: en `make resume-check` el worker se mata tras `diagnose` y la
  incidencia termina con `gather_context` y `diagnose` en el primer intento, `plan_actions` en el segundo (el primero se
  quedó parado antes de llamar al LLM), un solo juego de borradores y el mismo libro de cuatro llamadas al LLM que una
  ejecución sin cortes.
- El código del workflow y la topología del grafo se mantienen a la par por el test de equivalencia; los historiales
  grabados en `tests/workflow/histories/` (regenerados con `python -m tests.workflow.record_histories`) fallan en cuanto un
  cambio deja de ser determinista, y ese cambio necesitará versionado de workflows.
- El `ActiveTask` del SDK de cada tarea queda en memoria del servidor hasta su reinicio, porque el estado terminal lo
  escribe el workflow y no el ejecutor del SDK, y `a2a-sdk` 1.3.0 no ofrece una forma pública de soltarlo (solo un
  método privado del registro). Medido: unos 38 KB y dos tareas asyncio por tarea A2A (1000 tareas: +37 MiB con el
  almacén en memoria del test); con el límite de 320 MiB son miles de incidencias, y un reinicio lo limpia sin perder
  tareas. Seguimiento en `docs/progress.md`.
- Las escrituras del almacén se prueban en carrera contra el Postgres de `docker/versions.env` (los tests de SQLite
  usan `BEGIN IMMEDIATE`, porque SQLite ignora `FOR UPDATE`).
- El servidor de pruebas de Temporal (`temporal-test-server`, unos 85 MB) lo descarga el SDK en `.local/temporal`
  (`MESH_TEMPORAL_TEST_DIR`); la CI lo cachea por `uv.lock`.
- Las variables de las contraseñas (`TEMPORAL_DB_PASSWORD`, `TEMPORAL_VISIBILITY_DB_PASSWORD`,
  `MESH_DIAGNOSIS_DB_PASSWORD`) las genera `make bootstrap`; `docker/postgres/init.sh` solo actúa con el volumen vacío, así
  que cambiarlas exige recrear el volumen o hacer `ALTER ROLE`.
