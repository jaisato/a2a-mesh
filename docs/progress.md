# Progreso

| Fase | PR | Estado | Evidencia |
|---|---|---|---|
| 0 Fundaciones | 1 `chore/bootstrap` | en curso | `make ci` verde en local en la rama: pytest 25 tests con 100 % de ramas, Maven 19 tests con JaCoCo al 88,9 % de líneas y 100 % de ramas, Go 93,2 % de sentencias con `-race`, `repo-checks` sin fugas en todo el historial; `make audit` sin vulnerabilidades |
| 0 Fundaciones | 2 `ci/github-actions` | pendiente | — |
| 1 Contratos y A2A | 3 `feat/contracts` | pendiente | — |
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

La PR 1 solo pone fundaciones: los servicios exponen salud y nada más. Todavía no hay CI en GitHub (PR 2), contratos,
A2A, Temporal ni compose; no hay ninguna cifra de evals, caos o coste.
