package com.jasato.mesh.comms.contracts;

import java.math.BigDecimal;

/** A {@code usage.v1} payload: what one delegated task consumed. */
public record Usage(String model, long inputTokens, long outputTokens, BigDecimal costUsd) {}
