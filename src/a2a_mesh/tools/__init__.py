"""mesh-tools: the stateless MCP server (protocol 2026-07-28) used by the diagnosis graph.

It exposes read-only tools over recorded and live incident data. It is a separate deployable, so
the diagnosis agent reaches it over MCP instead of importing it.
"""
