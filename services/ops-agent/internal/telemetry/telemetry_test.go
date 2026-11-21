package telemetry

import (
	"context"
	"net/http"
	"testing"

	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/metric"
	sdkmetric "go.opentelemetry.io/otel/sdk/metric"
	"go.opentelemetry.io/otel/sdk/metric/metricdata"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
)

func envMap(m map[string]string) func(string) string {
	return func(k string) string { return m[k] }
}

func TestEndpointsAndSamplers(t *testing.T) {
	if Exports("TRACES", envMap(nil)) {
		t.Fatal("exports must be false when endpoint is unset")
	}
	if got := SignalEndpoint("TRACES", "/v1/traces", envMap(nil)); got != "" {
		t.Fatalf("got %q, want empty", got)
	}
	base := envMap(map[string]string{"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318///"})
	if !Exports("TRACES", base) || SignalEndpoint("TRACES", "/v1/traces", base) != "http://collector:4318/v1/traces" {
		t.Fatal("base endpoint must resolve with default path")
	}
	if SignalEndpoint("METRICS", "/v1/metrics", base) != "http://collector:4318/v1/metrics" {
		t.Fatal("metrics endpoint mismatch")
	}
	specific := envMap(map[string]string{
		"OTEL_EXPORTER_OTLP_ENDPOINT":        "http://collector:4318",
		"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://traces:4318/custom",
		"OTEL_TRACES_EXPORTER":               "none",
	})
	if SignalEndpoint("TRACES", "/v1/traces", specific) != "http://traces:4318/custom" {
		t.Fatal("signal-specific endpoint must win")
	}
	if Exports("TRACES", specific) {
		t.Fatal("OTEL_TRACES_EXPORTER=none must disable export")
	}

	for name, values := range map[string]map[string]string{
		"default":                  nil,
		"always_on":                {"OTEL_TRACES_SAMPLER": "always_on"},
		"always_off":               {"OTEL_TRACES_SAMPLER": "always_off"},
		"traceidratio":             {"OTEL_TRACES_SAMPLER": "traceidratio", "OTEL_TRACES_SAMPLER_ARG": "0.25"},
		"parentbased_always_off":   {"OTEL_TRACES_SAMPLER": "parentbased_always_off"},
		"parentbased_traceidratio": {"OTEL_TRACES_SAMPLER": "parentbased_traceidratio", "OTEL_TRACES_SAMPLER_ARG": "bad"},
		"clamped_low":              {"OTEL_TRACES_SAMPLER": "traceidratio", "OTEL_TRACES_SAMPLER_ARG": "-2"},
		"clamped_high":             {"OTEL_TRACES_SAMPLER": "traceidratio", "OTEL_TRACES_SAMPLER_ARG": "9"},
		"nan":                      {"OTEL_TRACES_SAMPLER": "traceidratio", "OTEL_TRACES_SAMPLER_ARG": "NaN"},
		"inf":                      {"OTEL_TRACES_SAMPLER": "traceidratio", "OTEL_TRACES_SAMPLER_ARG": "+Inf"},
	} {
		if Sampler(envMap(values)) == nil {
			t.Fatalf("%s sampler is nil", name)
		}
	}
}

func TestSetupResourceMetricFilterAndPropagation(t *testing.T) {
	spans := tracetest.NewInMemoryExporter()
	metrics := sdkmetric.NewManualReader()
	provider, err := Setup(
		context.Background(),
		"0.2.0",
		envMap(map[string]string{"MESH_ENV": "local", "OTEL_SERVICE_NAME": "custom-ops"}),
		WithSpanExporter(spans),
		WithMetricReader(metrics),
	)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = provider.Shutdown(context.Background()) })

	rec := provider.Recorder()
	in := http.Header{}
	in.Set("traceparent", "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01")
	ctx := rec.Extract(context.Background(), in)
	ctx, srv := rec.StartA2AServer(ctx, "SendMessage")
	out := http.Header{}
	rec.Inject(ctx, out)
	if got := out.Get("Traceparent"); got == "" || got[:35] != "00-4bf92f3577b34da6a3ce929d0e0e4736" {
		t.Fatalf("injected traceparent = %q", got)
	}
	ctx, agent := rec.StartInvokeAgent(ctx, "ops-agent", "0.2.0")
	ctx, side := rec.StartSideEffect(ctx, "open_ticket")
	rec.RecordSideEffect(ctx, side, "open_ticket", "opened", false)
	side.End()
	agent.End()
	rec.RecordA2AError(ctx, srv, "SendMessage", "VersionNotSupportedError")
	srv.End()

	gotSpans := spans.GetSpans()
	if len(gotSpans) != 3 {
		t.Fatalf("got %d spans, want 3", len(gotSpans))
	}
	res := attrMap(gotSpans[0].Resource.Attributes())
	if res["service.name"].AsString() != "custom-ops" ||
		res["service.version"].AsString() != "0.2.0" ||
		res["deployment.environment.name"].AsString() != "local" {
		t.Fatalf("resource = %v", res)
	}

	var rm metricdata.ResourceMetrics
	if err := metrics.Collect(context.Background(), &rm); err != nil {
		t.Fatal(err)
	}
	seen := map[string]bool{}
	for _, sm := range rm.ScopeMetrics {
		for _, m := range sm.Metrics {
			seen[m.Name] = true
			if sum, ok := m.Data.(metricdata.Sum[int64]); ok {
				for _, dp := range sum.DataPoints {
					for _, kv := range dp.Attributes.ToSlice() {
						if !MetricKeys[string(kv.Key)] {
							t.Fatalf("disallowed metric attribute %q", kv.Key)
						}
					}
				}
			}
		}
	}
	if !seen["mesh.side_effects"] || !seen["mesh.a2a.errors"] {
		t.Fatalf("metrics seen = %v", seen)
	}

	// Nil-safe helpers and OTLP-enabled setup without network traffic.
	Noop().Inject(context.Background(), nil)
	_ = Noop().Extract(context.Background(), nil)
	Fail(nil, "noop")
	p2, err := Setup(context.Background(), "", envMap(map[string]string{
		"OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:1",
	}))
	if err != nil {
		t.Fatal(err)
	}
	_ = p2.Shutdown(context.Background())

	// Also verify NewRecorder handles nil providers cleanly and metric views drop disallowed keys.
	rNil := NewRecorder(nil, nil, nil)
	rNil.RecordSideEffect(context.Background(), nil, "open_ticket", "opened", false)
	rNil.RecordA2AError(context.Background(), nil, "GetTask", "TaskNotFoundError")
	filtered, err := provider.meterProvider.Meter("test").Int64Counter("mesh.custom")
	if err != nil {
		t.Fatal(err)
	}
	filtered.Add(context.Background(), 1, metric.WithAttributes(
		attribute.String("mesh.skill", "open_ticket"),
		attribute.String("secret.key", "never-exported"),
	))
	var rm2 metricdata.ResourceMetrics
	if err := metrics.Collect(context.Background(), &rm2); err != nil {
		t.Fatal(err)
	}
	for _, sm := range rm2.ScopeMetrics {
		for _, m := range sm.Metrics {
			if m.Name != "mesh.custom" {
				continue
			}
			for _, dp := range m.Data.(metricdata.Sum[int64]).DataPoints {
				for _, kv := range dp.Attributes.ToSlice() {
					if string(kv.Key) == "secret.key" {
						t.Fatal("disallowed metric attribute leaked past view filter")
					}
				}
			}
		}
	}
}
