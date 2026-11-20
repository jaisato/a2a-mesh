package com.jasato.mesh.comms.contracts;

import java.util.List;
import java.util.stream.Collectors;

/** An instance broke a contract. The message never echoes instance values: they are untrusted. */
public final class ContractViolationException extends RuntimeException {

  private final String contract;
  private final transient List<Violation> violations;

  public ContractViolationException(String contract, List<Violation> violations) {
    this(contract, violations, null);
  }

  public ContractViolationException(String contract, List<Violation> violations, Throwable cause) {
    super(
        contract
            + " rejected: "
            + violations.stream()
                .map(v -> (v.pointer().isEmpty() ? "/" : v.pointer()) + ": " + v.keyword())
                .collect(Collectors.joining("; ")),
        cause);
    this.contract = contract;
    this.violations = List.copyOf(violations);
  }

  public String contract() {
    return contract;
  }

  public List<Violation> violations() {
    return violations;
  }
}
