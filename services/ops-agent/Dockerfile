# ops-agent image: a static Go binary on scratch (no shell, no package manager), run as uid 10001
# with a read-only root (compose.yaml). Built by `make up` from the repository root, which passes
# GO_IMAGE from docker/versions.env (pinned by digest); time zones are embedded in the binary.
ARG GO_IMAGE

FROM ${GO_IMAGE} AS build
WORKDIR /src/services/ops-agent
COPY services/ops-agent/go.mod services/ops-agent/go.sum ./
COPY services/ops-agent/cmd ./cmd
COPY services/ops-agent/internal ./internal
RUN CGO_ENABLED=0 GOFLAGS=-trimpath go build -ldflags='-s -w' -o /out/ops-agent ./cmd/ops-agent

FROM scratch
COPY --from=build /out/ops-agent /ops-agent
USER 10001:10001
ENV OPS_AGENT_ADDR=:8080
EXPOSE 8080
ENTRYPOINT ["/ops-agent"]
