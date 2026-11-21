// Command ops-agent is the a2a-mesh operations agent: an A2A 1.0 JSON-RPC server with the
// propose_ticket and open_ticket skills (ADR-0006). `ops-agent -healthcheck` probes a running
// instance, so the image needs no shell or curl.
package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/a2aproject/a2a-go/v2/a2asrv"

	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/approval"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/card"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/contracts"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/jose"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/server"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/tickets"
)

const (
	addrEnv        = "OPS_AGENT_ADDR"
	envEnv         = "MESH_ENV"
	publicURLEnv   = "MESH_AGENT_PUBLIC_URL"
	signingKeyEnv  = "MESH_AGENT_SIGNING_KEY_PATH"
	approvalEnv    = "MESH_APPROVAL_JWKS_FILE"
	databaseEnv    = "MESH_TICKET_DATABASE_URL"
	conformanceEnv = "MESH_A2A_CONFORMANCE_SCENARIOS"
	maxTasksEnv    = "MESH_A2A_MAX_TASKS"
	taskTTLEnv     = "MESH_A2A_TASK_TTL"
	defaultAddr    = "127.0.0.1:18302"
	// Below Docker's default 10 s stop timeout, so the drain finishes before SIGKILL.
	shutdownTimeout = 8 * time.Second
)

type config struct {
	addr, publicURL, signingKey, approvalJWKS, databaseURL string
	conformance, testEnv                                   bool
	maxTasks                                               int
	taskTTL, shutdownTimeout                               time.Duration
}

func main() {
	os.Exit(exitCode(context.Background(), os.Args[1:], os.Getenv, os.Stderr))
}

func exitCode(ctx context.Context, args []string, getenv func(string) string, stderr io.Writer) int {
	switch {
	case len(args) == 1 && args[0] == "-healthcheck":
		return healthcheck(getenv)
	case len(args) > 0:
		_, _ = fmt.Fprintln(stderr, "usage: ops-agent [-healthcheck]")
		return 2
	}
	logger := slog.New(slog.NewJSONHandler(stderr, nil))
	if err := run(ctx, getenv, logger); err != nil {
		logger.Error("ops-agent stopped", "error", err)
		return 1
	}
	return 0
}

// testEnvironment reports whether test-only features may run: MESH_ENV unset means production,
// exactly as in comms-agent and the Python agents.
func testEnvironment(getenv func(string) string) bool {
	env := getenv(envEnv)
	return env == "local" || env == "test"
}

func loadConfig(getenv func(string) string) (config, error) {
	cfg := config{addr: getenv(addrEnv), signingKey: getenv(signingKeyEnv), approvalJWKS: getenv(approvalEnv),
		databaseURL: getenv(databaseEnv), shutdownTimeout: shutdownTimeout}
	if cfg.addr == "" {
		cfg.addr = defaultAddr
	}
	if _, _, err := net.SplitHostPort(cfg.addr); err != nil {
		return config{}, fmt.Errorf("%s=%q: %w", addrEnv, cfg.addr, err)
	}
	public, err := url.Parse(getenv(publicURLEnv))
	if err != nil || (public.Scheme != "http" && public.Scheme != "https") || public.Host == "" ||
		public.RawQuery != "" || public.Fragment != "" || public.User != nil {
		return config{}, fmt.Errorf("%s must be an http(s) URL without query, fragment or credentials", publicURLEnv)
	}
	cfg.publicURL = strings.TrimSuffix(public.String(), "/")
	for name, value := range map[string]string{signingKeyEnv: cfg.signingKey, approvalEnv: cfg.approvalJWKS} {
		if value == "" {
			return config{}, fmt.Errorf("%s is required", name)
		}
	}
	cfg.maxTasks, cfg.taskTTL = server.DefaultMaxTasks, server.DefaultTaskTTL
	if value := getenv(maxTasksEnv); value != "" {
		if cfg.maxTasks, err = strconv.Atoi(value); err != nil || cfg.maxTasks < 1 {
			return config{}, fmt.Errorf("%s must be a positive integer", maxTasksEnv)
		}
	}
	if value := getenv(taskTTLEnv); value != "" {
		if cfg.taskTTL, err = time.ParseDuration(value); err != nil || cfg.taskTTL <= 0 {
			return config{}, fmt.Errorf("%s must be a positive duration such as 30m", taskTTLEnv)
		}
	}
	switch getenv(conformanceEnv) {
	case "", "false":
	case "true":
		cfg.conformance = true
	default:
		return config{}, fmt.Errorf("%s must be true or false", conformanceEnv)
	}
	cfg.testEnv = testEnvironment(getenv)
	if !cfg.testEnv {
		if cfg.conformance {
			return config{}, fmt.Errorf("%s needs %s=local or test", conformanceEnv, envEnv)
		}
		if cfg.databaseURL == "" {
			return config{}, fmt.Errorf("%s is required unless %s=local or test: the in-memory store forgets tickets on restart",
				databaseEnv, envEnv)
		}
	}
	return cfg, nil
}

func run(ctx context.Context, getenv func(string) string, logger *slog.Logger) error {
	cfg, err := loadConfig(getenv)
	if err != nil {
		return err
	}
	handler, closeStore, err := build(ctx, cfg, logger)
	if err != nil {
		return err
	}
	defer closeStore()
	ctx, stop := signal.NotifyContext(ctx, os.Interrupt, syscall.SIGTERM)
	defer stop()
	// After the first signal, restore default handling so a second one kills immediately.
	context.AfterFunc(ctx, stop)
	listener, err := net.Listen("tcp", cfg.addr)
	if err != nil {
		return fmt.Errorf("listen on %s: %w", cfg.addr, err)
	}
	return serve(ctx, listener, handler, logger, cfg.shutdownTimeout)
}

// build loads the keys, rules and ticket store and signs the card: anything missing fails startup.
func build(ctx context.Context, cfg config, logger *slog.Logger) (http.Handler, func(), error) {
	key, err := jose.LoadPrivateKey(cfg.signingKey)
	if err != nil {
		return nil, nil, err
	}
	jwks, err := os.ReadFile(cfg.approvalJWKS)
	if err != nil {
		return nil, nil, fmt.Errorf("approval jwks: %w", err)
	}
	approvers, err := jose.ParseJWKS(jwks)
	if err != nil {
		return nil, nil, fmt.Errorf("approval %w", err)
	}
	if !cfg.testEnv && (testOnlyPath.MatchString(filepath.Base(cfg.approvalJWKS)) || jose.TestOnly(jwks)) {
		return nil, nil, fmt.Errorf("%s is marked test-only (a test token in its file name or a key with mesh_test_only): "+
			"allowed only with %s=local or test", approvalEnv, envEnv)
	}
	validator, err := contracts.New()
	if err != nil {
		return nil, nil, err
	}
	policy, err := tickets.DefaultPolicy()
	if err != nil {
		return nil, nil, err
	}
	signed, err := card.Sign(ctx, card.Unsigned(cfg.publicURL), key, cfg.publicURL+"/.well-known/jwks.json")
	if err != nil {
		return nil, nil, err
	}
	var port tickets.Port = tickets.NewMemory(time.Now)
	storeName, closeStore := "memory", func() {}
	if cfg.databaseURL != "" {
		store, err := tickets.NewPostgres(ctx, cfg.databaseURL, time.Now)
		if err != nil {
			return nil, nil, err
		}
		port, storeName, closeStore = store, "postgres", store.Close
	}
	skills := &server.Skills{Validator: validator, Policy: policy, Port: port, Now: time.Now, Logger: logger,
		Verifier: approval.NewVerifier(approvers, validator, card.Name, time.Now)}
	var executor a2asrv.AgentExecutor = skills
	if cfg.conformance {
		executor = &server.Conformance{Skills: skills, Now: time.Now}
	}
	logger.Info("ops-agent ready", "kid", jose.Thumbprint(&key.PublicKey), "approver_keys", len(approvers),
		"ticket_store", storeName,
		"conformance_scenarios", cfg.conformance)
	return server.New(signed, executor, server.NewTasks(cfg.maxTasks, cfg.taskTTL, time.Now), logger), closeStore, nil
}

// testOnlyPath matches a file name carrying the token "test" (approver-test.jwks.json).
var testOnlyPath = regexp.MustCompile(`(^|[-_.])test([-_.]|$)`)

func newServer(handler http.Handler) *http.Server {
	return &http.Server{
		Handler:           handler,
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       15 * time.Second,
		WriteTimeout:      30 * time.Second,
		IdleTimeout:       60 * time.Second,
	}
}

// serve runs handler on listener until ctx is done, then drains in-flight requests for at most
// grace before returning.
func serve(ctx context.Context, listener net.Listener, handler http.Handler, logger *slog.Logger, grace time.Duration) error {
	srv := newServer(handler)
	served := make(chan error, 1)
	go func() { served <- srv.Serve(listener) }()
	logger.Info("listening", "addr", listener.Addr().String())

	select {
	case err := <-served:
		return fmt.Errorf("serve: %w", err)
	case <-ctx.Done():
	}

	logger.Info("shutting down")
	shutdownCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), grace)
	defer cancel()
	if err := srv.Shutdown(shutdownCtx); err != nil {
		return fmt.Errorf("shutdown: %w", err)
	}
	if err := <-served; !errors.Is(err, http.ErrServerClosed) {
		return fmt.Errorf("serve: %w", err)
	}
	return nil
}

// healthcheck probes /healthz of the instance listening on OPS_AGENT_ADDR (on loopback when it
// listens on every interface): the container healthcheck, without a shell.
func healthcheck(getenv func(string) string) int {
	addr := getenv(addrEnv)
	if addr == "" {
		addr = defaultAddr
	}
	host, port, err := net.SplitHostPort(addr)
	if err != nil {
		return 1
	}
	if host == "" || host == "0.0.0.0" || host == "::" {
		host = "127.0.0.1"
	}
	client := http.Client{Timeout: 3 * time.Second}
	response, err := client.Get("http://" + net.JoinHostPort(host, port) + "/healthz")
	if err != nil {
		return 1
	}
	_ = response.Body.Close()
	if response.StatusCode != http.StatusOK {
		return 1
	}
	return 0
}
