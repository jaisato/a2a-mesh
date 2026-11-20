package com.jasato.mesh.comms;

import java.net.URI;
import java.util.Set;
import java.util.regex.Pattern;
import org.springframework.boot.context.properties.ConfigurationProperties;

/**
 * Identity this agent will publish in its signed Agent Card. Validated at startup so a
 * misconfigured agent fails fast instead of advertising an unusable or leaky URL.
 *
 * @param name lowercase slug that identifies the agent in the mesh registry
 * @param publicUrl absolute http(s) base URL without query, fragment or credentials
 */
@ConfigurationProperties("mesh.agent")
public record AgentProperties(String name, URI publicUrl) {

  private static final Pattern SLUG = Pattern.compile("[a-z][a-z0-9-]{1,62}");
  private static final Set<String> SCHEMES = Set.of("http", "https");

  public AgentProperties {
    if (name == null || !SLUG.matcher(name).matches()) {
      throw new IllegalArgumentException("mesh.agent.name must be a lowercase slug: " + name);
    }
    if (publicUrl == null || publicUrl.isOpaque() || publicUrl.getHost() == null) {
      throw new IllegalArgumentException("mesh.agent.public-url must be an absolute URL");
    }
    if (!SCHEMES.contains(publicUrl.getScheme())) {
      throw new IllegalArgumentException("mesh.agent.public-url must use http or https");
    }
    if (publicUrl.getRawQuery() != null
        || publicUrl.getRawFragment() != null
        || publicUrl.getRawUserInfo() != null) {
      throw new IllegalArgumentException(
          "mesh.agent.public-url must not carry a query, a fragment or credentials");
    }
    publicUrl = URI.create(publicUrl.toString().replaceFirst("/+$", ""));
  }
}
