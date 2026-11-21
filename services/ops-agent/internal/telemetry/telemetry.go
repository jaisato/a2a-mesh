package telemetry

import (
	"context"
	"errors"
	"math"
	"net/http"
	"strconv"
	"strings"

	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/exporters/otlp/otlpmetric/otlpmetrichttp"
	"go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracehttp"
	"go.opentelemetry.io/otel/metric"
	noopmetric "go.opentelemetry.io/otel/metric/noop"
	"go.opentelemetry.io/otel/propagation"
	sdkmetric "go.opentelemetry.io/otel/sdk/metric"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/trace"
	nooptrace "go.opentelemetry.io/otel/trace/noop"
)

const (
	// DefaultServiceName is service.name when OTEL_SERVICE_NAME is unset.
	DefaultServiceName = "mesh-ops-agent"
	// Scope is the OpenTelemetry instrumentation scope of ops-agent.
	Scope = "a2a_mesh.ops"
)

// Option customises Setup (primarily to attach in-memory sinks in tests).
type Option func(*setupConfig)

type setupConfig struct {
	spanExporter sdktrace.SpanExporter
	metricReader sdkmetric.Reader
}

// WithSpanExporter attaches an extra span exporter wrapped in NewSimpleRedactingProcessor.
func WithSpanExporter(exporter sdktrace.SpanExporter) Option {
	return func(c *setupConfig) { c.spanExporter = exporter }
}

// WithMetricReader attaches an extra metric reader (such as sdkmetric.NewManualReader).
func WithMetricReader(reader sdkmetric.Reader) Option {
	return func(c *setupConfig) { c.metricReader = reader }
}

// Exports reports whether signal ("TRACES" or "METRICS") should export over OTLP.
func Exports(signal string, getenv func(string) string) bool {
	endpoint := SignalEndpoint(signal, "", getenv)
	mode := strings.TrimSpace(getenv("OTEL_" + signal + "_EXPORTER"))
	if mode == "" {
		mode = "otlp"
	}
	return endpoint != "" && mode != "none"
}

// SignalEndpoint returns the signal-specific OTLP/HTTP endpoint, appending defaultPath to the base
// endpoint when no signal-specific URL is configured.
func SignalEndpoint(signal, defaultPath string, getenv func(string) string) string {
	if specific := strings.TrimSpace(getenv("OTEL_EXPORTER_OTLP_" + signal + "_ENDPOINT")); specific != "" {
		return specific
	}
	base := strings.TrimSpace(getenv("OTEL_EXPORTER_OTLP_ENDPOINT"))
	if base == "" {
		return ""
	}
	return strings.TrimRight(base, "/") + defaultPath
}

// Sampler builds a head sampler from OTEL_TRACES_SAMPLER and OTEL_TRACES_SAMPLER_ARG.
func Sampler(getenv func(string) string) sdktrace.Sampler {
	name := strings.TrimSpace(getenv("OTEL_TRACES_SAMPLER"))
	if name == "" {
		name = "parentbased_always_on"
	}
	ratio := parseRatio(strings.TrimSpace(getenv("OTEL_TRACES_SAMPLER_ARG")))
	switch name {
	case "always_on":
		return sdktrace.AlwaysSample()
	case "always_off":
		return sdktrace.NeverSample()
	case "traceidratio":
		return sdktrace.TraceIDRatioBased(ratio)
	case "parentbased_always_off":
		return sdktrace.ParentBased(sdktrace.NeverSample())
	case "parentbased_traceidratio":
		return sdktrace.ParentBased(sdktrace.TraceIDRatioBased(ratio))
	default:
		return sdktrace.ParentBased(sdktrace.AlwaysSample())
	}
}

func parseRatio(raw string) float64 {
	if raw == "" {
		return 1.0
	}
	value, err := strconv.ParseFloat(raw, 64)
	if err != nil || math.IsNaN(value) || math.IsInf(value, 0) {
		return 1.0
	}
	if value < 0 {
		return 0
	}
	if value > 1 {
		return 1
	}
	return value
}

// Provider owns ops-agent's tracer provider, meter provider and W3C propagator.
type Provider struct {
	tracerProvider *sdktrace.TracerProvider
	meterProvider  *sdkmetric.MeterProvider
	propagator     propagation.TextMapPropagator
	recorder       *Recorder
}

// Setup configures OpenTelemetry for ops-agent without starting OTLP exporters unless
// OTEL_EXPORTER_OTLP_*ENDPOINT is set.
func Setup(ctx context.Context, version string, getenv func(string) string, opts ...Option) (*Provider, error) {
	if getenv == nil {
		getenv = func(string) string { return "" }
	}
	var cfg setupConfig
	for _, opt := range opts {
		if opt != nil {
			opt(&cfg)
		}
	}
	serviceName := strings.TrimSpace(getenv("OTEL_SERVICE_NAME"))
	if serviceName == "" {
		serviceName = DefaultServiceName
	}
	envName := strings.TrimSpace(getenv("MESH_ENV"))
	if envName == "" {
		envName = "production"
	}
	if strings.TrimSpace(version) == "" {
		version = "0.0.0"
	}
	res := resource.NewSchemaless(
		attribute.String("service.name", serviceName),
		attribute.String("service.version", version),
		attribute.String("deployment.environment.name", envName),
	)

	traceOpts := []sdktrace.TracerProviderOption{
		sdktrace.WithResource(res),
		sdktrace.WithSampler(Sampler(getenv)),
	}
	if Exports("TRACES", getenv) {
		exp, err := otlptracehttp.New(ctx, otlptracehttp.WithEndpointURL(SignalEndpoint("TRACES", "/v1/traces", getenv)))
		if err != nil {
			return nil, err
		}
		traceOpts = append(traceOpts, sdktrace.WithSpanProcessor(NewBatchRedactingProcessor(exp)))
	}
	if cfg.spanExporter != nil {
		traceOpts = append(traceOpts, sdktrace.WithSpanProcessor(NewSimpleRedactingProcessor(cfg.spanExporter)))
	}
	tp := sdktrace.NewTracerProvider(traceOpts...)

	allowMetricKeys := make([]attribute.Key, 0, len(MetricKeys))
	for key := range MetricKeys {
		allowMetricKeys = append(allowMetricKeys, attribute.Key(key))
	}
	metricOpts := []sdkmetric.Option{
		sdkmetric.WithResource(res),
		sdkmetric.WithView(sdkmetric.NewView(
			sdkmetric.Instrument{Name: "*"},
			sdkmetric.Stream{AttributeFilter: attribute.NewAllowKeysFilter(allowMetricKeys...)},
		)),
	}
	if Exports("METRICS", getenv) {
		exp, err := otlpmetrichttp.New(ctx, otlpmetrichttp.WithEndpointURL(SignalEndpoint("METRICS", "/v1/metrics", getenv)))
		if err != nil {
			_ = tp.Shutdown(ctx)
			return nil, err
		}
		metricOpts = append(metricOpts, sdkmetric.WithReader(sdkmetric.NewPeriodicReader(exp)))
	}
	if cfg.metricReader != nil {
		metricOpts = append(metricOpts, sdkmetric.WithReader(cfg.metricReader))
	}
	mp := sdkmetric.NewMeterProvider(metricOpts...)
	prop := propagation.TraceContext{}
	rec := NewRecorder(tp, mp, prop)
	return &Provider{
		tracerProvider: tp,
		meterProvider:  mp,
		propagator:     prop,
		recorder:       rec,
	}, nil
}

// InstallGlobal registers this provider's tracer, meter and W3C propagator as process defaults.
func (p *Provider) InstallGlobal() {
	otel.SetTracerProvider(p.tracerProvider)
	otel.SetMeterProvider(p.meterProvider)
	otel.SetTextMapPropagator(p.propagator)
}

// Recorder returns the span and metric helper bound to this provider.
func (p *Provider) Recorder() *Recorder { return p.recorder }

// Shutdown flushes and closes both providers.
func (p *Provider) Shutdown(ctx context.Context) error {
	return errors.Join(p.tracerProvider.Shutdown(ctx), p.meterProvider.Shutdown(ctx))
}

// Recorder emits spans and metrics for ops-agent with fixed low-cardinality labels.
type Recorder struct {
	tracer      trace.Tracer
	propagator  propagation.TextMapPropagator
	sideEffects metric.Int64Counter
	a2aErrors   metric.Int64Counter
}

var noopRecorder = NewRecorder(nooptrace.NewTracerProvider(), noopmetric.NewMeterProvider(), propagation.TraceContext{})

// Noop returns a Recorder that discards spans and metrics.
func Noop() *Recorder { return noopRecorder }

// NewRecorder builds a Recorder on the given providers and propagator.
func NewRecorder(tp trace.TracerProvider, mp metric.MeterProvider, prop propagation.TextMapPropagator) *Recorder {
	if tp == nil {
		tp = nooptrace.NewTracerProvider()
	}
	if mp == nil {
		mp = noopmetric.NewMeterProvider()
	}
	if prop == nil {
		prop = propagation.TraceContext{}
	}
	meter := mp.Meter(Scope)
	sideEffects, _ := meter.Int64Counter(
		"mesh.side_effects",
		metric.WithUnit("{effect}"),
		metric.WithDescription("Approved side effects attempted, by mesh.skill and mesh.result."),
	)
	a2aErrors, _ := meter.Int64Counter(
		"mesh.a2a.errors",
		metric.WithUnit("{error}"),
		metric.WithDescription("A2A calls that failed, by a2a.method.name and error.type."),
	)
	return &Recorder{
		tracer:      tp.Tracer(Scope),
		propagator:  prop,
		sideEffects: sideEffects,
		a2aErrors:   a2aErrors,
	}
}

// Extract reads the caller's W3C traceparent from headers into ctx.
func (r *Recorder) Extract(ctx context.Context, headers http.Header) context.Context {
	if headers == nil {
		return ctx
	}
	return r.propagator.Extract(ctx, propagation.HeaderCarrier(headers))
}

// Inject writes the current W3C traceparent from ctx into headers.
func (r *Recorder) Inject(ctx context.Context, headers http.Header) {
	if headers == nil {
		return
	}
	r.propagator.Inject(ctx, propagation.HeaderCarrier(headers))
}

// StartA2AServer opens a server span for one A2A JSON-RPC call.
func (r *Recorder) StartA2AServer(ctx context.Context, method string) (context.Context, trace.Span) {
	return r.tracer.Start(
		ctx,
		method,
		trace.WithSpanKind(trace.SpanKindServer),
		trace.WithAttributes(
			attribute.String("a2a.method.name", method),
			attribute.String("a2a.protocol.version", "1.0"),
		),
	)
}

// StartInvokeAgent opens the invoke_agent span for ops-agent skill execution.
func (r *Recorder) StartInvokeAgent(ctx context.Context, name, version string) (context.Context, trace.Span) {
	return r.tracer.Start(
		ctx,
		"invoke_agent "+name,
		trace.WithSpanKind(trace.SpanKindInternal),
		trace.WithAttributes(
			attribute.String("gen_ai.operation.name", "invoke_agent"),
			attribute.String("gen_ai.agent.name", name),
			attribute.String("gen_ai.agent.version", version),
		),
	)
}

// StartSideEffect opens the side-effect span for open_ticket.
func (r *Recorder) StartSideEffect(ctx context.Context, skill string) (context.Context, trace.Span) {
	return r.tracer.Start(
		ctx,
		skill,
		trace.WithSpanKind(trace.SpanKindInternal),
		trace.WithAttributes(attribute.String("mesh.skill", skill)),
	)
}

// RecordSideEffect records a fixed result code on the span and increments mesh.side_effects.
func (r *Recorder) RecordSideEffect(ctx context.Context, span trace.Span, skill, result string, failed bool) {
	if span != nil {
		span.SetAttributes(attribute.String("mesh.result", result))
		if failed {
			Fail(span, result)
		}
	}
	r.sideEffects.Add(ctx, 1, metric.WithAttributes(
		attribute.String("mesh.skill", skill),
		attribute.String("mesh.result", result),
	))
}

// RecordA2AError marks span failed with a fixed error type and increments mesh.a2a.errors.
func (r *Recorder) RecordA2AError(ctx context.Context, span trace.Span, method, errorType string) {
	if span != nil {
		Fail(span, errorType)
	}
	r.a2aErrors.Add(ctx, 1, metric.WithAttributes(
		attribute.String("a2a.method.name", method),
		attribute.String("error.type", errorType),
	))
}

// Fail marks span errored with a fixed code and an empty status description.
func Fail(span trace.Span, code string) {
	if span == nil {
		return
	}
	span.SetAttributes(attribute.String("error.type", code))
	span.SetStatus(codes.Error, "")
}
