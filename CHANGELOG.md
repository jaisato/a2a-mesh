# Changelog

Todos los cambios relevantes de este proyecto se documentan aquí. El formato sigue
[Keep a Changelog](https://keepachangelog.com/es-ES/1.1.0/) y el proyecto usa [versionado semántico](https://semver.org/lang/es/).

## [Unreleased]

### Added

- Paquete Python `a2a_mesh` (3.13, uv, hatchling) con los subpaquetes del plan y su responsabilidad documentada;
  ruff, `mypy --strict`, contratos de import-linter, pytest con cobertura de ramas ≥ 85 %, hypothesis y pip-audit.
- `services/comms-agent`: proyecto Maven con Spring Boot 4.1.2 y Java 25 que solo expone la salud de actuator y valida
  la identidad del agente; Spotless (google-java-format) y JaCoCo de ramas ≥ 0,85.
- `services/ops-agent`: módulo Go 1.27 sin dependencias con `/healthz`, apagado ordenado y cobertura ≥ 85 % comprobada
  por `scripts/check-go-coverage.py`.
- Toolchains de Java y Go en contenedores fijados por digest (`scripts/test-java.sh`, `scripts/test-go.sh`) con las
  referencias en `docker/versions.env`.
- `Makefile` con `bootstrap`, `lint`, `test`, `audit` y `ci`; `scripts/bootstrap.sh` crea `.env.local` (0600).
- `.pre-commit-config.yaml` con gitleaks, ruff y comprobaciones básicas fijadas por SHA.
- Documentación: plan aprobado, progreso, especificación de diseño, ADR-0001 (A2A, MCP y Temporal), `AGENTS.md`,
  `CONTRIBUTING.md` y plantilla de PR.
