# Progreso

| Fase | PR | Estado | Evidencia |
|---|---|---|---|
| 0 Fundaciones | 1 `chore/bootstrap` | fusionada (#1) | `make ci` verde en local en la rama: pytest 25 tests con 100 % de ramas, Maven 19 tests con JaCoCo al 88,9 % de líneas y 100 % de ramas, Go 93,2 % de sentencias con `-race`, `repo-checks` sin fugas en todo el historial; `make audit` sin vulnerabilidades |
| 0 Fundaciones | 2 `ci/github-actions` | fusionada (#2) | `make ci` verde en local; actionlint limpio; tests de fallo cerrado del escaneo (clon superficial e imagen sin digest) |
| 1 Contratos y A2A | 3 `feat/contracts` | en revisión | `make ci` verde en local con `main` (PR 2) integrada: pytest 390 tests con 100 % de ramas, Maven 288 tests con JaCoCo al 94,7 % de líneas y 100 % de ramas, Go 95,3 % de sentencias con `-race`, `repo-checks` sin fugas; `make contracts`: las 44 fixtures válidas aceptadas, las 159 inválidas rechazadas, 8 hashes RFC 8785 idénticos, 10 payloads no hasheables exactamente y los 16 documentos de las reglas del parser (4 en el límite, 12 más allá) tratados igual en Python, Java y Go; `lint-contracts` falla con la copia de Go alterada; `make audit` sin vulnerabilidades |
| 1 Contratos y A2A | 4 `feat/comms-agent` | pendiente | — |
| 1 Contratos y A2A | 5 `feat/diagnosis-agent` | pendiente | — |
| 2 Durabilidad y HITL | 6 `feat/temporal-workflow` | pendiente | — |
| 2 Durabilidad y HITL | 7 `feat/hitl-console` | pendiente | — |
| 3 Go, seguridad e integración | 8 `feat/ops-agent` | pendiente | — |
| 3 Go, seguridad e integración | 9 `feat/security` | pendiente | — |
| 3 Go, seguridad e integración | 10 legacy-to-ai `feat/support-tickets` | pendiente | — |
| 3 Go, seguridad e integración | 11 `feat/sibling-adapters` | pendiente | — |
| 4 Observabilidad, evals y caos | 12 `feat/observability` | pendiente | — |
| 4 Observabilidad, evals y caos | 13 `feat/trajectory-evals` | pendiente | — |
| 4 Observabilidad, evals y caos | 14 `feat/chaos-conformance` | pendiente | — |
| 5 Producción y cierre | 15 `feat/production` | pendiente | — |
| 5 Producción y cierre | 16 `docs/portfolio` | pendiente | — |

Este fichero registra comprobaciones reales y limitaciones; el alcance aceptado está en [`plan.md`](plan.md).

La fase 0 solo pone fundaciones: los servicios exponen salud y nada más. Todavía no hay A2A, Temporal ni compose; no hay
ninguna cifra de evals, caos o coste.

**CI (PR 2)**: `ci.yml` en PR y push a `main`, sin `schedule`, acciones fijadas por SHA y `permissions: {}`. Un job
`changes` decide qué lenguajes corren; `audit` solo corre si cambia un lockfile o `docker/versions.env`; `repo-checks`
corre siempre; `ci-ok` es el único check obligatorio de `main` y falla si algún job necesario no acaba en `success` o
`skipped`.

**Contratos (PR 3)**: 13 esquemas JSON Schema 2020-12 en `contracts/` con sus fixtures; Python, Java y Go validan y
hashean las mismas como biblioteca, lista para las fronteras A2A de las PR 4, 5 y 8. El hash de aprobación es inyectivo en
los tres: rechazan números que un double no lleva exactos, enteros fuera de ±(2^53 − 1), NaN, infinito y claves
duplicadas, y un parser estricto común (128 KiB, UTF-8 estricto, 32 niveles, literales de 100 caracteres, sin sustitutos
sin pareja) lee todo JSON no confiable antes de validarlo o hashearlo. Limitaciones: los tres validadores coinciden en las fixtures, no necesariamente en cada caso límite de
formatos y regex (cada diferencia nueva se fija con una fixture); cada lenguaje solo tiene tipos para los contratos que
consume. Ningún agente usa aún los contratos en tráfico real.
