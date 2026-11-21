package com.jasato.mesh.comms.telemetry;

import io.opentelemetry.sdk.common.CompletableResultCode;
import io.opentelemetry.sdk.trace.data.SpanData;
import io.opentelemetry.sdk.trace.export.SpanExporter;
import java.util.Collection;
import java.util.List;
import java.util.Objects;

/** Applies {@link TelemetryRedaction} to every span before delegating to the inner exporter. */
public final class RedactingSpanExporter implements SpanExporter {

  private final SpanExporter delegate;

  public RedactingSpanExporter(SpanExporter delegate) {
    this.delegate = Objects.requireNonNull(delegate, "delegate");
  }

  @Override
  public CompletableResultCode export(Collection<SpanData> spans) {
    List<SpanData> redacted = spans.stream().map(TelemetryRedaction::redactSpan).toList();
    return delegate.export(redacted);
  }

  @Override
  public CompletableResultCode flush() {
    return delegate.flush();
  }

  @Override
  public CompletableResultCode shutdown() {
    return delegate.shutdown();
  }
}
