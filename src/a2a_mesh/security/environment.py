"""Where test doubles may run: ``MESH_ENV`` unset means production, which refuses them.

The same guard as comms-agent (``NoticeConfig``): the scripted fake LLM, the recorded synthetic
world and anything else test-only start only with ``MESH_ENV=local`` or ``MESH_ENV=test``, so a
production process that forgot its configuration fails at startup instead of serving fakes.
"""

import os
from collections.abc import Mapping
from typing import Final

__all__ = ["MESH_ENV", "TEST_ENVIRONMENTS", "ProductionGuardError", "mesh_env", "require_test_env"]

MESH_ENV: Final = "MESH_ENV"
TEST_ENVIRONMENTS: Final = frozenset({"local", "test"})


class ProductionGuardError(ValueError):
    """A test-only feature was requested outside ``MESH_ENV=local|test``."""


def mesh_env(env: Mapping[str, str] | None = None) -> str:
    values = os.environ if env is None else env
    return values.get(MESH_ENV) or "production"


def require_test_env(feature: str, env: Mapping[str, str] | None = None) -> None:
    current = mesh_env(env)
    if current not in TEST_ENVIRONMENTS:
        raise ProductionGuardError(
            f"{feature} is refused when MESH_ENV is {current} (allowed only in local or test)"
        )
