package main

import (
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"net"
	"net/http"
	"strings"
	"syscall"
	"testing"
	"time"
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

func get(t *testing.T, method, url string) int {
	t.Helper()
	request, err := http.NewRequestWithContext(t.Context(), method, url, nil)
	if err != nil {
		t.Fatal(err)
	}
	response, err := client.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	_ = response.Body.Close()
	return response.StatusCode
}

func TestLoadConfigDefaultsToLoopback(t *testing.T) {
	cfg, err := loadConfig(env(nil))
	if err != nil {
		t.Fatal(err)
	}
	if cfg.addr != defaultAddr {
		t.Errorf("addr = %q, want %q", cfg.addr, defaultAddr)
	}
	if cfg.shutdownTimeout <= 0 {
		t.Errorf("shutdownTimeout = %v, want a positive grace period", cfg.shutdownTimeout)
	}
}

func TestLoadConfigHonoursOverride(t *testing.T) {
	cfg, err := loadConfig(env(map[string]string{addrEnv: ":8080"}))
	if err != nil {
		t.Fatal(err)
	}
	if cfg.addr != ":8080" {
		t.Errorf("addr = %q, want :8080", cfg.addr)
	}
}

func TestLoadConfigRejectsMalformedAddress(t *testing.T) {
	if _, err := loadConfig(env(map[string]string{addrEnv: "no-port"})); err == nil {
		t.Fatal("expected an error for an address without port")
	}
}

func TestServeRoutesHealthzAndStopsWhenCancelled(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	done := make(chan error, 1)
	go func() { done <- serve(ctx, listener, slog.New(slog.DiscardHandler), time.Second) }()
	base := "http://" + listener.Addr().String()

	if got := get(t, http.MethodGet, base+"/healthz"); got != http.StatusOK {
		t.Errorf("GET /healthz = %d, want 200", got)
	}
	if got := get(t, http.MethodHead, base+"/healthz"); got != http.StatusOK {
		t.Errorf("HEAD /healthz = %d, want 200", got)
	}
	if got := get(t, http.MethodPost, base+"/healthz"); got != http.StatusMethodNotAllowed {
		t.Errorf("POST /healthz = %d, want 405", got)
	}
	if got := get(t, http.MethodGet, base+"/"); got != http.StatusNotFound {
		t.Errorf("GET / = %d, want 404", got)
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

	if err := serve(t.Context(), listener, slog.New(slog.DiscardHandler), time.Second); err == nil {
		t.Fatal("expected an error from a closed listener")
	}
}

func TestRunShutsDownGracefullyOnSIGTERM(t *testing.T) {
	lines := make(logLines, 16)
	done := make(chan error, 1)
	go func() {
		done <- run(context.Background(), env(map[string]string{addrEnv: "127.0.0.1:0"}),
			slog.New(slog.NewJSONHandler(lines, nil)))
	}()
	addr, _ := waitFor(t, lines, "listening")["addr"].(string)
	if got := get(t, http.MethodGet, "http://"+addr+"/healthz"); got != http.StatusOK {
		t.Fatalf("GET /healthz = %d, want 200", got)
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

	err = run(t.Context(), env(map[string]string{addrEnv: taken.Addr().String()}),
		slog.New(slog.DiscardHandler))
	if err == nil || !strings.Contains(err.Error(), "listen") {
		t.Fatalf("run on a taken address = %v, want a listen error", err)
	}
}

func TestExitCode(t *testing.T) {
	cancelled, cancel := context.WithCancel(t.Context())
	cancel()
	if got := exitCode(cancelled, env(map[string]string{addrEnv: "127.0.0.1:0"}), io.Discard); got != 0 {
		t.Errorf("exit code after a clean stop = %d, want 0", got)
	}

	var stderr strings.Builder
	if got := exitCode(t.Context(), env(map[string]string{addrEnv: "no-port"}), &stderr); got != 1 {
		t.Errorf("exit code for a bad configuration = %d, want 1", got)
	}
	if !strings.Contains(stderr.String(), "ops-agent stopped") {
		t.Errorf("stderr = %q, want the failure to be logged", stderr.String())
	}
}
