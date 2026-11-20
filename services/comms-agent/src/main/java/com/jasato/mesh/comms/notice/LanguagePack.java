package com.jasato.mesh.comms.notice;

import com.jasato.mesh.comms.contracts.DraftNoticeInput;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.Reader;
import java.nio.charset.StandardCharsets;
import java.util.HashMap;
import java.util.Map;
import java.util.Properties;
import org.springframework.core.io.ClassPathResource;

/**
 * Everything one notice language needs: the system prompt, the deterministic template and the art.
 * 50 disclosure. Resources live in {@code classpath:notice/}.
 */
record LanguagePack(String language, String systemPrompt, Properties template, String disclosure) {

  /** The languages that have a disclosure configured and both resources on the classpath. */
  static Map<String, LanguagePack> load(Map<String, String> disclosures) {
    Map<String, LanguagePack> packs = new HashMap<>();
    disclosures.forEach((language, disclosure) -> {
      var prompt = new ClassPathResource("notice/system-" + language + ".txt");
      var template = new ClassPathResource("notice/template-" + language + ".properties");
      if (prompt.exists() && template.exists()) {
        try (InputStream promptIn = prompt.getInputStream();
            Reader templateIn =
                new InputStreamReader(template.getInputStream(), StandardCharsets.UTF_8)) {
          Properties properties = new Properties();
          properties.load(templateIn);
          packs.put(
              language,
              new LanguagePack(
                  language,
                  new String(promptIn.readAllBytes(), StandardCharsets.UTF_8),
                  properties,
                  disclosure));
        } catch (IOException e) {
          throw new IllegalStateException("cannot read notice resources for " + language, e);
        }
      }
    });
    return Map.copyOf(packs);
  }

  /** The template draft: facts from the validated input only, never alert or diagnosis text. */
  DraftText templateDraft(DraftNoticeInput input) {
    String lines = String.join(", ", input.incident().lines());
    String level = template.getProperty("level." + input.diagnosis().impact().serviceLevel(), "");
    String delay = Integer.toString(input.diagnosis().impact().estimatedDelayMinutes());
    return new DraftText(fill("title", lines, delay, level), fill("body", lines, delay, level));
  }

  private String fill(String key, String lines, String delay, String level) {
    return template
        .getProperty(key)
        .replace("{lines}", lines)
        .replace("{delay}", delay)
        .replace("{level}", level);
  }
}
