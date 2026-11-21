# a2a-mesh

Sistema multiagente A2A políglota con ejecución durable para gestionar incidencias de Rodalies: un agente de
diagnóstico en Python/LangGraph orquestado con Temporal, uno de comunicación al viajero en Java/Spring AI y uno de
operaciones en Go, con aprobación humana de todo efecto lateral.

**Estado: en construcción.** Hoy funcionan, en Compose, el agente de diagnóstico (servidor A2A en Python con un grafo
LangGraph, herramientas MCP de solo lectura sobre datos grabados y un registro que solo admite tarjetas firmadas por claves
fijadas), `comms-agent` (servidor A2A en Java que redacta avisos ca/es/en) y `ops-agent` (servidor A2A en Go que propone
tickets y solo los abre con una aprobación firmada); una incidencia corre como workflow durable de Temporal sobre Postgres
y termina en diagnóstico, plan filtrado por la política y borradores de aviso. Todavía no hay consola ni delegación de
tickets desde el orquestador: lo que falta y el orden en que llega están en el plan.

- Plan aprobado: [`docs/plan.md`](docs/plan.md) · progreso con evidencia: [`docs/progress.md`](docs/progress.md)
- Diseño: [`docs/design/2026-11-20-a2a-mesh-design.md`](docs/design/2026-11-20-a2a-mesh-design.md)
- Arquitectura actual: [`docs/architecture.md`](docs/architecture.md)
- Decisiones: [ADR-0001 — A2A entre agentes, MCP para herramientas y Temporal dentro del orquestador](docs/adr/0001-a2a-entre-agentes-mcp-herramientas-temporal-orquestador.md),
  [ADR-0003 — servidor A2A de `comms`](docs/adr/0003-servidor-a2a-java.md),
  [ADR-0004 — agente de diagnóstico y registro con claves fijadas](docs/adr/0004-agente-de-diagnostico-y-registro.md),
  [ADR-0005 — ejecución durable en Temporal](docs/adr/0005-ejecucion-durable-en-temporal.md) y
  [ADR-0008 — adaptadores a los proyectos hermanos, sin red por defecto](docs/adr/0008-adaptadores-a-hermanos-tras-puertos.md)

## Arranque local

Requisitos: [uv](https://docs.astral.sh/uv/) 0.13, Docker, git y python3. No hace falta JDK, Maven ni Go en el host: Maven
(Temurin 25) y Go 1.27.4 corren en contenedores fijados por digest en [`docker/versions.env`](docker/versions.env).

```bash
make bootstrap keys up check   # estado local, claves y fichero de confianza, stack en Compose y prueba de humo
make resume-check              # mata el worker de Temporal a mitad de una incidencia y comprueba que termina igual
make down                      # para el stack (los datos de Postgres quedan en el volumen postgres-data)
```

- `make bootstrap` crea `.env.local` (0600) con una contraseña por usuario de Postgres y `.local/keys/` sin imprimir
  secretos; `make keys`, una clave ES256 por agente y `.local/keys/trust.json` con sus huellas RFC 7638 fijadas.
- `make up` construye y arranca Postgres, Temporal Server con su UI en <http://127.0.0.1:18088>, `diagnosis-agent`
  (127.0.0.1:18092) y su worker, `mesh-tools` (127.0.0.1:18093) y `comms-agent` (127.0.0.1:18301) con LLM dobles
  deterministas, sin red ni coste; para un LLM real, pon los `MESH_LLM_*` de [`.env.example`](.env.example) en `.env.local`.
- `make check` verifica las tarjetas firmadas y manda las cinco incidencias de `evals/scenarios/` a `diagnosis-agent`, que
  las ejecuta como workflows de Temporal (cada una visible en la UI) y delega los borradores en el `comms-agent` real.
- `make up-siblings siblings-check` conecta la malla con rodalies-pulse (P1), legacy-to-ai (P2) y pregunta-dades (P4)
  levantados en este equipo; los pasos están en [`docs/integracion-hermanos.md`](docs/integracion-hermanos.md). Sin el
  perfil, nada sale a la red.
- Rotar la clave de un agente: borra `.local/keys/<agente>.pem` y ejecuta `make keys down up` (regenera la clave y
  `trust.json`; los contenedores en marcha conservan el secreto viejo y el registro lee la confianza al arrancar, ver
  [ADR-0004](docs/adr/0004-agente-de-diagnostico-y-registro.md)).

```bash
make ci          # lint, tests de Python, Java y Go y repo-checks (gitleaks + pre-commit), lo mismo que la CI
make audit       # pip-audit sobre uv.lock y govulncheck
```

Estructura: `src/a2a_mesh/` (Python), `services/comms-agent/` (Java), `services/ops-agent/` (Go), `scripts/` y `docs/`.
Las reglas para agentes de código y colaboradores están en [`AGENTS.md`](AGENTS.md) y
[`CONTRIBUTING.md`](CONTRIBUTING.md).

## Licencia

[MIT](LICENSE).
