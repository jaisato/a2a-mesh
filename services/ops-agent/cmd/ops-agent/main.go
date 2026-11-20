// Command ops-agent is the a2a-mesh operations agent. For now it only serves /healthz and shuts
// down gracefully on SIGINT or SIGTERM; the A2A ticket skills arrive in a later PR.
package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/health"
)

const (
	addrEnv     = "OPS_AGENT_ADDR"
	defaultAddr = "127.0.0.1:18302"
	// Below Docker's default 10 s stop timeout, so the drain finishes before SIGKILL.
	shutdownTimeout = 8 * time.Second
)

type config struct {
	addr            string
	shutdownTimeout time.Duration
}

func main() {
	os.Exit(exitCode(context.Background(), os.Getenv, os.Stderr))
}

func exitCode(ctx context.Context, getenv func(string) string, stderr io.Writer) int {
	logger := slog.New(slog.NewJSONHandler(stderr, nil))
	if err := run(ctx, getenv, logger); err != nil {
		logger.Error("ops-agent stopped", "error", err)
		return 1
	}
	return 0
}

func loadConfig(getenv func(string) string) (config, error) {
	addr := getenv(addrEnv)
	if addr == "" {
		addr = defaultAddr
	}
	if _, _, err := net.SplitHostPort(addr); err != nil {
		return config{}, fmt.Errorf("%s=%q: %w", addrEnv, addr, err)
	}
	return config{addr: addr, shutdownTimeout: shutdownTimeout}, nil
}

func run(ctx context.Context, getenv func(string) string, logger *slog.Logger) error {
	cfg, err := loadConfig(getenv)
	if err != nil {
		return err
	}
	ctx, stop := signal.NotifyContext(ctx, os.Interrupt, syscall.SIGTERM)
	defer stop()
	// After the first signal, restore default handling so a second one kills immediately.
	context.AfterFunc(ctx, stop)
	listener, err := net.Listen("tcp", cfg.addr)
	if err != nil {
		return fmt.Errorf("listen on %s: %w", cfg.addr, err)
	}
	return serve(ctx, listener, logger, cfg.shutdownTimeout)
}

func newServer() *http.Server {
	mux := http.NewServeMux()
	mux.Handle("GET /healthz", health.Handler())
	return &http.Server{
		Handler:           mux,
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       15 * time.Second,
		WriteTimeout:      30 * time.Second,
		IdleTimeout:       60 * time.Second,
	}
}

// serve runs the HTTP server on listener until ctx is done, then drains in-flight requests for at
// most grace before returning.
func serve(ctx context.Context, listener net.Listener, logger *slog.Logger, grace time.Duration) error {
	server := newServer()
	served := make(chan error, 1)
	go func() { served <- server.Serve(listener) }()
	logger.Info("listening", "addr", listener.Addr().String())

	select {
	case err := <-served:
		return fmt.Errorf("serve: %w", err)
	case <-ctx.Done():
	}

	logger.Info("shutting down")
	shutdownCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), grace)
	defer cancel()
	if err := server.Shutdown(shutdownCtx); err != nil {
		return fmt.Errorf("shutdown: %w", err)
	}
	if err := <-served; !errors.Is(err, http.ErrServerClosed) {
		return fmt.Errorf("serve: %w", err)
	}
	return nil
}
