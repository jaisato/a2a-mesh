"""a2a-mesh: polyglot A2A multi-agent incident response with human approval of side effects.

This package holds the orchestrating team's Python code: the diagnosis agent, the approval
console, the mesh-tools MCP server and the building blocks they share. The Java (comms) and
Go (ops) agents live under ``services/`` and only meet this package through A2A and the JSON
Schema contracts.
"""

import importlib.metadata
import os

# a2a-sdk names its own spans after its functions, not the A2A conventions, and would wrap ours; it
# reads this switch once, when first imported (a2a_mesh.telemetry.a2a opens the convention's spans).
os.environ.setdefault("OTEL_INSTRUMENTATION_A2A_SDK_ENABLED", "false")

__all__ = ["DISTRIBUTION", "UNKNOWN_VERSION", "__version__", "version"]

DISTRIBUTION = "a2a-mesh"
UNKNOWN_VERSION = "0+unknown"


def version() -> str:
    """Return the installed distribution version, or ``UNKNOWN_VERSION`` when not installed."""
    try:
        return importlib.metadata.version(DISTRIBUTION)
    except importlib.metadata.PackageNotFoundError:
        return UNKNOWN_VERSION


__version__ = version()
