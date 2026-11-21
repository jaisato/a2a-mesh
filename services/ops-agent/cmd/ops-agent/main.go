// Command ops-agent is the a2a-mesh operations agent: an A2A 1.0 JSON-RPC server with the
// propose_ticket and open_ticket skills (ADR-0006). `ops-agent -healthcheck` probes a running
// instance, so the image needs no shell or curl.
package main

import (
	"cmp"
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
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/auth"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/card"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/contracts"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/jose"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/server"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/telemetry"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/tickets"
)

const (
	addrEnv         = "OPS_AGENT_ADDR"
	envEnv          = "MESH_ENV"
	publicURLEnv    = "MESH_AGENT_PUBLIC_URL"
	signingKeyEnv   = "MESH_AGENT_SIGNING_KEY_PATH"
	approvalEnv     = "MESH_APPROVAL_JWKS_FILE"
	databaseEnv     = "MESH_TICKET_DATABASE_URL"
	conformanceEnv  = "MESH_A2A_CONFORMANCE_SCENARIOS"
	authDisabledEnv = "MESH_AUTH_DISABLED"
	authIssuerEnv   = "MESH_AUTH_ISSUER"
	authJWKSURLEnv  = "MESH_AUTH_JWKS_URL"
	authAudienceEnv = "MESH_AUTH_AUDIENCE"
	authTokenURLEnv = "MESH_AUTH_TOKEN_URL"
	maxTasksEnv     = "MESH_A2A_MAX_TASKS"
	taskTTLEnv      = "MESH_A2A_TASK_TTL"
	ticketPortEnv   = "MESH_TICKET_PORT"
	legacyURLEnv    = "MESH_LEGACY_URL"
	legacyTenantEnv = "MESH_LEGACY_TENANT_ID"
	legacyTokenEnv  = "MESH_LEGACY_TOKEN_FILE"
	defaultAddr     = "127.0.0.1:18302"
	// Below Docker's default 10 s stop timeout, so the drain finishes before SIGKILL.
	shutdownTimeout = 8 * time.Second
)

type config struct {
	addr, publicURL, signingKey, approvalJWKS, databaseURL string
	// OAuth2 resource-server settings; authDisabled is refused outside MESH_ENV=local|test.
	authIssuer, authJWKSURL, authAudience, authTokenURL string
	// ticketPort is internal or legacy-to-ai; the legacy fields are set only for the latter.
	ticketPort, legacyURL, legacyTenant, legacyTokenFile string
	conformance, authDisabled, testEnv                   bool
	maxTasks                                             int
	taskTTL, shutdownTimeout                             time.Duration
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

func parseHTTPURL(name, raw string) (string, error) {
	u, err := url.Parse(strings.TrimSpace(raw))
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" ||
		u.RawQuery != "" || u.Fragment != "" || u.User != nil {
		return "", fmt.Errorf("%s must be an http(s) URL without query, fragment or credentials", name)
	}
	return strings.TrimSuffix(u.String(), "/"), nil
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
	var err error
	if cfg.publicURL, err = parseHTTPURL(publicURLEnv, getenv(publicURLEnv)); err != nil {
		return config{}, err
	}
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
	switch getenv(authDisabledEnv) {
	case "", "false":
	case "true":
		cfg.authDisabled = true
	default:
		return config{}, fmt.Errorf("%s must be true or false", authDisabledEnv)
	}
	cfg.authAudience = cmp.Or(strings.TrimSpace(getenv(authAudienceEnv)), card.Name)
	cfg.authTokenURL = strings.TrimSpace(getenv(authTokenURLEnv))
	switch cfg.ticketPort = cmp.Or(getenv(ticketPortEnv), tickets.PortInternal); cfg.ticketPort {
	case tickets.PortInternal:
	case tickets.PortLegacy:
		cfg.legacyURL, cfg.legacyTenant, cfg.legacyTokenFile = getenv(legacyURLEnv), getenv(legacyTenantEnv), getenv(legacyTokenEnv)
		for name, value := range map[string]string{legacyURLEnv: cfg.legacyURL, legacyTenantEnv: cfg.legacyTenant,
			legacyTokenEnv: cfg.legacyTokenFile} {
			if value == "" {
				return config{}, fmt.Errorf("%s is required with %s=%s", name, ticketPortEnv, tickets.PortLegacy)
			}
		}
	default:
		return config{}, fmt.Errorf("%s must be %s or %s", ticketPortEnv, tickets.PortInternal, tickets.PortLegacy)
	}
	cfg.testEnv = testEnvironment(getenv)
	if !cfg.testEnv {
		if cfg.conformance {
			return config{}, fmt.Errorf("%s needs %s=local or test", conformanceEnv, envEnv)
		}
		if cfg.authDisabled {
			return config{}, fmt.Errorf("%s needs %s=local or test", authDisabledEnv, envEnv)
		}
		if cfg.databaseURL == "" {
			return config{}, fmt.Errorf("%s is required unless %s=local or test: the in-memory store forgets tickets on restart",
				databaseEnv, envEnv)
		}
	}
	if !cfg.authDisabled {
		if cfg.authIssuer, err = parseHTTPURL(authIssuerEnv, getenv(authIssuerEnv)); err != nil {
			return config{}, err
		}
		if cfg.authJWKSURL, err = parseHTTPURL(authJWKSURLEnv, getenv(authJWKSURLEnv)); err != nil {
			return config{}, err
		}
		if cfg.authTokenURL == "" {
			cfg.authTokenURL = cfg.authIssuer + "/protocol/openid-connect/token"
		}
	}
	return cfg, nil
}

func run(ctx context.Context, getenv func(string) string, logger *slog.Logger) error {
	cfg, err := loadConfig(getenv)
	if err != nil {
		return err
	}
	tel, err := telemetry.Setup(ctx, card.Version, getenv)
	if err != nil {
		return fmt.Errorf("telemetry: %w", err)
	}
	tel.InstallGlobal()
	defer func() {
		shutdownCtx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		_ = tel.Shutdown(shutdownCtx)
	}()
	handler, closeStore, err := buildWithTelemetry(ctx, cfg, logger, tel.Recorder())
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
	return buildWithTelemetry(ctx, cfg, logger, telemetry.Noop())
}

func buildWithTelemetry(
	ctx context.Context, cfg config, logger *slog.Logger, rec *telemetry.Recorder,
) (http.Handler, func(), error) {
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
	var verifier *auth.Verifier
	if !cfg.authDisabled {
		verifier, err = auth.NewVerifier(auth.Config{
			JWKSURL:  cfg.authJWKSURL,
			Issuer:   cfg.authIssuer,
			Audience: cfg.authAudience,
		})
		if err != nil {
			return nil, nil, err
		}
	}
	validator, err := contracts.New()
	if err != nil {
		return nil, nil, err
	}
	policy, err := tickets.DefaultPolicy()
	if err != nil {
		return nil, nil, err
	}
	signed, err := card.Sign(ctx, card.Unsigned(cfg.publicURL, cfg.authTokenURL), key, cfg.publicURL+"/.well-known/jwks.json")
	if err != nil {
		return nil, nil, err
	}
	port, storeName, closeStore, err := ticketPort(ctx, cfg, logger)
	if err != nil {
		return nil, nil, err
	}
	skills := &server.Skills{Validator: validator, Policy: policy, Port: port, Now: time.Now, Logger: logger,
		Verifier: approval.NewVerifier(approvers, validator, card.Name, time.Now), Telemetry: rec, AuthRequired: !cfg.authDisabled}
	var executor a2asrv.AgentExecutor = skills
	if cfg.conformance {
		executor = &server.Conformance{Skills: skills, Now: time.Now}
	}
	logger.Info("ops-agent ready", "kid", jose.Thumbprint(&key.PublicKey), "approver_keys", len(approvers),
		"ticket_port", cfg.ticketPort, "ticket_store", storeName,
		"auth_enabled", !cfg.authDisabled, "conformance_scenarios", cfg.conformance)
	return server.NewWithAuth(signed, executor, server.NewTasksWithAuth(cfg.maxTasks, cfg.taskTTL, time.Now, !cfg.authDisabled), logger, rec, verifier), closeStore, nil
}

// ticketPort builds the store (Postgres with a database URL, memory otherwise) and, for
// legacy-to-ai, the adapter that keeps its jti rule in that store. The token file is read once.
func ticketPort(ctx context.Context, cfg config, logger *slog.Logger) (tickets.Port, string, func(), error) {
	var store interface {
		tickets.Port
		tickets.JTIBinder
	} = tickets.NewMemory(time.Now)
	storeName, closeStore := "memory", func() {}
	if cfg.databaseURL != "" {
		pg, err := tickets.NewPostgres(ctx, cfg.databaseURL, time.Now)
		if err != nil {
			return nil, "", nil, err
		}
		store, storeName, closeStore = pg, "postgres", pg.Close
	}
	if cfg.ticketPort != tickets.PortLegacy {
		return store, storeName, closeStore, nil
	}
	token, err := os.ReadFile(cfg.legacyTokenFile)
	if err != nil {
		closeStore()
		return nil, "", nil, fmt.Errorf("%s: unreadable", legacyTokenEnv) // never the path's content
	}
	legacy, err := tickets.NewLegacy(cfg.legacyURL, cfg.legacyTenant, strings.TrimSpace(string(token)), store, logger)
	if err != nil {
		closeStore()
		return nil, "", nil, err
	}
	return legacy, storeName, closeStore, nil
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
