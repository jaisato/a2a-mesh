// Package telemetry configures OpenTelemetry for ops-agent with a strict privacy allowlist
// matching Python and Java (ADR-0010): prompts, approval tokens, ticket text and PII never reach
// exported spans or metrics.
package telemetry

import (
	"context"
	"regexp"

	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
)

// Redacted replaces free text or identity shapes that slip into an allowlisted string field.
const Redacted = "redacted"

// ResourceKeys are the only resource attributes kept on exported spans.
var ResourceKeys = map[string]bool{
	"deployment.environment.name": true,
	"service.name":                true,
	"service.namespace":           true,
	"service.version":             true,
	"telemetry.sdk.language":      true,
	"telemetry.sdk.name":          true,
	"telemetry.sdk.version":       true,
}

// SpanKeys are the only span and link attribute keys allowed to leave ops-agent.
var SpanKeys = map[string]bool{
	"a2a.method.name":            true,
	"a2a.protocol.version":       true,
	"a2a.task.id":                true,
	"a2a.task.state":             true,
	"gen_ai.agent.id":            true,
	"gen_ai.agent.name":          true,
	"gen_ai.agent.version":       true,
	"gen_ai.operation.name":      true,
	"gen_ai.provider.name":       true,
	"gen_ai.request.model":       true,
	"gen_ai.response.model":      true,
	"gen_ai.tool.name":           true,
	"gen_ai.tool.type":           true,
	"gen_ai.usage.input_tokens":  true,
	"gen_ai.usage.output_tokens": true,
	"jsonrpc.request.id":         true,
	"mcp.method.name":            true,
	"mcp.protocol.version":       true,
	"rpc.response.status_code":   true,
	"observatory.cost.usd":       true,
	"observatory.feature":        true,
	"observatory.route":          true,
	"mesh.outcome":               true,
	"mesh.result":                true,
	"mesh.skill":                 true,
	"mesh.stage":                 true,
	"error.type":                 true,
	"server.address":             true,
	"server.port":                true,
	"temporalActivityID":         true,
	"temporalRunID":              true,
	"temporalUpdateID":           true,
	"temporalWorkflowID":         true,
}

// EventKeys are the only span event attribute keys allowed to leave ops-agent.
var EventKeys = map[string]bool{
	"exception.type": true,
}

// DropEventNames are GenAI content events dropped entirely as defense-in-depth.
var DropEventNames = map[string]bool{
	"gen_ai.content.prompt":     true,
	"gen_ai.content.completion": true,
	"gen_ai.choice":             true,
}

// MetricKeys are the only metric dimension keys kept by the meter provider view.
var MetricKeys = map[string]bool{
	"a2a.method.name":       true,
	"error.type":            true,
	"gen_ai.operation.name": true,
	"gen_ai.request.model":  true,
	"gen_ai.response.model": true,
	"gen_ai.token.type":     true,
	"mesh.outcome":          true,
	"mesh.reason":           true,
	"mesh.result":           true,
	"mesh.skill":            true,
	"mesh.stage":            true,
	"observatory.feature":   true,
}

var (
	valuePattern = regexp.MustCompile(`^[A-Za-z0-9_.:/@+-]{0,128}$`)
	namePattern  = regexp.MustCompile(`^[A-Za-z0-9_.:/@+ -]{1,128}$`)
	// Word-bounded NIF, NIE and Spanish IBAN shapes (same rule as Observatory, Python and Java).
	identityPattern = regexp.MustCompile(`(?i)\b(?:\d{8}[A-Z]|[XYZ]\d{7}[A-Z]|ES\d{22})\b`)
)

// SafeName returns name when it looks like a short operation/target label, else Redacted.
func SafeName(name string) string {
	if !namePattern.MatchString(name) || identityPattern.MatchString(name) {
		return Redacted
	}
	return name
}

// SafeValue returns value when it looks like a short code or identifier, else Redacted.
func SafeValue(value string) string {
	if !valuePattern.MatchString(value) || identityPattern.MatchString(value) {
		return Redacted
	}
	return value
}

// RedactAttributes drops every key outside allowed and scrubs free text or identity shapes.
func RedactAttributes(attrs []attribute.KeyValue, allowed map[string]bool) []attribute.KeyValue {
	if len(attrs) == 0 {
		return nil
	}
	out := make([]attribute.KeyValue, 0, len(attrs))
	for _, kv := range attrs {
		key := string(kv.Key)
		if !allowed[key] {
			continue
		}
		switch kv.Value.Type() {
		case attribute.STRING:
			out = append(out, attribute.String(key, SafeValue(kv.Value.AsString())))
		case attribute.BOOL:
			out = append(out, attribute.Bool(key, kv.Value.AsBool()))
		case attribute.INT64:
			out = append(out, attribute.Int64(key, kv.Value.AsInt64()))
		case attribute.FLOAT64:
			out = append(out, attribute.Float64(key, kv.Value.AsFloat64()))
		case attribute.STRINGSLICE:
			n := len(kv.Value.AsStringSlice())
			scrubbed := make([]string, n)
			for i := range scrubbed {
				scrubbed[i] = Redacted
			}
			out = append(out, attribute.StringSlice(key, scrubbed))
		case attribute.BOOLSLICE:
			out = append(out, attribute.BoolSlice(key, kv.Value.AsBoolSlice()))
		case attribute.INT64SLICE:
			out = append(out, attribute.Int64Slice(key, kv.Value.AsInt64Slice()))
		case attribute.FLOAT64SLICE:
			out = append(out, attribute.Float64Slice(key, kv.Value.AsFloat64Slice()))
		default:
			out = append(out, attribute.String(key, Redacted))
		}
	}
	return out
}

// RedactSpan returns a ReadOnlySpan with every allowlist and redaction rule applied.
func RedactSpan(span sdktrace.ReadOnlySpan) sdktrace.ReadOnlySpan {
	if span == nil {
		return nil
	}
	events := make([]sdktrace.Event, 0, len(span.Events()))
	for _, ev := range span.Events() {
		if DropEventNames[ev.Name] {
			continue
		}
		name := SafeName(ev.Name)
		if ev.Name == "exception" {
			name = "exception"
		}
		events = append(events, sdktrace.Event{
			Name:       name,
			Attributes: RedactAttributes(ev.Attributes, EventKeys),
			Time:       ev.Time,
		})
	}
	links := make([]sdktrace.Link, 0, len(span.Links()))
	for _, ln := range span.Links() {
		links = append(links, sdktrace.Link{
			SpanContext: ln.SpanContext,
			Attributes:  RedactAttributes(ln.Attributes, SpanKeys),
		})
	}
	var res *resource.Resource
	if r := span.Resource(); r != nil {
		res = resource.NewWithAttributes(r.SchemaURL(), RedactAttributes(r.Attributes(), ResourceKeys)...)
	}
	status := span.Status()
	if status.Code == codes.Error {
		status = sdktrace.Status{Code: codes.Error}
	}
	return &redactedSpan{
		ReadOnlySpan: span,
		name:         SafeName(span.Name()),
		attrs:        RedactAttributes(span.Attributes(), SpanKeys),
		events:       events,
		links:        links,
		resource:     res,
		status:       status,
	}
}

type redactedSpan struct {
	sdktrace.ReadOnlySpan
	name     string
	attrs    []attribute.KeyValue
	events   []sdktrace.Event
	links    []sdktrace.Link
	resource *resource.Resource
	status   sdktrace.Status
}

func (s *redactedSpan) Name() string                     { return s.name }
func (s *redactedSpan) Attributes() []attribute.KeyValue { return s.attrs }
func (s *redactedSpan) Events() []sdktrace.Event         { return s.events }
func (s *redactedSpan) Links() []sdktrace.Link           { return s.links }
func (s *redactedSpan) Resource() *resource.Resource     { return s.resource }
func (s *redactedSpan) Status() sdktrace.Status          { return s.status }
func (s *redactedSpan) DroppedAttributes() int           { return 0 }
func (s *redactedSpan) DroppedEvents() int               { return 0 }
func (s *redactedSpan) DroppedLinks() int                { return 0 }

// RedactingExporter applies RedactSpan to every span before delegating to inner.
type RedactingExporter struct {
	inner sdktrace.SpanExporter
}

// NewRedactingExporter wraps inner with strict allowlist redaction.
func NewRedactingExporter(inner sdktrace.SpanExporter) *RedactingExporter {
	return &RedactingExporter{inner: inner}
}

// ExportSpans implements sdktrace.SpanExporter.
func (e *RedactingExporter) ExportSpans(ctx context.Context, spans []sdktrace.ReadOnlySpan) error {
	redacted := make([]sdktrace.ReadOnlySpan, len(spans))
	for i, s := range spans {
		redacted[i] = RedactSpan(s)
	}
	return e.inner.ExportSpans(ctx, redacted)
}

// Shutdown implements sdktrace.SpanExporter.
func (e *RedactingExporter) Shutdown(ctx context.Context) error {
	return e.inner.Shutdown(ctx)
}

// RedactingProcessor is a SpanProcessor ensuring every span passes through RedactingExporter.
type RedactingProcessor struct {
	delegate sdktrace.SpanProcessor
}

// NewBatchRedactingProcessor wraps exporter in a BatchSpanProcessor behind RedactingExporter.
func NewBatchRedactingProcessor(exporter sdktrace.SpanExporter) *RedactingProcessor {
	return &RedactingProcessor{delegate: sdktrace.NewBatchSpanProcessor(NewRedactingExporter(exporter))}
}

// NewSimpleRedactingProcessor wraps exporter in a SimpleSpanProcessor behind RedactingExporter.
func NewSimpleRedactingProcessor(exporter sdktrace.SpanExporter) *RedactingProcessor {
	return &RedactingProcessor{delegate: sdktrace.NewSimpleSpanProcessor(NewRedactingExporter(exporter))}
}

// OnStart implements sdktrace.SpanProcessor.
func (p *RedactingProcessor) OnStart(parent context.Context, s sdktrace.ReadWriteSpan) {
	p.delegate.OnStart(parent, s)
}

// OnEnd implements sdktrace.SpanProcessor.
func (p *RedactingProcessor) OnEnd(s sdktrace.ReadOnlySpan) {
	p.delegate.OnEnd(s)
}

// Shutdown implements sdktrace.SpanProcessor.
func (p *RedactingProcessor) Shutdown(ctx context.Context) error {
	return p.delegate.Shutdown(ctx)
}

// ForceFlush implements sdktrace.SpanProcessor.
func (p *RedactingProcessor) ForceFlush(ctx context.Context) error {
	return p.delegate.ForceFlush(ctx)
}
