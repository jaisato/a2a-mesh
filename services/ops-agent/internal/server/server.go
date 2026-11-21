// Package server is the ops agent's A2A 1.0 front: the JSON-RPC binding of a2a-go behind the same
// HTTP rules as comms-agent (ADR-0003, ADR-0006): OAuth2 Bearer + per-skill scopes, only
// A2A-Version 1.0, RFC 9457 problem bodies for HTTP errors, a 256 KiB body cap and nothing from
// the request echoed back.
package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"mime"
	"net/http"
	"regexp"
	"strconv"
	"strings"

	"github.com/a2aproject/a2a-go/v2/a2asrv"
	"github.com/a2aproject/a2a-go/v2/a2asrv/taskstore"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/trace"

	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/auth"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/card"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/health"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/telemetry"
)

// MaxRequestBytes caps every JSON-RPC body, as in comms-agent.
const MaxRequestBytes = 256 << 10

// New mounts the signed card, its JWKS, the liveness probe and the JSON-RPC endpoint at "/" without
// bearer authentication (for unit tests and TCK conformance).
func New(signed card.Signed, executor a2asrv.AgentExecutor, tasks taskstore.Store, logger *slog.Logger) http.Handler {
	return NewWithAuth(signed, executor, tasks, logger, telemetry.Noop(), nil)
}

// NewWithTelemetry mounts the A2A server with OpenTelemetry spans, W3C propagation and metrics.
func NewWithTelemetry(
	signed card.Signed,
	executor a2asrv.AgentExecutor,
	tasks taskstore.Store,
	logger *slog.Logger,
	rec *telemetry.Recorder,
) http.Handler {
	return NewWithAuth(signed, executor, tasks, logger, rec, nil)
}

// NewWithAuth mounts the A2A server with OpenTelemetry instrumentation and OAuth2 Bearer
// verification on POST / when verifier is non-nil.
func NewWithAuth(
	signed card.Signed,
	executor a2asrv.AgentExecutor,
	tasks taskstore.Store,
	logger *slog.Logger,
	rec *telemetry.Recorder,
	verifier *auth.Verifier,
) http.Handler {
	if rec == nil {
		rec = telemetry.Noop()
	}
	handler := a2asrv.NewHandler(executor, a2asrv.WithTaskStore(tasks),
		a2asrv.WithCallInterceptors(a2asrv.NewErrorSanitizer()), a2asrv.WithLogger(logger))
	mux := http.NewServeMux()
	mux.Handle("/.well-known/agent-card.json", only(http.MethodGet, static(signed.Card)))
	mux.Handle("/.well-known/jwks.json", only(http.MethodGet, static(signed.JWKS)))
	mux.Handle("/healthz", only(http.MethodGet, health.Handler()))
	mux.Handle("/{$}", only(http.MethodPost, gate(a2asrv.NewJSONRPCHandler(handler), MaxRequestBytes, rec, verifier)))
	mux.Handle("/", http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { problem(w, http.StatusNotFound) }))
	return mux
}

// problem writes an RFC 9457 body with type, title and status only.
func problem(w http.ResponseWriter, status int) {
	body := `{"type":"about:blank","title":` + strconv.Quote(http.StatusText(status)) + `,"status":` +
		strconv.Itoa(status) + "}"
	w.Header().Set("Content-Type", "application/problem+json")
	w.Header().Set("Content-Length", strconv.Itoa(len(body)))
	w.WriteHeader(status)
	_, _ = io.WriteString(w, body)
}

// problemAuth writes an RFC 9457 auth error carrying a fixed machine code and WWW-Authenticate.
func problemAuth(w http.ResponseWriter, status int, code, wwwAuth string) {
	if wwwAuth != "" {
		w.Header().Set("WWW-Authenticate", wwwAuth)
	}
	body := `{"type":"about:blank","title":` + strconv.Quote(http.StatusText(status)) + `,"status":` +
		strconv.Itoa(status) + `,"code":` + strconv.Quote(code) + "}"
	w.Header().Set("Content-Type", "application/problem+json")
	w.Header().Set("Content-Length", strconv.Itoa(len(body)))
	w.WriteHeader(status)
	_, _ = io.WriteString(w, body)
}

func only(method string, next http.Handler) http.Handler {
	allow := method
	if method == http.MethodGet {
		allow = "GET, HEAD"
	}
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != method && (method != http.MethodGet || r.Method != http.MethodHead) {
			w.Header().Set("Allow", allow)
			problem(w, http.StatusMethodNotAllowed)
			return
		}
		next.ServeHTTP(w, r)
	})
}

func static(body []byte) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write(body)
	})
}

type rawBodyKey struct{}

var v1 = regexp.MustCompile(`^1\.0(\.[0-9]+)?$`)

// messages replaces every JSON-RPC error message, the SDK's included, so no error repeats the
// request (a version, a decoder complaint about a character, an id).
var messages = map[int]string{
	-32700: "Parse error",
	-32600: "Invalid request",
	-32601: "Method not found",
	-32602: "Invalid params",
	-32603: "Internal error",
	-32001: "Task not found",
	-32002: "Task not cancelable",
	-32003: "Push notifications are not supported",
	-32004: "Unsupported operation",
	-32005: "Unsupported content type",
	-32006: "Invalid agent response",
	-32007: "Extended agent card not configured",
	-32008: "Extension support required",
	-32009: "This agent only supports A2A-Version 1.0; a missing header means 0.3",
	-31401: "Unauthenticated",
	-31403: "Unauthorized",
}

var allowedMethods = map[string]bool{
	"SendMessage":          true,
	"GetTask":              true,
	"CancelTask":           true,
	"ListTasks":            true,
	"SendStreamingMessage": true,
	"SubscribeToTask":      true,
	"GetExtendedAgentCard": true,
}

func allowMethod(name string) string {
	if allowedMethods[name] {
		return name
	}
	return "unknown"
}

func rpcErrorType(code int) string {
	switch code {
	case -32001:
		return "TaskNotFoundError"
	case -32002:
		return "TaskNotCancelableError"
	case -32004:
		return "UnsupportedOperationError"
	case -32009:
		return "VersionNotSupportedError"
	case -32600:
		return "InvalidRequestError"
	case -32601:
		return "MethodNotFoundError"
	case -32602:
		return "InvalidParamsError"
	case -32700:
		return "ParseError"
	default:
		return "JsonRpcError"
	}
}

func recordRPCResponse(ctx context.Context, span trace.Span, rec *telemetry.Recorder, method string, body []byte) {
	var envelope struct {
		Error  *rpcErr `json:"error"`
		Result struct {
			ID     string `json:"id"`
			Status struct {
				State string `json:"state"`
			} `json:"status"`
			Task *struct {
				ID     string `json:"id"`
				Status struct {
					State string `json:"state"`
				} `json:"status"`
			} `json:"task"`
		} `json:"result"`
	}
	if json.Unmarshal(body, &envelope) != nil {
		return
	}
	if envelope.Error != nil {
		rec.RecordA2AError(ctx, span, method, rpcErrorType(envelope.Error.Code))
		return
	}
	taskID, taskState := envelope.Result.ID, envelope.Result.Status.State
	if envelope.Result.Task != nil {
		taskID, taskState = envelope.Result.Task.ID, envelope.Result.Task.Status.State
	}
	if taskID != "" {
		span.SetAttributes(attribute.String("a2a.task.id", taskID))
	}
	if taskState != "" {
		span.SetAttributes(attribute.String("a2a.task.state", taskState))
	}
}

func requiredScopes(method, skill string) []string {
	if method == "SendMessage" {
		switch skill {
		case card.SkillPropose:
			return []string{card.ScopePropose}
		case card.SkillOpen:
			return []string{card.ScopeOpen}
		}
	}
	return []string{card.ScopePropose, card.ScopeOpen}
}

// gate checks a JSON-RPC request before the SDK reads it: OAuth2 Bearer + per-skill scope (when
// verifier is non-nil), application/json, at most maxBytes (declared or streamed), exactly one
// A2A-Version 1.0 (header, or query parameter as the SDK allows) and no method the card does not
// offer (streaming, extended card). The body read here is handed to the skills through the context
// so they hash the bytes as received.
func gate(next http.Handler, maxBytes int64, rec *telemetry.Recorder, verifier *auth.Verifier) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var (
			caller auth.Caller
			authed bool
		)
		if verifier != nil {
			c, err := verifier.VerifyHeader(r.Context(), r.Header.Get("Authorization"))
			if err != nil {
				authErr := &auth.Error{Status: http.StatusUnauthorized, Code: "invalid_token"}
				_ = errors.As(err, &authErr)
				problemAuth(w, authErr.Status, authErr.Code, authErr.WWWAuthenticate())
				return
			}
			caller, authed = c, true
		}
		if mediaType, _, err := mime.ParseMediaType(r.Header.Get("Content-Type")); err != nil || mediaType != "application/json" {
			problem(w, http.StatusUnsupportedMediaType)
			return
		}
		if r.ContentLength > maxBytes {
			problem(w, http.StatusRequestEntityTooLarge)
			return
		}
		body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxBytes))
		if err != nil {
			status, tooLarge := http.StatusBadRequest, new(http.MaxBytesError)
			if errors.As(err, &tooLarge) {
				status = http.StatusRequestEntityTooLarge
			}
			problem(w, status)
			return
		}
		var envelope struct {
			ID     json.RawMessage `json:"id"`
			Method string          `json:"method"`
			Params struct {
				Message struct {
					Metadata map[string]any `json:"metadata"`
				} `json:"message"`
			} `json:"params"`
		}
		_ = json.Unmarshal(body, &envelope) // a broken body is the SDK's parse error
		if authed {
			skill, _ := envelope.Params.Message.Metadata[SkillKey].(string)
			if !caller.HasAnyScope(requiredScopes(envelope.Method, skill)...) {
				problemAuth(w, http.StatusForbidden, "insufficient_scope", `Bearer error="insufficient_scope"`)
				return
			}
		}
		id := envelope.ID
		if !validID(id) {
			id = json.RawMessage("null")
		}
		method := allowMethod(envelope.Method)
		ctx := rec.Extract(r.Context(), r.Header)
		if authed {
			ctx = auth.WithCaller(ctx, caller)
		}
		ctx, span := rec.StartA2AServer(ctx, method)
		defer span.End()

		versions := r.Header.Values("A2A-Version")
		if query := r.URL.Query().Get("A2A-Version"); len(versions) == 0 && query != "" {
			versions = []string{query}
		}
		switch {
		case len(versions) != 1 || !v1.MatchString(strings.TrimSpace(versions[0])):
			rec.RecordA2AError(ctx, span, method, "VersionNotSupportedError")
			rpcError(w, id, -32009)
			return
		// The card declares neither streaming nor an extended card.
		case envelope.Method == "SendStreamingMessage" || envelope.Method == "SubscribeToTask" ||
			envelope.Method == "GetExtendedAgentCard":
			rec.RecordA2AError(ctx, span, method, "UnsupportedOperationError")
			rpcError(w, id, -32004)
			return
		}
		r.Body = io.NopCloser(bytes.NewReader(body))
		recorded := &recorder{header: w.Header(), status: http.StatusOK}
		next.ServeHTTP(recorded, r.WithContext(context.WithValue(ctx, rawBodyKey{}, body)))
		out := sanitize(recorded.body.Bytes())
		recordRPCResponse(ctx, span, rec, method, out)
		w.WriteHeader(recorded.status)
		_, _ = w.Write(out)
	})
}

// validID is a JSON-RPC id worth echoing: a string or a number, as the request sent it.
func validID(id json.RawMessage) bool {
	var value any
	if json.Unmarshal(id, &value) != nil {
		return false
	}
	switch value.(type) {
	case string, float64:
		return true
	}
	return false
}

type rpcErr struct {
	Code    int             `json:"code"`
	Message string          `json:"message"`
	Data    json.RawMessage `json:"data,omitempty"`
}

func rpcError(w http.ResponseWriter, id json.RawMessage, code int) {
	body, _ := json.Marshal(map[string]any{"jsonrpc": "2.0", "id": id, "error": rpcErr{Code: code, Message: messages[code]}})
	w.Header().Set("Content-Type", "application/json")
	_, _ = w.Write(append(body, '\n'))
}

// sanitize rewrites the message of a JSON-RPC error response to the fixed text of its code; data
// (the SDK's google.rpc.ErrorInfo: reason, domain, timestamp) stays.
func sanitize(body []byte) []byte {
	var response map[string]json.RawMessage
	if json.Unmarshal(body, &response) != nil || response["error"] == nil {
		return body
	}
	var e rpcErr
	if json.Unmarshal(response["error"], &e) != nil {
		return body
	}
	e.Message = messages[e.Code]
	if e.Message == "" {
		e.Message = "Error"
	}
	response["error"], _ = json.Marshal(e)
	out, _ := json.Marshal(response)
	return append(out, '\n')
}

// recorder buffers a non-streaming JSON-RPC response so sanitize can rewrite it.
type recorder struct {
	header http.Header
	status int
	body   bytes.Buffer
}

func (r *recorder) Header() http.Header         { return r.header }
func (r *recorder) Write(p []byte) (int, error) { return r.body.Write(p) }
func (r *recorder) WriteHeader(status int)      { r.status = status }
