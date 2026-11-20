# Working on a2a-mesh

Rules for any coding agent (Claude Code, Codex, Antigravity, Copilot) or human working in this repository.

- Read `docs/plan.md` and `docs/progress.md` before choosing work; the PR table in the plan is the order of work.
- One feature = one branch = one PR against `main`, no stacked PRs. Work in a git worktree under `.worktrees/<branch>`,
  created from `origin/main`, never from a local branch someone else may have moved.
- Run `make ci` before every push; it is exactly what GitHub CI runs (lint, tests and `repo-checks`: a gitleaks scan of
  the full history of HEAD and actionlint, both in pinned containers, plus the pre-commit hygiene hooks). CI runs each
  language job only when its paths change; `ci-ok` is the single required check. Run `make audit` when dependencies
  change (CI runs it when a lockfile or `docker/versions.env` changes).
- Toolchains run in containers pinned by digest in `docker/versions.env`: use `scripts/test-java.sh <goals>` for Maven
  (Temurin 25) and `scripts/test-go.sh lint|test|audit|<command>` for Go. Do not use a host JDK, Maven or Go. Python uses
  uv with `--frozen` (`uv sync --frozen`, `uv run --frozen ...`); change dependencies with `uv add`/`uv lock` and commit
  `uv.lock`.
- Dependencies must be at least two weeks old unless there is no alternative; the cutoff lives in `pyproject.toml`
  (`exclude-newer`). Verify every pinned version against its registry; never invent one.
- TDD: write the failing test first. Coverage gates are blocking (Python branches, Java JaCoCo lines and branches, Go
  statements, all >= 85 %). No placeholder tests.
- Never commit `.env*`, `.local/`, keys, caches or build output. Stage explicit paths (`git add -- <paths>`), never
  `git add -A`. `make bootstrap` creates `.env.local` (0600); never print its values.
- Conventional commits in lowercase English (`feat(ops): ...`, `chore: ...`); code and comments in English; README, docs
  and ADRs in Spanish.
- Never modify, commit, stash or discard another session's uncommitted work or branch. If a worktree has changes you did
  not make, stop and report.
- Invariants that no change may weaken: no side effect without a human approval token bound to the exact payload;
  `A2A-Version: 1.0` on every client; workflow ids deduplicate incidents; agents are idempotent; prompts and completions
  never reach traces.
