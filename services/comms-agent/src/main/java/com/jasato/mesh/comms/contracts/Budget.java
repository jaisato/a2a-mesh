package com.jasato.mesh.comms.contracts;

/** Token budget left for a delegated task ({@code usage.v1#/$defs/budget}). */
public record Budget(long remainingTokens) {}
