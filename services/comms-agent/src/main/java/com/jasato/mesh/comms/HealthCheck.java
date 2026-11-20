package com.jasato.mesh.comms;

import java.io.IOException;
import java.net.HttpURLConnection;
import java.net.URI;

/**
 * The container HEALTHCHECK: exits 0 when the actuator liveness probe answers 200. It runs on the
 * plain classpath of the extracted jar, so it needs no Spring and no curl in the runtime image.
 */
public final class HealthCheck {

  private HealthCheck() {}

  public static void main(String[] args) {
    String url = args.length > 0 ? args[0] : "http://127.0.0.1:8080/actuator/health/liveness";
    System.exit(healthy(URI.create(url)) ? 0 : 1);
  }

  static boolean healthy(URI url) {
    try {
      HttpURLConnection connection = (HttpURLConnection) url.toURL().openConnection();
      connection.setConnectTimeout(2000);
      connection.setReadTimeout(2000);
      try {
        return connection.getResponseCode() == 200;
      } finally {
        connection.disconnect();
      }
    } catch (IOException e) {
      return false;
    }
  }
}
