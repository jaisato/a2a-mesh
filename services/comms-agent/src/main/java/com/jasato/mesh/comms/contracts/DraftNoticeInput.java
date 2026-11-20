package com.jasato.mesh.comms.contracts;

import java.util.List;

/**
 * A {@code draft-notice-input.v1} payload: what the orchestrator asks the draft_notice skill for.
 *
 * @param budget the token budget left, or {@code null} when the caller sets none
 */
public record DraftNoticeInput(
    String actionId,
    Incident incident,
    Diagnosis diagnosis,
    List<String> languages,
    List<String> channels,
    Budget budget) {}
