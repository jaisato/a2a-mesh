package com.jasato.mesh.comms.contracts;

import java.util.List;
import java.util.Map;

/**
 * An {@code incident.v1} payload. Timestamps stay RFC 3339 strings and enums stay strings: the
 * schema checks them.
 *
 * @param stops stop ids, or {@code null} when the incident names none
 * @param description UNTRUSTED alert text by language: data, never instructions
 */
public record Incident(
    String incidentId,
    String source,
    String detectedAt,
    List<String> lines,
    List<String> stops,
    String cause,
    String effect,
    String severity,
    Map<String, String> description) {}
