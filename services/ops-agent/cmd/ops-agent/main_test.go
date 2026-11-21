package main

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"io"
	"log/slog"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/health"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/jose"
)

// logLines captures one slog record per Write so tests can wait for lifecycle events.
type logLines chan string

func (l logLines) Write(p []byte) (int, error) {
	l <- string(p)
	return len(p), nil
}

func env(values map[string]string) func(string) string {
	return func(key string) string { return values[key] }
}

func waitFor(t *testing.T, lines logLines, msg string) map[string]any {
	t.Helper()
	deadline := time.After(5 * time.Second)
	for {
		select {
		case line := <-lines:
			var record map[string]any
			if err := json.Unmarshal([]byte(line), &record); err != nil {
				t.Fatalf("log line is not JSON: %q", line)
			}
			if record["msg"] == msg {
				return record
			}
		case <-deadline:
			t.Fatalf("no %q log record within 5s", msg)
		}
	}
}

// client opens one connection per request: a pooled connection the transport dialled but never
// used stays "new" on the server, which Shutdown waits for and would make the tests flaky.
var client = &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}

func get(t *testing.T, method, url string) (int, []byte) {
	t.Helper()
	request, err := http.NewRequestWithContext(t.Context(), method, url, nil)
	if err != nil {
		t.Fatal(err)
	}
	response, err := client.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	body, _ := io.ReadAll(response.Body)
	return response.StatusCode, body
}

// files writes a signing key and an approver JWKS, as `make keys` would, and returns a test env.
func files(t *testing.T) map[string]string {
	t.Helper()
	dir := t.TempDir()
	key, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	der, _ := x509.MarshalPKCS8PrivateKey(key)
	keyPath := filepath.Join(dir, "ops-agent.pem")
	if err := os.WriteFile(keyPath, pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: der}), 0o600); err != nil {
		t.Fatal(err)
	}
	approver, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	jwks, _ := json.Marshal(jose.JWKS{Keys: []jose.JWK{jose.PublicJWK(&approver.PublicKey)}})
	jwksPath := filepath.Join(dir, "approver.jwks.json")
	if err := os.WriteFile(jwksPath, jwks, 0o600); err != nil {
		t.Fatal(err)
	}
	tokenPath := filepath.Join(dir, "legacy-token")
	if err := os.WriteFile(tokenPath, []byte("legacy-token-for-tests-only-0123456789\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	return map[string]string{
		addrEnv: "127.0.0.1:0", envEnv: "test", publicURLEnv: "http://ops-agent:8080/",
		signingKeyEnv: keyPath, approvalEnv: jwksPath, "token": tokenPath,
		authIssuerEnv:  "https://auth.mesh.jasato.com/realms/mesh",
		authJWKSURLEnv: "http://keycloak:8080/realms/mesh/protocol/openid-connect/certs",
	}
}

func with(base map[string]string, key, value string) map[string]string {
	out := map[string]string{}
	for k, v := range base {
		out[k] = v
	}
	if value == "\x00" {
		delete(out, key)
	} else {
		out[key] = value
	}
	return out
}

func TestLoadConfig(t *testing.T) {
	base := files(t)
	cfg, err := loadConfig(env(with(base, addrEnv, "\x00")))
	if err != nil {
		t.Fatal(err)
	}
	if cfg.addr != defaultAddr || cfg.publicURL != "http://ops-agent:8080" || cfg.conformance || cfg.shutdownTimeout <= 0 {
		t.Fatalf("cfg = %+v", cfg)
	}
	if cfg, err := loadConfig(env(with(with(base, maxTasksEnv, "50"), taskTTLEnv, "10m"))); err != nil || cfg.maxTasks != 50 || cfg.taskTTL != 10*time.Minute {
		t.Fatalf("task bounds: %+v, %v", cfg, err)
	}
	if cfg.maxTasks != 1000 || cfg.taskTTL != time.Hour {
		t.Fatalf("default task bounds: %+v", cfg)
	}
	if cfg, err := loadConfig(env(with(base, conformanceEnv, "true"))); err != nil || !cfg.conformance {
		t.Fatalf("conformance in test env: %+v, %v", cfg, err)
	}
	if cfg, err := loadConfig(env(with(with(with(base, authDisabledEnv, "true"), authIssuerEnv, "\x00"), authJWKSURLEnv, "\x00"))); err != nil || !cfg.authDisabled {
		t.Fatalf("auth disabled in test env: %+v, %v", cfg, err)
	}
	production := with(base, envEnv, "\x00")
	if cfg, err := loadConfig(env(with(production, databaseEnv, "postgres://ops@db/ops"))); err != nil || cfg.databaseURL == "" || cfg.authAudience != "ops-agent" {
		t.Fatalf("production with a database: %v", err)
	}
	for name, values := range map[string]map[string]string{
		"address without port":           with(base, addrEnv, "no-port"),
		"no public url":                  with(base, publicURLEnv, "\x00"),
		"relative public url":            with(base, publicURLEnv, "/ops"),
		"ftp public url":                 with(base, publicURLEnv, "ftp://ops-agent"),
		"public url with query":          with(base, publicURLEnv, "http://ops-agent:8080/?x=1"),
		"public url with credentials":    with(base, publicURLEnv, "http://u:p@ops-agent:8080"),
		"no signing key":                 with(base, signingKeyEnv, "\x00"),
		"no approver jwks":               with(base, approvalEnv, "\x00"),
		"conformance not a boolean":      with(base, conformanceEnv, "yes"),
		"auth disabled not a boolean":    with(base, authDisabledEnv, "yes"),
		"auth disabled in production":    with(with(production, databaseEnv, "postgres://ops@db/ops"), authDisabledEnv, "true"),
		"missing auth issuer":            with(base, authIssuerEnv, "\x00"),
		"missing auth jwks url":          with(base, authJWKSURLEnv, "\x00"),
		"bad auth issuer url":            with(base, authIssuerEnv, "ftp://auth.invalid"),
		"memory store in production":     production,
		"memory store in staging":        with(base, envEnv, "staging"),
		"conformance in production":      with(with(production, databaseEnv, "postgres://ops@db/ops"), conformanceEnv, "true"),
		"max tasks not a number":         with(base, maxTasksEnv, "many"),
		"max tasks zero":                 with(base, maxTasksEnv, "0"),
		"task ttl not a duration":        with(base, taskTTLEnv, "1 hour"),
		"task ttl negative":              with(base, taskTTLEnv, "-1m"),
		"conformance with MESH_ENV=prod": with(with(base, envEnv, "production"), conformanceEnv, "true"),
		"unknown ticket port":            with(base, ticketPortEnv, "jira"),
		"legacy port without url":        with(legacy(base), legacyURLEnv, "\x00"),
		"legacy port without tenant":     with(legacy(base), legacyTenantEnv, "\x00"),
		"legacy port without token":      with(legacy(base), legacyTokenEnv, "\x00"),
		"legacy port, memory jtis, prod": with(legacy(base), envEnv, "\x00"),
	} {
		t.Run(name, func(t *testing.T) {
			if _, err := loadConfig(env(values)); err == nil {
				t.Fatal("want an error")
			}
		})
	}
}

// legacy configures the legacy-to-ai ticket port; the token file holds a valid test token.
func legacy(base map[string]string) map[string]string {
	out := with(with(base, ticketPortEnv, "legacy-to-ai"), legacyURLEnv, "http://host.docker.internal:18081")
	return with(with(out, legacyTenantEnv, "8f8a5f63-1e8e-3b8f-9a3e-7d2f0c1b4a55"), legacyTokenEnv, base["token"])
}

func TestTicketPortConfig(t *testing.T) {
	base := files(t)
	if cfg, err := loadConfig(env(base)); err != nil || cfg.ticketPort != "internal" || cfg.legacyURL != "" {
		t.Fatalf("default: %+v, %v", cfg, err)
	}
	cfg, err := loadConfig(env(legacy(base)))
	if err != nil || cfg.ticketPort != "legacy-to-ai" || cfg.legacyTokenFile != base["token"] {
		t.Fatalf("legacy: %+v, %v", cfg, err)
	}
}

func TestRunWithTheLegacyPort(t *testing.T) {
	base := files(t)
	lines := make(logLines, 16)
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- run(ctx, env(legacy(base)), slog.New(slog.NewJSONHandler(lines, nil))) }()
	ready := waitFor(t, lines, "ops-agent ready")
	if ready["ticket_port"] != "legacy-to-ai" || ready["ticket_store"] != "memory" {
		t.Fatalf("ready = %v", ready)
	}
	cancel()
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	short := filepath.Join(t.TempDir(), "short-token")
	_ = os.WriteFile(short, []byte("short\n"), 0o600)
	for name, values := range map[string]map[string]string{
		"missing token file": with(legacy(base), legacyTokenEnv, filepath.Join(t.TempDir(), "absent")),
		"short token":        with(legacy(base), legacyTokenEnv, short),
		"bad tenant":         with(legacy(base), legacyTenantEnv, "tenant-a"),
		"bad database":       with(legacy(base), databaseEnv, "postgres://ops:secret@127.0.0.1:1/ops?connect_timeout=1"),
	} {
		t.Run(name, func(t *testing.T) {
			err := run(t.Context(), env(values), slog.New(slog.DiscardHandler))
			if err == nil || strings.Contains(err.Error(), "secret") || strings.Contains(err.Error(), "legacy-token") {
				t.Fatalf("err = %v", err)
			}
		})
	}
}

func TestRunFailsClosedOnBadFiles(t *testing.T) {
	base := files(t)
	notJWKS := filepath.Join(t.TempDir(), "jwks.json")
	_ = os.WriteFile(notJWKS, []byte(`{"keys":[{"kty":"EC","crv":"P-256","kid":"free-form","x":"AA","y":"AA"}]}`), 0o600)
	for name, values := range map[string]map[string]string{
		"missing signing key":  with(base, signingKeyEnv, filepath.Join(t.TempDir(), "absent.pem")),
		"missing approver set": with(base, approvalEnv, filepath.Join(t.TempDir(), "absent.json")),
		"unpinnable approver":  with(base, approvalEnv, notJWKS),
		"unreachable database": with(base, databaseEnv, "postgres://ops:secret@127.0.0.1:1/ops?connect_timeout=1"),
	} {
		t.Run(name, func(t *testing.T) {
			err := run(t.Context(), env(values), slog.New(slog.DiscardHandler))
			if err == nil || strings.Contains(err.Error(), "secret") {
				t.Fatalf("err = %v", err)
			}
		})
	}
}

func TestTestOnlyApproverKeysNeedATestEnvironment(t *testing.T) {
	base := files(t)
	production := with(with(base, envEnv, "\x00"), databaseEnv, "postgres://ops:secret@127.0.0.1:1/ops?connect_timeout=1")
	data, _ := os.ReadFile(base[approvalEnv])
	var set jose.JWKS
	_ = json.Unmarshal(data, &set)
	set.Keys[0].TestOnly = true
	marked, _ := json.Marshal(set)
	markedPath := filepath.Join(t.TempDir(), "console.jwks.json")
	_ = os.WriteFile(markedPath, marked, 0o600)
	namedPath := filepath.Join(t.TempDir(), "approver-test.jwks.json")
	_ = os.WriteFile(namedPath, data, 0o600)
	for name, path := range map[string]string{"key marked test-only": markedPath, "file named test": namedPath} {
		t.Run(name, func(t *testing.T) {
			err := run(t.Context(), env(with(production, approvalEnv, path)), slog.New(slog.DiscardHandler))
			if err == nil || !strings.Contains(err.Error(), "test-only") {
				t.Fatalf("production err = %v", err)
			}
			if _, _, err := build(t.Context(), mustConfig(t, with(base, approvalEnv, path)), slog.New(slog.DiscardHandler)); err != nil {
				t.Fatalf("MESH_ENV=test must accept it: %v", err)
			}
		})
	}
	// "contest" or "latest" are not the test token.
	for _, name := range []string{"latest.jwks.json", "contest-approver.json", "console-approver.jwks.json"} {
		if testOnlyPath.MatchString(name) {
			t.Errorf("%s must not count as test-only", name)
		}
	}
}

func mustConfig(t *testing.T, values map[string]string) config {
	t.Helper()
	cfg, err := loadConfig(env(values))
	if err != nil {
		t.Fatal(err)
	}
	return cfg
}

func TestServeStopsWhenCancelled(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	done := make(chan error, 1)
	go func() { done <- serve(ctx, listener, health.Handler(), slog.New(slog.DiscardHandler), time.Second) }()
	if status, _ := get(t, http.MethodGet, "http://"+listener.Addr().String()+"/"); status != http.StatusOK {
		t.Errorf("GET / = %d, want 200", status)
	}
	cancel()
	if err := <-done; err != nil {
		t.Fatalf("serve after cancel = %v, want nil", err)
	}
	if _, err := net.DialTimeout("tcp", listener.Addr().String(), time.Second); err == nil {
		t.Error("listener still accepts connections after shutdown")
	}
}

func TestServeReportsAFailedListener(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	_ = listener.Close()
	if err := serve(t.Context(), listener, health.Handler(), slog.New(slog.DiscardHandler), time.Second); err == nil {
		t.Fatal("expected an error from a closed listener")
	}
}

func TestRunServesTheSignedCardAndShutsDownOnSIGTERM(t *testing.T) {
	values := files(t)
	lines := make(logLines, 16)
	done := make(chan error, 1)
	go func() { done <- run(context.Background(), env(values), slog.New(slog.NewJSONHandler(lines, nil))) }()
	ready := waitFor(t, lines, "ops-agent ready")
	if ready["ticket_store"] != "memory" || ready["kid"] == "" {
		t.Fatalf("ready = %v", ready)
	}
	addr, _ := waitFor(t, lines, "listening")["addr"].(string)
	status, body := get(t, http.MethodGet, "http://"+addr+"/.well-known/agent-card.json")
	if status != http.StatusOK || !strings.Contains(string(body), `"url":"http://ops-agent:8080"`) || !strings.Contains(string(body), `"signatures"`) {
		t.Fatalf("card = %d %s", status, body)
	}
	if got := healthcheck(env(map[string]string{addrEnv: addr})); got != 0 {
		t.Fatalf("healthcheck = %d, want 0", got)
	}
	if err := syscall.Kill(syscall.Getpid(), syscall.SIGTERM); err != nil {
		t.Fatal(err)
	}
	waitFor(t, lines, "shutting down")
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("run after SIGTERM = %v, want nil", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("run did not return within 5s of SIGTERM")
	}
}

func TestRunFailsWhenTheAddressIsTaken(t *testing.T) {
	taken, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = taken.Close() })
	err = run(t.Context(), env(with(files(t), addrEnv, taken.Addr().String())), slog.New(slog.DiscardHandler))
	if err == nil || !strings.Contains(err.Error(), "listen") {
		t.Fatalf("run on a taken address = %v, want a listen error", err)
	}
}

func TestHealthcheck(t *testing.T) {
	ok := http.NewServeMux()
	ok.Handle("GET /healthz", health.Handler())
	up, _ := net.Listen("tcp", "127.0.0.1:0")
	go func() { _ = http.Serve(up, ok) }()
	t.Cleanup(func() { _ = up.Close() })
	_, port, _ := net.SplitHostPort(up.Addr().String())
	unhealthy, _ := net.Listen("tcp", "127.0.0.1:0")
	go func() { _ = http.Serve(unhealthy, http.NotFoundHandler()) }()
	t.Cleanup(func() { _ = unhealthy.Close() })
	closed, _ := net.Listen("tcp", "127.0.0.1:0")
	_ = closed.Close()
	for addr, want := range map[string]int{
		"0.0.0.0:" + port:         0, // every interface is probed on loopback
		":" + port:                0,
		unhealthy.Addr().String(): 1,
		closed.Addr().String():    1,
		"no-port":                 1,
	} {
		if got := healthcheck(env(map[string]string{addrEnv: addr})); got != want {
			t.Errorf("healthcheck(%s) = %d, want %d", addr, got, want)
		}
	}
}

func TestExitCode(t *testing.T) {
	cancelled, cancel := context.WithCancel(t.Context())
	cancel()
	if got := exitCode(cancelled, nil, env(files(t)), io.Discard); got != 0 {
		t.Errorf("exit code after a clean stop = %d, want 0", got)
	}
	var stderr strings.Builder
	if got := exitCode(t.Context(), nil, env(map[string]string{addrEnv: "no-port"}), &stderr); got != 1 {
		t.Errorf("exit code for a bad configuration = %d, want 1", got)
	}
	if !strings.Contains(stderr.String(), "ops-agent stopped") {
		t.Errorf("stderr = %q, want the failure to be logged", stderr.String())
	}
	if got := exitCode(t.Context(), []string{"-healthcheck"}, env(map[string]string{addrEnv: "127.0.0.1:1"}), io.Discard); got != 1 {
		t.Errorf("healthcheck of nothing = %d, want 1", got)
	}
	if got := exitCode(t.Context(), []string{"--version"}, env(nil), io.Discard); got != 2 {
		t.Errorf("unknown argument = %d, want 2", got)
	}
}
