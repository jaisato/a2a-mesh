package com.jasato.mesh.comms.security;

import java.util.Collection;
import java.util.Set;

/**
 * Verified OAuth2 service caller extracted from an RS256 Bearer access token.
 *
 * @param subject verified {@code sub} claim used as the task owner
 * @param clientId verified {@code azp} (or {@code client_id}, falling back to {@code sub})
 * @param scopes granted scopes parsed from the space-delimited {@code scope} claim
 */
public record AuthenticatedCaller(String subject, String clientId, Set<String> scopes) {

  public AuthenticatedCaller {
    if (subject == null || subject.isBlank()) {
      throw new IllegalArgumentException("subject must be non-blank");
    }
    clientId = (clientId == null || clientId.isBlank()) ? subject : clientId;
    scopes = scopes == null ? Set.of() : Set.copyOf(scopes);
  }

  /** True when the caller holds at least one scope in {@code required}. */
  public boolean hasAnyScope(Collection<String> required) {
    for (String scope : required) {
      if (scopes.contains(scope)) {
        return true;
      }
    }
    return false;
  }
}
