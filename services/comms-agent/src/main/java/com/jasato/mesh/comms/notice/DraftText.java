package com.jasato.mesh.comms.notice;

/** What the LLM is asked to return for one language: structured output, never trusted as is. */
public record DraftText(String title, String body) {}
