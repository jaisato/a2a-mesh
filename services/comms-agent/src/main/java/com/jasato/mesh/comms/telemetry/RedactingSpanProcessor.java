package com.jasato.mesh.comms.telemetry;

import io.opentelemetry.context.Context;
import io.opentelemetry.sdk.common.CompletableResultCode;
import io.opentelemetry.sdk.trace.ReadWriteSpan;
import io.opentelemetry.sdk.trace.ReadableSpan;
import io.opentelemetry.sdk.trace.SpanProcessor;
import io.opentelemetry.sdk.trace.export.BatchSpanProcessor;
import io.opentelemetry.sdk.trace.export.SimpleSpanProcessor;
import io.opentelemetry.sdk.trace.export.SpanExporter;

/**
 * Allowlist {@link SpanProcessor} ensuring every span leaving the tracer provider passes through
 * {@link RedactingSpanExporter} before reaching the underlying exporter.
 */
public final class RedactingSpanProcessor implements SpanProcessor {

  private final SpanProcessor delegate;

  private RedactingSpanProcessor(SpanProcessor delegate) {
    this.delegate = delegate;
  }

  public static RedactingSpanProcessor batch(SpanExporter exporter) {
    return new RedactingSpanProcessor(
        BatchSpanProcessor.builder(new RedactingSpanExporter(exporter)).build());
  }

  public static RedactingSpanProcessor simple(SpanExporter exporter) {
    return new RedactingSpanProcessor(
        SimpleSpanProcessor.create(new RedactingSpanExporter(exporter)));
  }

  @Override
  public void onStart(Context parentContext, ReadWriteSpan span) {
    delegate.onStart(parentContext, span);
  }

  @Override
  public boolean isStartRequired() {
    return delegate.isStartRequired();
  }

  @Override
  public void onEnd(ReadableSpan span) {
    delegate.onEnd(span);
  }

  @Override
  public boolean isEndRequired() {
    return delegate.isEndRequired();
  }

  @Override
  public CompletableResultCode shutdown() {
    return delegate.shutdown();
  }

  @Override
  public CompletableResultCode forceFlush() {
    return delegate.forceFlush();
  }
}
