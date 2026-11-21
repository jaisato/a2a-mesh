package telemetry

import (
	"context"
	"slices"
	"testing"

	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
	"go.opentelemetry.io/otel/trace"
)

func TestRedactionDropsDisallowedKeysAndScrubsTextAndIdentities(t *testing.T) {
	exp := tracetest.NewInMemoryExporter()
	res := resource.NewSchemaless(
		attribute.String("service.name", "mesh-ops-agent"),
		attribute.String("deployment.environment.name", "test"),
		attribute.String("secret.token", "eyJ-never"),
	)
	tp := sdktrace.NewTracerProvider(
		sdktrace.WithResource(res),
		sdktrace.WithSpanProcessor(NewSimpleRedactingProcessor(exp)),
	)
	t.Cleanup(func() { _ = tp.Shutdown(context.Background()) })

	tid, _ := trace.TraceIDFromHex("4bf92f3577b34da6a3ce929d0e0e4736")
	sid, _ := trace.SpanIDFromHex("00f067aa0ba902b7")
	linkCtx := trace.NewSpanContext(trace.SpanContextConfig{
		TraceID: tid, SpanID: sid, TraceFlags: trace.FlagsSampled,
	})

	_, span := tp.Tracer("test").Start(
		context.Background(),
		"SendMessage",
		trace.WithLinks(trace.Link{
			SpanContext: linkCtx,
			Attributes: []attribute.KeyValue{
				attribute.String("a2a.method.name", "SendMessage"),
				attribute.String("gen_ai.prompt", "secret link prompt"),
			},
		}),
	)
	span.SetAttributes(
		attribute.String("a2a.method.name", "SendMessage"),
		attribute.String("a2a.task.id", "2859eab8-8458-4a3e-972e-f52588672d68"),
		attribute.Int64("gen_ai.usage.input_tokens", 12),
		attribute.Float64("observatory.cost.usd", 0.002),
		attribute.Bool("mesh.stage", true),
		attribute.String("mesh.result", "12345678Z"),
		attribute.String("mesh.skill", "free text with spaces"),
		attribute.String("gen_ai.prompt", "secret prompt"),
		attribute.String("approval.token", "eyJ-secret"),
		attribute.StringSlice("mesh.outcome", []string{"secret-a", "secret-b"}),
		attribute.BoolSlice("observatory.route", []bool{true}),
		attribute.Int64Slice("gen_ai.tool.type", []int64{1, 2}),
		attribute.Float64Slice("gen_ai.tool.name", []float64{1.5}),
	)
	span.AddEvent("exception", trace.WithAttributes(
		attribute.String("exception.type", "PermissionDenied"),
		attribute.String("exception.message", "leaked secret text"),
	))
	span.AddEvent("gen_ai.content.prompt", trace.WithAttributes(
		attribute.String("gen_ai.prompt", "dropped content event"),
	))
	span.AddEvent("custom event with NIF 12345678Z", trace.WithAttributes(
		attribute.String("exception.type", "Custom"),
	))
	span.SetStatus(codes.Error, "secret error description")
	span.End()

	spans := exp.GetSpans()
	if len(spans) != 1 {
		t.Fatalf("got %d spans, want 1", len(spans))
	}
	got := spans[0]
	if got.Name != "SendMessage" {
		t.Fatalf("name = %q", got.Name)
	}
	if got.Status.Code != codes.Error || got.Status.Description != "" {
		t.Fatalf("status = %+v, want error with empty description", got.Status)
	}

	attrs := attrMap(got.Attributes)
	if attrs["a2a.method.name"].AsString() != "SendMessage" {
		t.Fatalf("a2a.method.name = %v", attrs["a2a.method.name"])
	}
	// UUID containing 8 digits + letter inside a hex segment must NOT trigger the NIF regex.
	if attrs["a2a.task.id"].AsString() != "2859eab8-8458-4a3e-972e-f52588672d68" {
		t.Fatalf("a2a.task.id = %v", attrs["a2a.task.id"])
	}
	if attrs["mesh.result"].AsString() != Redacted || attrs["mesh.skill"].AsString() != Redacted {
		t.Fatalf("expected redaction, got result=%v skill=%v", attrs["mesh.result"], attrs["mesh.skill"])
	}
	if _, leaked := attrs["gen_ai.prompt"]; leaked {
		t.Fatal("gen_ai.prompt must be dropped")
	}
	if _, leaked := attrs["approval.token"]; leaked {
		t.Fatal("approval.token must be dropped")
	}
	if !slices.Equal(attrs["mesh.outcome"].AsStringSlice(), []string{Redacted, Redacted}) {
		t.Fatalf("mesh.outcome = %v", attrs["mesh.outcome"])
	}
	if !slices.Equal(attrs["observatory.route"].AsBoolSlice(), []bool{true}) ||
		!slices.Equal(attrs["gen_ai.tool.type"].AsInt64Slice(), []int64{1, 2}) ||
		!slices.Equal(attrs["gen_ai.tool.name"].AsFloat64Slice(), []float64{1.5}) {
		t.Fatalf("typed slices = %v", attrs)
	}
	if len(got.Events) != 2 || got.Events[0].Name != "exception" || got.Events[1].Name != Redacted {
		t.Fatalf("events = %+v", got.Events)
	}
	evAttrs := attrMap(got.Events[0].Attributes)
	if len(evAttrs) != 1 || evAttrs["exception.type"].AsString() != "PermissionDenied" {
		t.Fatalf("event attrs = %+v", evAttrs)
	}
	if len(got.Links) != 1 {
		t.Fatalf("links = %+v", got.Links)
	}
	linkAttrs := attrMap(got.Links[0].Attributes)
	if len(linkAttrs) != 1 || linkAttrs["a2a.method.name"].AsString() != "SendMessage" {
		t.Fatalf("link attrs = %+v", linkAttrs)
	}
	resAttrs := attrMap(got.Resource.Attributes())
	if _, leaked := resAttrs["secret.token"]; leaked {
		t.Fatal("secret.token must be dropped from resource")
	}
	if resAttrs["service.name"].AsString() != "mesh-ops-agent" {
		t.Fatalf("service.name = %v", resAttrs["service.name"])
	}
}

func TestSafeNameAndSafeValueEdgeCases(t *testing.T) {
	if SafeName("invoke_agent ops-agent") != "invoke_agent ops-agent" {
		t.Fatal("valid span name must pass")
	}
	for _, bad := range []string{"", "line\nbreak", "user X1234567A"} {
		if SafeName(bad) != Redacted {
			t.Fatalf("SafeName(%q) must redact", bad)
		}
	}
	for _, bad := range []string{"ES7921000813610123456789", "value with spaces"} {
		if SafeValue(bad) != Redacted {
			t.Fatalf("SafeValue(%q) must redact", bad)
		}
	}
	if RedactAttributes(nil, SpanKeys) != nil {
		t.Fatal("nil attributes must stay nil")
	}
	if RedactSpan(nil) != nil {
		t.Fatal("nil span must stay nil")
	}
}

func TestBatchRedactingProcessorFlushes(t *testing.T) {
	exp := tracetest.NewInMemoryExporter()
	proc := NewBatchRedactingProcessor(exp)
	tp := sdktrace.NewTracerProvider(sdktrace.WithSpanProcessor(proc))
	_, span := tp.Tracer("test").Start(context.Background(), "open_ticket")
	span.SetAttributes(attribute.String("mesh.skill", "open_ticket"), attribute.String("approval", "eyJ-secret"))
	span.End()
	if err := proc.ForceFlush(context.Background()); err != nil {
		t.Fatal(err)
	}
	spans := exp.GetSpans()
	if err := tp.Shutdown(context.Background()); err != nil {
		t.Fatal(err)
	}
	if len(spans) != 1 {
		t.Fatalf("got %d spans, want 1", len(spans))
	}
	if _, leaked := attrMap(spans[0].Attributes)["approval"]; leaked {
		t.Fatal("approval must be dropped")
	}
}

func attrMap(attrs []attribute.KeyValue) map[string]attribute.Value {
	out := make(map[string]attribute.Value, len(attrs))
	for _, kv := range attrs {
		out[string(kv.Key)] = kv.Value
	}
	return out
}
