package com.jasato.mesh.comms;

import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.boot.context.properties.ConfigurationPropertiesScan;

/** Passenger communications agent: drafts and publishes approved notices (skills arrive later). */
@SpringBootApplication
@ConfigurationPropertiesScan
public class CommsAgentApplication {

  public static void main(String[] args) {
    SpringApplication.run(CommsAgentApplication.class, args);
  }
}
