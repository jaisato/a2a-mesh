package com.jasato.mesh.comms.contracts;

import com.networknt.schema.Schema;
import com.networknt.schema.SchemaException;
import com.networknt.schema.SchemaLocation;
import com.networknt.schema.SchemaRegistry;
import com.networknt.schema.SchemaRegistryConfig;
import com.networknt.schema.SpecificationVersion;
import java.util.Comparator;
import java.util.List;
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
    check(name, schema(name), instance);
  }

  /**
   * Parses untrusted JSON with {@link CanonicalJson#parse} and checks it against contract {@code
   * name}. A document the strict parser refuses is one {@code "json"} violation at the root.
   *
   * @return the parsed instance, with exact numbers
   * @throws ContractViolationException listing every broken rule
   * @throws IllegalArgumentException if there is no such contract
   */
  public JsonNode validate(String name, byte[] json) {
    Schema schema = schema(name);
    JsonNode instance;
    try {
      instance = CanonicalJson.parse(json);
    } catch (NonCanonicalJsonException e) {
      throw new ContractViolationException(name, List.of(new Violation("", "json")), e);
    }
    check(name, schema, instance);
    return instance;
  }

  /**
   * Validates untrusted JSON as {@link #validate(String, byte[])} does, then maps it to {@code
   * type} (snake_case JSON names to camelCase record components).
   */
  public <T> T read(String name, byte[] json, Class<T> type) {
    return mapper.treeToValue(validate(name, json), type);
  }

  private void check(String name, Schema schema, JsonNode instance) {
    List<Violation> violations =
        schema.validate(instance).stream()
            .map(error -> new Violation(error.getInstanceLocation().toString(), error.getKeyword()))
            .distinct()
            .sorted(ORDER)
            .toList();
    if (!violations.isEmpty()) {
      throw new ContractViolationException(name, violations);
    }
  }

  private Schema schema(String name) {
    try {
      return registry.getSchema(SchemaLocation.of(BASE_URI + name + ".schema.json"));
    } catch (SchemaException e) {
      throw new IllegalArgumentException("unknown contract " + name, e);
    }
  }
}
