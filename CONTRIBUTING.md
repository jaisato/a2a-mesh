# Cómo contribuir

1. Lee [`docs/plan.md`](docs/plan.md) y [`docs/progress.md`](docs/progress.md): cada PR corresponde a una fila del plan.
2. Crea la rama desde `origin/main` en un worktree: `git worktree add -b <rama> .worktrees/<rama> origin/main`.
3. Prepara el entorno: `make bootstrap` (crea `.env.local` con permisos 0600) y `uv sync --frozen`. Solo hacen falta uv,
   Docker y python3: Maven y Go corren en contenedores fijados por digest.
4. Trabaja con TDD. Las puertas de cobertura (≥ 85 % por lenguaje) son bloqueantes.
5. Antes de cada push: `make ci`. Si tocas dependencias, también `make audit`.
6. Commits convencionales en inglés y en minúscula (`feat(comms): ...`). Código y comentarios en inglés; documentación y
   ADR en castellano.
7. Abre la PR contra `main` con la plantilla, añade la entrada en `CHANGELOG.md` y actualiza `docs/progress.md` con la
   evidencia real. Se fusiona con squash tras CI verde y revisión independiente aprobada.

Opcional: `uvx pre-commit@4.7.0 install` en tu clon activa gitleaks, ruff y las comprobaciones básicas en cada commit.
Nunca subas `.env*`, `.local/`, claves ni cachés.
