// Package health serves the liveness endpoint used by container probes.
package health

import (
	"io"
	"net/http"
)

// Handler reports that the process is up. Method routing (GET and HEAD only) belongs to the mux
// that mounts it, so the handler only writes the response.
func Handler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Cache-Control", "no-store")
		_, _ = io.WriteString(w, "{\"status\":\"ok\"}\n")
	})
}
