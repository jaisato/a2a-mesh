package com.jasato.mesh.comms.contracts;

/**
 * One broken rule.
 *
 * @param pointer RFC 6901 pointer into the instance; {@code ""} is the root
 * @param keyword the JSON Schema keyword that failed
 */
public record Violation(String pointer, String keyword) {}
