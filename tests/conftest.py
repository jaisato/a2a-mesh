"""One process-wide OpenTelemetry SDK for the suite (``tests.support.telemetry``).

OpenTelemetry accepts one global tracer and meter provider per process, so they are installed here,
before any test module is imported, and emptied before every test.
"""

from collections.abc import Iterator

import pytest

from tests.support.telemetry import Telemetry, install

_TELEMETRY = install()


@pytest.fixture(autouse=True)
def telemetry() -> Iterator[Telemetry]:
    """The suite's exporters, emptied before every test (so spans never pile up)."""
    _TELEMETRY.clear()
    yield _TELEMETRY
