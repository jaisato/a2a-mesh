#!/usr/bin/env python3
"""Run a2a-mesh trajectory evaluations (deterministic CI or live OpenAI-compatible gateway)."""

import sys

from a2a_mesh.evals.cli import main

if __name__ == "__main__":
    sys.exit(main())
