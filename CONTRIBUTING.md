# Cómo contribuir

1. Lee [`docs/plan.md`](docs/plan.md) y [`docs/progress.md`](docs/progress.md): cada PR corresponde a una fila del plan.
2. Crea la rama desde `origin/main` en un worktree: `git worktree add -b <rama> .worktrees/<rama> origin/main`.
3. Prepara el entorno: `make bootstrap` (crea `.env.local` con permisos 0600) y `uv sync --frozen`. Solo hacen falta uv,
   Docker, git y python3: Maven y Go corren en contenedores fijados por digest.
4. Trabaja con TDD. Las puertas de cobertura (≥ 85 % por lenguaje) son bloqueantes.
5. Antes de cada push: `make ci`, que incluye `make repo-checks` (gitleaks sobre todo el historial en un contenedor
   fijado por digest y los hooks de pre-commit). Si tocas dependencias, también `make audit`.
6. Commits convencionales en inglés y en minúscula (`feat(comms): ...`). Código y comentarios en inglés; documentación y
   ADR en castellano.
7. Abre la PR contra `main` con la plantilla, añade la entrada en `CHANGELOG.md` y actualiza `docs/progress.md` con la
   evidencia real. Se fusiona con squash tras CI verde y revisión independiente aprobada.

Opcional: `uv run --frozen pre-commit install` en tu clon activa ruff y las comprobaciones básicas en cada commit
(pre-commit está fijado en `uv.lock`); los secretos los vigila `make repo-checks`.
Nunca subas `.env*`, `.local/`, claves ni cachés.
