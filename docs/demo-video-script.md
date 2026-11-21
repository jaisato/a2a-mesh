# Guion del vídeo de demostración (3–5 minutos) — a2a-mesh

Objetivo: demostrar en **~4 minutos y 15 segundos** que **a2a-mesh** no es una demo de notebook, sino una plataforma multiagente A2A políglota (Python + Java + Go) con ejecución durable, aprobación humana criptográfica y trazabilidad sin fugas de datos.

## Preparación previa a la grabación (fuera de cámara)

1. Levanta la pila con observabilidad local (usa `MESH_CONSOLE_PORT=18187` si `18087` está ocupado):
   ```bash
   make bootstrap keys up-observability keycloak-users
   ```
2. Consulta la contraseña del usuario local `approver` en una terminal fuera de pantalla (nunca la muestres en cámara):
   ```bash
   grep '^MESH_APPROVER_PASSWORD=' .env.local
   ```
3. Prepara el entorno de la terminal de demostración (imprescindible exportar `MESH_UID` y `MESH_GID` para que los contenedores recreados sigan leyendo las claves `0600` locales de `.local/keys/`):
   ```bash
   export COMPOSE_PROJECT_NAME=a2a-mesh
   export MESH_UID=$(id -u)
   export MESH_GID=$(id -g)
   DEMO_COMPOSE=(docker compose --env-file docker/versions.env --env-file .env.local \
     -f compose.yaml -f compose.local.yaml -f compose.observability.yaml)
   ```
4. Ten abiertas tres pestañas/ventanas listas:
   - Ventana 1 (navegador principal): `http://127.0.0.1:18087/incidents` (sesión iniciada o pantalla de login de Keycloak lista) y una segunda pestaña en Jaeger `http://127.0.0.1:18091`.
   - Ventana 2 (navegador privado, sin sesión): `http://127.0.0.1:18087/avisos`.
   - Terminal dividida (fuente grande, con las variables del paso 3 ya exportadas): lista para `"${DEMO_COMPOSE[@]}" ps`, `kill`, `up --detach --no-deps --wait` y `make audit-chain-verify`.

---

## Escaleta escena por escena (~4:15)

### Escena 1 — El problema y la arquitectura en 35 segundos (`0:00 – 0:35`)
- **En pantalla**: diagrama Mermaid de [`docs/architecture.md`](architecture.md) o diapositiva con los 3 agentes y sus lenguajes.
- **Narración**:
  > «En empresa, los agentes los construyen equipos distintos en stacks distintos, y ningún equipo serio deja que un LLM publique avisos o abra tickets sin supervisión. **a2a-mesh** resuelve incidencias ferroviarias de Rodalies coordinando tres agentes A2A v1.0: diagnóstico en **Python/LangGraph** sobre **Temporal**, comunicación al viajero en **Java 25/Spring AI** y operaciones deterministas en **Go**. Todo efecto lateral exige doble credencial: token de servicio OAuth2 de Keycloak y una aprobación humana JWS ES256 ligada al hash exacto del payload.»

### Escena 2 — Lanzar una incidencia desde la consola HITL (`0:35 – 1:20`)
- **En pantalla**: consola en `http://127.0.0.1:18087/incidents` (login OIDC + PKCE contra Keycloak como `approver`).
- **Acciones**:
  1. Selecciona el escenario real grabado `renfe-r1-infrastructure` (aviso GTFS-RT `AVISO_525812` en la línea R1) y pulsa **Lanzar diagnóstico**.
  2. Muestra la página de detalle con la línea temporal actualizándose en vivo por SSE (`working`) hasta llegar a **Esperando revisión** con borradores `ca`/`es` y propuesta de ticket.
- **Narración**:
  > «La consola autentica al operador por OIDC con PKCE en Keycloak, obtiene un token `client_credentials` con scope `a2a:diagnose_incident` y abre una tarea A2A en `diagnosis-agent`. Detrás, Temporal arranca `IncidentResponseWorkflow` con payloads cifrados en AES-256-GCM.»

### Escena 3 — Matar dos agentes a mitad de tarea y verlos reanudarse (`1:20 – 2:25`)
- **En pantalla**: terminal junto al navegador; vuelve a `/incidents` y lanza el escenario `renfe-r2n-airport-catenary` (avería grave de catenaria en `R2N`, que exige avisos `ca`/`es`/`en` en `comms-agent` y una propuesta de ticket `P1` en `ops-agent`).
- **Acciones**:
  1. Inmediatamente tras pulsar **Lanzar diagnóstico**, ejecuta en la terminal:
     ```bash
     "${DEMO_COMPOSE[@]}" kill diagnosis-worker comms-agent
     ```
  2. Muestra el estado caído (`Exited 137`) de ambos servicios:
     ```bash
     "${DEMO_COMPOSE[@]}" ps diagnosis-worker comms-agent
     ```
  3. Reincorpóralos sin tocar el navegador:
     ```bash
     "${DEMO_COMPOSE[@]}" up --detach --no-deps --wait diagnosis-worker comms-agent
     ```
  4. Vuelve al navegador: la incidencia `renfe-r2n-airport-catenary` avanza sola a **Esperando revisión** (`TASK_STATE_INPUT_REQUIRED`) con los borradores en `ca`, `es` y `en` (política de `R2N`) y la propuesta de ticket `P1` de `ops-agent`.
- **Narración**:
  > «Acabamos de lanzar `SIGKILL` al worker de Temporal y al agente Java en mitad de la incidencia. Al volver a arrancar, Temporal reanuda el workflow desde el historial sin repetir los nodos LLM ya pagados, y `comms-agent` recupera sus borradores desde Postgres (`drafted_messages`) por `(message_id, input_sha256)`. Ninguna llamada al LLM se paga dos veces y la tarea llega intacta a revisión humana.»

### Escena 4 — Aprobación humana firmada, edición, tablón público y auditoría (`2:25 – 3:25`)
- **En pantalla**: formulario de revisión en la consola → ventana privada `/avisos` → terminal `make audit-chain-verify`.
- **Acciones**:
  1. En la bandeja de revisión de `renfe-r2n-airport-catenary`:
     - En el aviso en catalán, elige la opción **Editar y aprobar**, edita el título (manteniendo la mención `R2N`) y pulsa **Enviar decisión**.
     - En los avisos `es` y `en` y en la propuesta de ticket `P1`, elige **Aprobar** y pulsa **Enviar decisión**.
  2. Muestra cómo la tarea pasa a **Completada** (`TASK_STATE_COMPLETED`) y muestra los identificadores del aviso publicado y del ticket abierto.
  3. Cambia a la ventana privada (sin login) en `http://127.0.0.1:18087/avisos`: el aviso editado aparece al instante con la etiqueta obligatoria de transparencia del **art. 50 del Reglamento de IA**, y sin ningún enlace inyectado.
  4. En terminal, ejecuta:
     ```bash
     make audit-chain-verify
     ```
- **Narración**:
  > «Al pulsar **Enviar decisión**, la consola reconstruye el payload en servidor, calcula su SHA-256 canónico RFC 8785 y acuña un JWS ES256 con caducidad de 10 minutos y `jti` de un solo uso. Primero lo verifica el validador del Update en Temporal y después vuelve a verificarlo el propio agente destino (`comms` en Java u `ops` en Go) antes de escribir en Postgres. El tablón `/avisos` es público, conserva la etiqueta del art. 50 y toda la sesión queda sellada en una cadena SHA-256 verificable con triggers de inmutabilidad.»

### Escena 5 — Una sola traza distribuida y cierre con cifras medidas (`3:25 – 4:15`)
- **En pantalla**: Jaeger UI (`http://127.0.0.1:18091`) → tabla de métricas del `README.md`.
- **Acciones**:
  1. En Jaeger, selecciona el servicio **`mesh-console`**, pulsa **Find Traces** y abre la traza más reciente de `renfe-r2n-airport-catenary`: señala los **6 servicios** (`mesh-console`, `mesh-diagnosis-agent`, `mesh-diagnosis-worker`, `mesh-tools`, `mesh-comms-agent`, `mesh-ops-agent`) enlazados por W3C `traceparent` en una sola traza continua (como referencia automatizada, `make trace-check` verifica los 5 servicios internos desde `mesh-diagnosis-agent` con 93–94 spans).
  2. Expande un span `chat` o `publish_notice` para mostrar que solo contiene contadores de tokens, coste y códigos de resultado — **cero prompts, cero texto de incidencia y cero tokens JWT**.
  3. Cierra mostrando la tabla de métricas verificadas del `README.md`.
- **Narración**:
  > «En Jaeger vemos todo el recorrido en una sola traza continua a través de consola, Python, Temporal, MCP, Java y Go, sin una sola fuga de contenido sensible. Todo el sistema está respaldado por 40 escenarios de evaluación en CI al 100 %, 350 incidencias de caos con 10 `SIGKILL` y 0 duplicados, conformidad A2A TCK en los tres agentes y un consumo en producción de ~1,6 GiB de RAM en reposo.»

## Limpieza tras grabar

```bash
make down-observability
```
