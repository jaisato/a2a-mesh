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
- Contratos JSON Schema 2020-12 en `contracts/` (incidencia, diagnóstico, plan de acciones, entradas de
  `diagnose_incident`, `draft_notice` y `propose_ticket`, borrador de aviso, propuesta y referencia de ticket, decisión de
  revisión, claims de aprobación, consumo y escenario de evals) con objetos cerrados, textos, listas y números acotados,
  objetos libres de 4 niveles como máximo y marcas de tiempo RFC 3339 fijadas por patrón; 44 fixtures válidas, 159
  inválidas (una regla por fichero), 18 vectores de hash RFC 8785 (10 que los tres lenguajes deben rechazar) y 16
  documentos para las reglas del parser.
- Un parser estricto común en los tres lenguajes antes de validar y de hashear (128 KiB, UTF-8 estricto, 32 niveles,
  literales de 100 caracteres, números exactos, sin sustitutos sin pareja, sin claves duplicadas, un solo valor), y
  validación, hash JCS + SHA-256 y tipos sobre las mismas fixtures: `a2a_mesh.contracts`
  (`jsonschema`, `rfc8785`, dataclasses), `com.jasato.mesh.comms.contracts` (networknt 3.0.9, records, esquemas copiados
  en el build) e `internal/contracts` de `ops` (santhosh-tekuri v6, `gowebpki/jcs`, copia embebida).
- `make contracts` (las tres suites de fixtures), `make contracts-sync` y `lint-contracts` en `make lint`, que falla si la
  copia de Go diverge; ADR-0002 (JSON Schema como fuente única) y `contracts/README.md`.
- `.gitleaks.toml`: las reglas por defecto más una única excepción, valores hexadecimales (SHA-256) dentro de
  `contracts/fixtures/`, que `generic-api-key` confundía con claves por el campo `dedupe_key`.

### Changed

- `scripts/scan-secrets.sh` recorre el historial completo de `HEAD` en vez de todas las refs locales (local y CI
  escanean lo mismo) y se niega a correr en un clon superficial.
- Regla de dos semanas como ventana móvil (`exclude-newer = "14 days"`): el lock guarda el intervalo, no una fecha.
