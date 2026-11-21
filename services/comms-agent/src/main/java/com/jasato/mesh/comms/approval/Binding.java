package com.jasato.mesh.comms.approval;

/**
 * What a token must name: the skill and action being executed, its incident and the JCS SHA-256 of
 * the payload exactly as received.
 */
public record Binding(String skill, String actionId, String incidentId, String payloadSha256) {}
