# Changelog

Todos los cambios relevantes de este proyecto se documentan aquí. El formato sigue
[Keep a Changelog](https://keepachangelog.com/es-ES/1.1.0/) y el proyecto usa [versionado semántico](https://semver.org/lang/es/).

## [Unreleased]

### Added

- `.github/workflows/ci.yml`: jobs `python`, `java` y `go` filtrados por ruta (`dorny/paths-filter`), `audit` cuando
  cambian dependencias, `repo-checks` siempre y `ci-ok` como único check obligatorio; acciones fijadas por SHA,
  `permissions: {}`, concurrency con cancelación y `timeout-minutes`.
- `.github/dependabot.yml`: actualizaciones mensuales agrupadas por ecosistema (uv, Maven, Go, GitHub Actions) con 14
  días de espera.
- `scripts/lint-workflows.sh`: actionlint fijado por digest dentro de `make repo-checks`.


- Paquete Python `a2a_mesh` (3.13, uv, hatchling) con los subpaquetes del plan y su responsabilidad documentada;
  ruff, `mypy --strict`, contratos de import-linter, pytest con cobertura de ramas ≥ 85 %, hypothesis y pip-audit.
- `services/comms-agent`: proyecto Maven con Spring Boot 4.1.2 y Java 25 que solo expone la salud de actuator y valida
  la identidad del agente; Spotless (google-java-format) y JaCoCo de líneas y ramas ≥ 0,85.
- `services/ops-agent`: módulo Go 1.27 sin dependencias con `/healthz`, apagado ordenado (8 s de drenaje; una segunda
  señal lo mata) y cobertura ≥ 85 % comprobada por `scripts/check-go-coverage.py`.
- Toolchains de Java y Go en contenedores fijados por digest (`scripts/test-java.sh`, `scripts/test-go.sh`) con las
  referencias en `docker/versions.env`.
- `Makefile` con `bootstrap`, `lint`, `test`, `audit`, `repo-checks` y `ci`; `scripts/bootstrap.sh` crea `.env.local`
  (0600), falla si una clave existe vacía y funciona sin `flock`.
- `make repo-checks`: gitleaks fijado por digest sobre todo el historial (`scripts/scan-secrets.sh`, también en
  worktrees) y los hooks de `.pre-commit-config.yaml` (ruff y comprobaciones básicas) con pre-commit fijado en `uv.lock`.
- Documentación: plan aprobado, progreso, especificación de diseño, ADR-0001 (A2A, MCP y Temporal), `AGENTS.md`,
  `CONTRIBUTING.md` y plantilla de PR.

### Changed

- `scripts/scan-secrets.sh` recorre el historial completo de `HEAD` en vez de todas las refs locales (local y CI
  escanean lo mismo) y se niega a correr en un clon superficial.
- Regla de dos semanas como ventana móvil (`exclude-newer = "14 days"`): el lock guarda el intervalo, no una fecha.
