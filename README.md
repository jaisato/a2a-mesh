# a2a-mesh

Sistema multiagente A2A políglota con ejecución durable para gestionar incidencias de Rodalies: un agente de
diagnóstico en Python/LangGraph orquestado con Temporal, uno de comunicación al viajero en Java/Spring AI y uno de
operaciones en Go, con aprobación humana de todo efecto lateral.

**Estado: en construcción.** Hoy solo existen las fundaciones (PR 1): el paquete Python con sus fronteras, el servicio
Java `comms-agent` y el servicio Go `ops-agent`, que únicamente exponen su salud, y las puertas de calidad de los tres
lenguajes. Lo que falta y el orden en que llega están en el plan.

- Plan aprobado: [`docs/plan.md`](docs/plan.md) · progreso con evidencia: [`docs/progress.md`](docs/progress.md)
- Diseño: [`docs/design/2026-11-20-a2a-mesh-design.md`](docs/design/2026-11-20-a2a-mesh-design.md)
- Decisión de arquitectura: [ADR-0001 — A2A entre agentes, MCP para herramientas y Temporal dentro del orquestador](docs/adr/0001-a2a-entre-agentes-mcp-herramientas-temporal-orquestador.md)

## Arranque local

Requisitos: [uv](https://docs.astral.sh/uv/) 0.13, Docker, git y python3. No hace falta JDK, Maven ni Go en el host: Maven
(Temurin 25) y Go 1.27.4 corren en contenedores fijados por digest en [`docker/versions.env`](docker/versions.env).

```bash
make bootstrap   # crea .env.local (0600) y .local/keys/ sin imprimir secretos
make ci          # lint, tests de Python, Java y Go y repo-checks (gitleaks + pre-commit), lo mismo que la CI
make audit       # pip-audit sobre uv.lock y govulncheck
```

Estructura: `src/a2a_mesh/` (Python), `services/comms-agent/` (Java), `services/ops-agent/` (Go), `scripts/` y `docs/`.
Las reglas para agentes de código y colaboradores están en [`AGENTS.md`](AGENTS.md) y
[`CONTRIBUTING.md`](CONTRIBUTING.md).

## Licencia

[MIT](LICENSE).
