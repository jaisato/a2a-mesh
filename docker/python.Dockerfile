# One image for the Python services: `diagnosis-agent` (A2A server), `diagnosis-worker`, `mesh-tools`
# (MCP server) and, in compose.siblings.yaml, `mesh-intake` and the siblings relay, chosen by the
# Compose `command`. Build context: the repository root (see the root .dockerignore).
# Both base images are digest-pinned in docker/versions.env and passed as build args.
ARG UV_IMAGE
ARG PYTHON_IMAGE

FROM ${UV_IMAGE} AS uv

FROM ${PYTHON_IMAGE} AS build
COPY --from=uv /usr/local/bin/uv /usr/local/bin/uv
# protobuf publishes no musllinux wheel and its pure-Python fallback costs each service about
# 24 MiB of memory, so its locked sdist is compiled here (the C backend, as on glibc).
RUN apk add --no-cache build-base
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv UV_NO_BINARY_PACKAGE=protobuf
WORKDIR /src
# Dependencies first (cached while only the code changes), then the project itself, non-editable.
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project --no-editable
COPY src/ src/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable

FROM ${PYTHON_IMAGE}
# Alpine fixes published after the pinned base, and no pip at runtime: nothing installs packages in
# the running image, and the release scan reads the copies pip vendors (msgpack, urllib3).
RUN apk upgrade --no-cache \
 && pip uninstall --yes --root-user-action=ignore pip \
 && addgroup --system --gid 10001 mesh \
 && adduser --system --uid 10001 --ingroup mesh --no-create-home --shell /sbin/nologin mesh
COPY --from=build /app/.venv /app/.venv
COPY contracts/ /app/contracts/
COPY policies/policies.yaml /app/policies/policies.yaml
COPY config/registry.yaml /app/config/registry.yaml
COPY data/world/world.json /app/data/world/world.json
COPY evals/scripts/ /app/evals/scripts/
COPY evals/scenarios/ /app/evals/scenarios/
# The package is installed into site-packages, so every data file is located by environment.
ENV PATH=/app/.venv/bin:$PATH PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PORT=8080 \
    MESH_CONTRACTS_DIR=/app/contracts MESH_POLICY_FILE=/app/policies/policies.yaml \
    MESH_REGISTRY_FILE=/app/config/registry.yaml MESH_WORLD_DIR=/app/data/world \
    MESH_LLM_FAKE_SCRIPTS=/app/evals/scripts MESH_SCENARIOS_DIR=/app/evals/scenarios
USER 10001:10001
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4)"]
CMD ["diagnosis-agent"]
