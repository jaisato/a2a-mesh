package server

import (
	"bytes"
	"context"
	"crypto/ecdsa"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"go.opentelemetry.io/otel/codes"
	sdkmetric "go.opentelemetry.io/otel/sdk/metric"
	"go.opentelemetry.io/otel/sdk/metric/metricdata"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
	"go.opentelemetry.io/otel/trace"

	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/approval"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/approvaltest"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/card"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/contracts"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/jose"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/telemetry"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/tickets"
)

func TestTelemetryPropagatesW3CContextAndLeaksNoSecretsOrPII(t *testing.T) {
	spans := tracetest.NewInMemoryExporter()
	metrics := sdkmetric.NewManualReader()
	provider, err := telemetry.Setup(
		t.Context(),
		card.Version,
		func(k string) string {
			if k == "MESH_ENV" {
				return "test"
			}
			return ""
		},
		telemetry.WithSpanExporter(spans),
		telemetry.WithMetricReader(metrics),
	)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = provider.Shutdown(context.Background()) })

	v, err := contracts.New()
	if err != nil {
		t.Fatal(err)
	}
	policy, err := tickets.DefaultPolicy()
	if err != nil {
		t.Fatal(err)
	}
	key, err := jose.LoadPrivateKey(filepath.Join(fixtures, "agent-card-signing", "test-key.pem"))
	if err != nil {
		t.Fatal(err)
	}
	signed, err := card.Sign(t.Context(), card.Unsigned("http://ops.test.invalid"), key, "http://ops.test.invalid/.well-known/jwks.json")
	if err != nil {
		t.Fatal(err)
	}
	approver := approvaltest.NewKey(t)
	store := tickets.NewMemory(time.Now)
	pinned := map[string]*ecdsa.PublicKey{approver.Kid: &approver.Private.PublicKey}
	skills := &Skills{
		Validator: v,
		Policy:    policy,
		Port:      store,
		Now:       time.Now,
		Logger:    slog.New(slog.DiscardHandler),
		Verifier:  approval.NewVerifier(pinned, v, card.Name, time.Now),
		Telemetry: provider.Recorder(),
	}
	handler := NewWithTelemetry(signed, skills, NewTasks(DefaultMaxTasks, DefaultTaskTTL, time.Now),
		slog.New(slog.DiscardHandler), provider.Recorder())
	srv := httptest.NewServer(handler)
	t.Cleanup(srv.Close)

	a := &agent{url: srv.URL, signed: signed, approver: approver, store: store, v: v}
	const (
		traceID      = "4bf92f3577b34da6a3ce929d0e0e4736"
		parentSpanID = "00f067aa0ba902b7"
		traceparent  = "00-" + traceID + "-" + parentSpanID + "-01"
	)
	headers := map[string]string{"A2A-Version": "1.0", "traceparent": traceparent}

	// 1. propose_ticket with canary incident text and Spanish PII
	proposeCanary := "CANARY-PROPOSE-TEXT-551"
	nifCanary := "12345678Z"
	ibanCanary := "ES7921000813610123456789"
	proposeData := strings.Replace(
		string(fixture(t, "propose-ticket-input.v1", "r2n-signalling-fault")),
		"Avería de señalización",
		proposeCanary+" "+nifCanary+" "+ibanCanary,
		1,
	)
	proposeBody := `{"jsonrpc":"2.0","id":"p1","method":"SendMessage","params":{"message":{"messageId":"m-p1","role":"ROLE_USER","metadata":{"mesh.skill":"propose_ticket"},"parts":[{"data":` + proposeData + `}]}}}`
	proposeResp := a.rpc(t, proposeBody, headers)
	proposeTask := proposeResp["result"].(map[string]any)["task"].(map[string]any)
	if state(proposeTask) != "TASK_STATE_COMPLETED" {
		t.Fatalf("propose = %v", proposeTask)
	}

	// 2. GetTask under the same W3C traceparent
	getResp := a.rpc(t, `{"jsonrpc":"2.0","id":"g1","method":"GetTask","params":{"id":"`+proposeTask["id"].(string)+`"}}`, headers)
	if getResp["error"] != nil {
		t.Fatalf("getTask = %v", getResp)
	}

	// 3. open_ticket approved (completed) + tampered (rejected)
	proposal := bytes.Replace(
		proposalFixture(t, "r2n-infrastructure-p2"),
		[]byte("Fallo de enclavamiento"),
		[]byte("CANARY-TICKET-TEXT-772 "+nifCanary),
		1,
	)
	token := a.approve(t, proposal, nil)
	openBody := `{"jsonrpc":"2.0","id":"o1","method":"SendMessage","params":{"message":{"messageId":"m-o1","role":"ROLE_USER","metadata":{"mesh.skill":"open_ticket"},"parts":[{"data":` +
		openInput("act-r2n-ticket", string(proposal), token) + `}]}}}`
	openResp := a.rpc(t, openBody, headers)
	if state(openResp["result"].(map[string]any)["task"].(map[string]any)) != "TASK_STATE_COMPLETED" {
		t.Fatalf("open = %v", openResp)
	}

	tampered := bytes.Replace(proposal, []byte(`"P2"`), []byte(`"P1"`), 1)
	tamperedBody := `{"jsonrpc":"2.0","id":"o2","method":"SendMessage","params":{"message":{"messageId":"m-o2","role":"ROLE_USER","metadata":{"mesh.skill":"open_ticket"},"parts":[{"data":` +
		openInput("act-r2n-ticket", string(tampered), token) + `}]}}}`
	rejectedResp := a.rpc(t, tamperedBody, headers)
	if state(rejectedResp["result"].(map[string]any)["task"].(map[string]any)) != "TASK_STATE_REJECTED" {
		t.Fatalf("tampered = %v", rejectedResp)
	}

	// 4. Unsupported A2A-Version + unsupported streaming method + unknown task error
	_ = a.rpc(t, `{"jsonrpc":"2.0","id":"e1","method":"GetTask","params":{"id":"missing"}}`,
		map[string]string{"A2A-Version": "0.3", "traceparent": traceparent})
	_ = a.rpc(t, `{"jsonrpc":"2.0","id":"e2","method":"SendStreamingMessage","params":{}}`, headers)
	_ = a.rpc(t, `{"jsonrpc":"2.0","id":"e3","method":"GetTask","params":{"id":"missing-task"}}`, headers)

	got := spans.GetSpans()
	if len(got) == 0 {
		t.Fatal("expected recorded spans")
	}

	serverIDs := map[string]bool{}
	agentIDs := map[string]bool{}
	openResults := map[string]bool{}
	for _, sp := range got {
		if sp.SpanContext.TraceID().String() != traceID {
			t.Fatalf("span %q trace_id = %s, want %s", sp.Name, sp.SpanContext.TraceID(), traceID)
		}
		if sp.SpanKind == trace.SpanKindServer {
			if sp.Parent.SpanID().String() != parentSpanID {
				t.Fatalf("server span %q parent = %s, want %s", sp.Name, sp.Parent.SpanID(), parentSpanID)
			}
			serverIDs[sp.SpanContext.SpanID().String()] = true
		}
		if sp.Name == "invoke_agent ops-agent" {
			agentIDs[sp.SpanContext.SpanID().String()] = true
		}
	}
	if len(agentIDs) != 3 {
		t.Fatalf("got %d invoke_agent spans, want 3", len(agentIDs))
	}

	var dump strings.Builder
	for _, sp := range got {
		if sp.Name == "invoke_agent ops-agent" && !serverIDs[sp.Parent.SpanID().String()] {
			t.Fatalf("invoke_agent parent %s not a server span", sp.Parent.SpanID())
		}
		if sp.Name == "open_ticket" {
			if !agentIDs[sp.Parent.SpanID().String()] {
				t.Fatalf("open_ticket parent %s not an invoke_agent span", sp.Parent.SpanID())
			}
			for _, kv := range sp.Attributes {
				if string(kv.Key) == "mesh.result" {
					openResults[kv.Value.AsString()] = true
					if kv.Value.AsString() == "approval_payload" && (sp.Status.Code != codes.Error || sp.Status.Description != "") {
						t.Fatalf("rejected open_ticket status = %+v", sp.Status)
					}
				}
			}
		}
		dump.WriteString(sp.Name + " " + sp.Status.Description + " ")
		for _, kv := range sp.Attributes {
			if !telemetry.SpanKeys[string(kv.Key)] {
				t.Fatalf("disallowed span attribute %q on %q", kv.Key, sp.Name)
			}
			dump.WriteString(fmt.Sprintf("%s=%v ", kv.Key, kv.Value.Emit()))
		}
		for _, kv := range sp.Resource.Attributes() {
			if !telemetry.ResourceKeys[string(kv.Key)] {
				t.Fatalf("disallowed resource attribute %q", kv.Key)
			}
			dump.WriteString(fmt.Sprintf("%s=%v ", kv.Key, kv.Value.Emit()))
		}
		for _, ev := range sp.Events {
			dump.WriteString(ev.Name + " ")
			for _, kv := range ev.Attributes {
				if !telemetry.EventKeys[string(kv.Key)] {
					t.Fatalf("disallowed event attribute %q", kv.Key)
				}
				dump.WriteString(fmt.Sprintf("%s=%v ", kv.Key, kv.Value.Emit()))
			}
		}
	}
	if !openResults["opened"] || !openResults["approval_payload"] {
		t.Fatalf("open_ticket results = %v, want opened and approval_payload", openResults)
	}

	tokenSig := strings.Split(token, ".")[2]
	dumped := dump.String()
	for _, secret := range []string{proposeCanary, "CANARY-TICKET-TEXT-772", nifCanary, ibanCanary, token, tokenSig} {
		if strings.Contains(dumped, secret) {
			t.Fatalf("secret %q leaked into traces", secret)
		}
	}

	var rm metricdata.ResourceMetrics
	if err := metrics.Collect(t.Context(), &rm); err != nil {
		t.Fatal(err)
	}
	seenMetrics := map[string]bool{}
	for _, sm := range rm.ScopeMetrics {
		for _, m := range sm.Metrics {
			seenMetrics[m.Name] = true
			if sum, ok := m.Data.(metricdata.Sum[int64]); ok {
				for _, dp := range sum.DataPoints {
					for _, kv := range dp.Attributes.ToSlice() {
						if !telemetry.MetricKeys[string(kv.Key)] {
							t.Fatalf("disallowed metric attribute %q", kv.Key)
						}
					}
				}
			}
		}
	}
	if !seenMetrics["mesh.side_effects"] || !seenMetrics["mesh.a2a.errors"] {
		t.Fatalf("metrics seen = %v", seenMetrics)
	}
}
