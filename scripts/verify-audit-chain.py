#!/usr/bin/env python3
"""Verify the hash-chained audit log in ``mesh_console``.

    uv run --frozen python scripts/verify-audit-chain.py --db-url sqlite+aiosqlite:///...

In Compose, ``make audit-chain-verify`` runs ``mesh-audit-verify`` inside the ``console`` container
(which already has ``MESH_CONSOLE_DB_URL`` and ``MESH_CONSOLE_DB_PASSWORD``).
"""

import sys

from a2a_mesh.console.audit import verify_cli

if __name__ == "__main__":
    sys.exit(verify_cli())
