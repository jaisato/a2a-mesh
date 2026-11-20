"""Policy engine for ``policies/policies.yaml``, evaluated outside the LLM and failing closed.

It decides which skills the orchestrator may request, which ones require human approval (every
skill with side effects), the per-incident action limits and the mandatory notice languages.
"""
