package com.jasato.mesh.comms;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatIllegalArgumentException;

import java.net.URI;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.NullAndEmptySource;
import org.junit.jupiter.params.provider.ValueSource;

class AgentPropertiesTest {

  private static final URI LOCAL = URI.create("http://localhost:18301");

  @Test
  void keepsAValidIdentity() {
    var properties =
        new AgentProperties("comms-agent", URI.create("https://mesh.example.org/comms"));

    assertThat(properties.name()).isEqualTo("comms-agent");
    assertThat(properties.publicUrl()).isEqualTo(URI.create("https://mesh.example.org/comms"));
  }

  @Test
  void dropsTrailingSlashesSoCardUrlsAreCanonical() {
    var properties =
        new AgentProperties("comms-agent", URI.create("https://mesh.example.org/comms//"));

    assertThat(properties.publicUrl()).isEqualTo(URI.create("https://mesh.example.org/comms"));
  }

  @ParameterizedTest
  @NullAndEmptySource
  @ValueSource(strings = {"Comms", "1comms", "comms_agent", "c", "comms agent"})
  void rejectsNamesThatAreNotLowercaseSlugs(String name) {
    assertThatIllegalArgumentException()
        .isThrownBy(() -> new AgentProperties(name, LOCAL))
        .withMessageContaining("mesh.agent.name");
  }

  @Test
  void rejectsAMissingUrl() {
    assertThatIllegalArgumentException()
        .isThrownBy(() -> new AgentProperties("comms-agent", null))
        .withMessageContaining("mesh.agent.public-url");
  }

  @ParameterizedTest
  @ValueSource(
      strings = {
        "/relative/path",
        "ftp://mesh.example.org",
        "https://mesh.example.org/comms?debug=1",
        "https://mesh.example.org/comms#card",
        "https://user:secret@mesh.example.org/comms",
        "https:opaque"
      })
  void rejectsUrlsThatCannotBePublishedInAnAgentCard(String url) {
    assertThatIllegalArgumentException()
        .isThrownBy(() -> new AgentProperties("comms-agent", URI.create(url)))
        .withMessageContaining("mesh.agent.public-url");
  }
}
