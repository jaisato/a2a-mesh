"""Versioned data contracts shared by the three agents.

``contracts/*.v<n>.schema.json`` is the single source of truth: ``validate`` checks an instance
against a contract by name (``"incident.v1"``), the models are typed read views of validated
instances, and ``canonical_sha256`` is the RFC 8785 hash approval tokens bind. The Java and Go
agents validate and hash the same fixtures. This is the shared vocabulary, so it imports no other
``a2a_mesh`` package.
"""

from a2a_mesh.contracts.canonical import (
    MAX_DEPTH,
    MAX_DOCUMENT_BYTES,
    MAX_NUMBER_LENGTH,
    MAX_SAFE_INTEGER,
    CanonicalizationError,
    canonical_json,
    canonical_sha256,
    loads_exact,
)
from a2a_mesh.contracts.models import (
    ActionPlan,
    AiDisclosure,
    ApprovalClaims,
    ApprovedAct,
    Budget,
    DiagnoseIncidentInput,
    Diagnosis,
    Evidence,
    GeneratedBy,
    Impact,
    Incident,
    NoticeDraft,
    PlannedAction,
    TicketProposal,
)
from a2a_mesh.contracts.validation import (
    BASE_URI,
    CONTRACTS_DIR_ENV,
    ContractError,
    Contracts,
    Violation,
    contracts_dir,
    default_contracts,
    validate,
    validate_json,
)

__all__ = [
    "BASE_URI",
    "CONTRACTS_DIR_ENV",
    "MAX_DEPTH",
    "MAX_DOCUMENT_BYTES",
    "MAX_NUMBER_LENGTH",
    "MAX_SAFE_INTEGER",
    "ActionPlan",
    "AiDisclosure",
    "ApprovalClaims",
    "ApprovedAct",
    "Budget",
    "CanonicalizationError",
    "ContractError",
    "Contracts",
    "DiagnoseIncidentInput",
    "Diagnosis",
    "Evidence",
    "GeneratedBy",
    "Impact",
    "Incident",
    "NoticeDraft",
    "PlannedAction",
    "TicketProposal",
    "Violation",
    "canonical_json",
    "canonical_sha256",
    "contracts_dir",
    "default_contracts",
    "loads_exact",
    "validate",
    "validate_json",
]
