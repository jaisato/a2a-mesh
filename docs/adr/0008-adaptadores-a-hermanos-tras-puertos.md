# ADR-0008: Adaptadores a los proyectos hermanos detrás de puertos, sin red por defecto

- Estado: Aceptada (PR 11 del plan, `feat/sibling-adapters`)
- Fecha: 2026-11-21

## Contexto

La malla consume tres proyectos hermanos del portafolio: P1 `rodalies-pulse` (incidencias y estado de la red), P2
`legacy-to-ai` (tickets de soporte) y P4 `pregunta-dades` (métricas por MCP). Son repositorios aparte, con su propio
ciclo y sus propias pilas de Docker, que no siempre están levantados, y algunos dependen de feeds o modelos externos. La
CI de la malla tiene que seguir siendo determinista, gratuita y sin red, y `make keys up check down` tiene que seguir
completando los cinco escenarios sin ningún hermano.

## Decisión

1. **Cada hermano entra por un puerto que ya existía.** P1 es otro `WorldProvider` de `mesh-tools`
   (`RodaliesPulseWorld`) y la fuente de `mesh-intake`; P2 es otra implementación de `TicketPort` en `ops`
   (`tickets.Legacy`); P4 son dos herramientas más de `mesh-tools` que solo existen con `MESH_P4_URL`. El grafo, el
   workflow, las políticas y los contratos no saben de dónde vienen los datos; la única cosa que cambia en un contrato es
   que `ticket-proposal.v1` rechaza títulos y descripciones en blanco, como P2.
2. **Sin red por defecto.** La configuración por defecto es la de siempre: el mundo grabado (solo `local` y `test`), el
   almacén de tickets propio y ninguna herramienta de P4. El perfil `siblings` (`compose.siblings.yaml`) es opcional y
   solo cambia variables de entorno, secretos, una red y dos servicios añadidos (`mesh-intake` y `siblings-relay`); no publica
   ningún puerto.
3. **Los hermanos nunca son necesarios para la CI.** Los adaptadores se prueban contra dobles derivados del código fuente,
   las especificaciones y los tests de cada hermano (cada doble cita sus ficheros): un `httptest` que reproduce la
   semántica de P2 (idempotencia por clave y contenido, 409, 404, 401), un P1 con las filas reales de sus marts y un P4
   MCP en proceso con sus cabeceras y respuestas. El contrato compartido de `TicketPort` corre igual contra memoria,
   Postgres y P2. `make siblings-check` es la verificación de extremo a extremo, manual: sondea a los hermanos solo con
   lecturas, se salta la comprobación (código 0) si alguno no está, y la CI no lo ejecuta.
4. **Fallar cerrado y en silencio hacia el LLM.** Cada respuesta de un hermano se valida (tipos, enumeraciones,
   longitudes, tamaño, sin redirecciones, con tiempo máximo) y cualquier sorpresa es un error con un código fijo; el texto
   de un hermano nunca llega al LLM salvo los avisos de P1, recortados y marcados como no confiables, y las respuestas de
   P4, resumidas.
5. **Los secretos son ficheros.** El token de servicio de P2 y el de P4 se montan como secretos de Compose desde
   `.local/siblings/` (0600, fuera de git); nunca se registran. P4 lee el suyo en cada llamada detrás de `TokenSource`,
   para que la PR 9 cambie la fuente por credenciales de cliente de Keycloak sin tocar el adaptador.
6. **La regla del `jti` se queda en la malla.** P2 solo guarda el SHA-256 de la aprobación, así que `ops` liga el `jti` al
   payload en su propio almacén (`legacy_used_jti`) antes de llamar a P2, con la misma regla que el almacén interno.
7. **El puente de red es explícito y por lista.** Los hermanos escuchan solo en el `127.0.0.1` del equipo. En lugar de
   cambiar su configuración o unir la malla a sus redes de Docker (con colisiones de nombres como `postgres`), el perfil
   crea la red `siblings` (`10.217.61.0/29`, fuera de los rangos por defecto de Docker y de la NAT de WSL) con
   direcciones fijas para `ops-agent`, `mesh-tools` y `mesh-intake`, y `siblings-relay`, en la red del equipo, escucha
   solo en su puerta de enlace (`10.217.61.1`) y reenvía al mismo puerto de `127.0.0.1` solo si el origen está
   permitido para ese puerto: `ops-agent` → 18081 (P2), `mesh-tools` → 18084 (P4) y 18085 (P1), `mesh-intake` → 18085.
   Como mucho 32 conexiones a la vez y 120 s sin tráfico; cualquier otra dirección de escucha u origen fuera de la red
   se rechaza al arrancar. La lista, no la dirección, es lo que para a los demás contenedores: todos pueden enrutar
   hasta una dirección del equipo.

## Alternativas

- **Levantar los hermanos en la CI de la malla.** Lenta, cara en minutos de Actions, dependiente de feeds externos y de
  la salud de otros repositorios: un fallo de P2 rompería la CI de la malla.
- **Unir los contenedores de la malla a las redes de los hermanos.** `ops-agent` resolvería `postgres` en la red de P2,
  y `docker compose up` fallaría cuando una red no existe.
- **`network_mode: host` para los servicios de la malla.** Perderían la red de Compose de la malla.
- **Escuchar en `docker0` (`host-gateway`) sin lista**, la primera versión de esta PR: cualquiera de los contenedores del
  equipo (hoy unos 40, de otros proyectos) llegaba a los puertos de los hermanos como si fuera `127.0.0.1`, incluido el
  `POST /oauth/demo-token` de P4, que no pide credenciales.
- **Sockets Unix en un volumen compartido** con cada contenedor que usa un hermano: más fuerte (sin TCP ni listas de
  direcciones), pero exige que los hermanos escuchen en un socket, y hoy ninguno lo ofrece. Es el paso siguiente si se
  quiere cerrar lo que el relé no protege.
- **Un proxy MCP aparte para P4 en el grafo.** `mesh-tools` ya es la puerta de herramientas de solo lectura; añadir P4
  ahí mantiene un único sitio donde se acotan argumentos y respuestas y un único tope de llamadas del grafo.

## Consecuencias

- La malla se puede demostrar con datos reales de los hermanos sin que la CI dependa de ellos; la verificación en vivo
  es un paso del usuario (`docs/integracion-hermanos.md`).
- P1 no tiene parámetros de límite: `/api/v1/incidents` y la puntualidad horaria devuelven todo su histórico. Medido sobre
  las filas de su *replay* en JSON compacto (como responde FastAPI), un aviso ocupa 349–382 bytes, así que el tope de
  4 MiB llega hacia los 11 500 avisos, y hacia los 7 300 con textos de Renfe más largos (unos 576 bytes por fila).
  Pasado ese punto `get_active_incidents` y `mesh-intake` fallan cerrado (`response_too_large`) hasta que P1 acepte
  `since`/`limit` (seguimiento en `docs/progress.md`); `get_line_status` no depende de esa ruta. Como los avisos de P1 no
  tienen fin, «activo» es «detectado en los últimos `MESH_RODALIES_MAX_AGE_MINUTES`» (720 por defecto).
- `find_similar_tickets` sigue vacío: P2 no ofrece búsqueda de tickets.
- Lo que el relé no protege: lo que corra dentro de `ops-agent`, `mesh-tools` o `mesh-intake` llega a sus hermanos (un
  `mesh-tools` comprometido podría pedir tokens de demostración a P4); cada conexión reenviada llega desde `127.0.0.1`,
  así que un hermano que confíe en el loopback confía en esos tres contenedores; y alguien con root en el equipo o con
  `NET_ADMIN` en la red `siblings` podría suplantar sus direcciones. P2 y P4 siguen exigiendo sus credenciales en sus
  rutas protegidas y P1 es de solo lectura.
- Solo puede haber un perfil `siblings` a la vez en el equipo: la subred y los puertos del relé son fijos.
