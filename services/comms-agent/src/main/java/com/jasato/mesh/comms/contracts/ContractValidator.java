package com.jasato.mesh.comms.contracts;

import com.networknt.schema.Schema;
import com.networknt.schema.SchemaException;
import com.networknt.schema.SchemaLocation;
import com.networknt.schema.SchemaRegistry;
import com.networknt.schema.SchemaRegistryConfig;
import com.networknt.schema.SpecificationVersion;
import java.util.Comparator;
import java.util.List;
import tools.jackson.core.JacksonException;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.PropertyNamingStrategies;
import tools.jackson.databind.json.JsonMapper;

/**
 * Validates instances against the contracts on the classpath, by name such as {@code
 * "incident.v1"}. Every {@code $ref} resolves from the classpath (remote fetching is off by
 * default) and {@code format} is asserted, as in the Python and Go validators.
 */
public final class ContractValidator {

  /** Prefix of every contract {@code $id}; an identifier only, never fetched. */
  public static final String BASE_URI = "https://mesh.jasato.com/contracts/";

  private static final Comparator<Violation> ORDER =
      Comparator.comparing(Violation::pointer).thenComparing(Violation::keyword);

  private final SchemaRegistry registry =
      SchemaRegistry.withDefaultDialect(
          SpecificationVersion.DRAFT_2020_12,
          builder ->
              builder
                  .schemaRegistryConfig(
                      SchemaRegistryConfig.builder().formatAssertionsEnabled(true).build())
                  .schemaIdResolvers(
                      resolvers -> resolvers.mapPrefix(BASE_URI, "classpath:contracts/")));

  private final JsonMapper mapper =
      JsonMapper.builder().propertyNamingStrategy(PropertyNamingStrategies.SNAKE_CASE).build();

  /**
   * Checks {@code instance} against contract {@code name}.
   *
   * @throws ContractViolationException listing every broken rule
   * @throws IllegalArgumentException if there is no such contract
   */
  public void validate(String name, JsonNode instance) {
    List<Violation> violations =
        schema(name).validate(instance).stream()
            .map(error -> new Violation(error.getInstanceLocation().toString(), error.getKeyword()))
            .distinct()
            .sorted(ORDER)
            .toList();
    if (!violations.isEmpty()) {
      throw new ContractViolationException(name, violations);
    }
  }

  /**
   * Parses JSON text, validates it against contract {@code name} and only then maps it to {@code
   * type} (snake_case JSON names to camelCase record components).
   *
   * @throws IllegalArgumentException for malformed JSON or an unknown contract
   */
  public <T> T read(String name, String json, Class<T> type) {
    JsonNode instance;
    try {
      instance = mapper.readTree(json);
    } catch (JacksonException e) {
      throw new IllegalArgumentException(name + ": malformed JSON", e);
    }
    validate(name, instance);
    return mapper.treeToValue(instance, type);
  }

  private Schema schema(String name) {
    try {
      return registry.getSchema(SchemaLocation.of(BASE_URI + name + ".schema.json"));
    } catch (SchemaException e) {
      throw new IllegalArgumentException("unknown contract " + name, e);
    }
  }
}
