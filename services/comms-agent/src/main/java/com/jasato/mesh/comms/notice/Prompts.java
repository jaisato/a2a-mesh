package com.jasato.mesh.comms.notice;

import com.jasato.mesh.comms.contracts.DraftNoticeInput;
import java.util.LinkedHashMap;
import java.util.Map;
import tools.jackson.databind.json.JsonMapper;

/**
 * The user prompt of a draft: validated, enumerated facts first, then the untrusted alert and
 * diagnosis text as one JSON value between markers it cannot close, then the output format.
 */
final class Prompts {

  static final String OPEN = "<<<UNTRUSTED_DATA";
  static final String CLOSE = "UNTRUSTED_DATA>>>";

  private static final JsonMapper JSON = JsonMapper.builder().build();

  private Prompts() {}

  static String user(DraftNoticeInput input, String format) {
    var incident = input.incident();
    var diagnosis = input.diagnosis();
    Map<String, Object> untrusted = new LinkedHashMap<>();
    untrusted.put("alert_description", incident.description());
    untrusted.put("diagnosis_summary", diagnosis.summary());
    untrusted.put("diagnosis_cause_detail", diagnosis.causeDetail());
    // JSON keeps it on one line; escaping < and > means no text inside can forge a marker.
    String data =
        JSON.writeValueAsString(untrusted).replace("<", "\\u003c").replace(">", "\\u003e");
    return """
    Facts:
    Incident: %s
    Lines: %s
    Cause: %s
    Effect: %s
    Severity: %s
    Estimated delay (minutes): %d
    Service level: %s
    Channels: %s

    %s
    %s
    %s

    %s\
    """
        .formatted(
            incident.incidentId(),
            String.join(", ", incident.lines()),
            incident.cause(),
            incident.effect(),
            incident.severity(),
            diagnosis.impact().estimatedDelayMinutes(),
            diagnosis.impact().serviceLevel(),
            String.join(", ", input.channels()),
            OPEN,
            data,
            CLOSE,
            format);
  }
}
