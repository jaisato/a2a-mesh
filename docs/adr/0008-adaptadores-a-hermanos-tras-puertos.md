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
   solo cambia variables de entorno, secretos y dos servicios añadidos (`mesh-intake` y `siblings-relay`); no publica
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
7. **El puente de red es explícito.** Los hermanos escuchan solo en el `127.0.0.1` del equipo. En lugar de cambiar su
   configuración o unir la malla a sus redes de Docker (con colisiones de nombres como `postgres`), `siblings-relay`
   escucha solo en la dirección de `host-gateway` y reenvía al mismo puerto de `127.0.0.1`.

## Alternativas

- **Levantar los hermanos en la CI de la malla.** Lenta, cara en minutos de Actions, dependiente de feeds externos y de
  la salud de otros repositorios: un fallo de P2 rompería la CI de la malla.
- **Unir los contenedores de la malla a las redes de los hermanos.** `ops-agent` resolvería `postgres` en la red de P2,
  y `docker compose up` fallaría cuando una red no existe.
- **`network_mode: host` para los servicios de la malla.** Perderían la red de Compose de la malla.
- **Un proxy MCP aparte para P4 en el grafo.** `mesh-tools` ya es la puerta de herramientas de solo lectura; añadir P4
  ahí mantiene un único sitio donde se acotan argumentos y respuestas y un único tope de llamadas del grafo.

## Consecuencias

- La malla se puede demostrar con datos reales de los hermanos sin que la CI dependa de ellos; la verificación en vivo
  es un paso del usuario (`docs/integracion-hermanos.md`).
- P1 no tiene parámetros de límite: `/api/v1/incidents` y la puntualidad horaria devuelven todo su histórico, y pasado
  el tope de 4 MiB el mundo vivo falla cerrado hasta que P1 pagine o acote esas rutas.
- `find_similar_tickets` sigue vacío: P2 no ofrece búsqueda de tickets.
- `siblings-relay` deja los puertos de los hermanos accesibles a los contenedores del equipo en la dirección de
  `docker0`, no a la red local; los hermanos siguen exigiendo sus credenciales (P2 y P4) y P1 es de solo lectura.
