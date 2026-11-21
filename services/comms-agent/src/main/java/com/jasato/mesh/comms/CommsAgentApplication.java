package com.jasato.mesh.comms;

import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.boot.context.properties.ConfigurationPropertiesScan;
import org.springframework.boot.jdbc.autoconfigure.DataSourceAutoConfiguration;

/**
 * Passenger communications agent: drafts notices and publishes approved ones. Boot's DataSource is
 * off: the notice store opens its own pool, and only when {@code MESH_NOTICE_DATABASE_URL} is set.
 */
@SpringBootApplication(exclude = DataSourceAutoConfiguration.class)
@ConfigurationPropertiesScan
public class CommsAgentApplication {

  public static void main(String[] args) {
    SpringApplication.run(CommsAgentApplication.class, args);
  }
}
