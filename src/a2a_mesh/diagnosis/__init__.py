"""Diagnosis agent: the orchestrating team's deployable.

A2A server, Temporal worker running ``IncidentResponseWorkflow`` and the LangGraph graph whose
LLM and tool nodes are activities. It delegates notice drafting to ``comms`` and tickets to
``ops`` over A2A and never performs a side effect without a human approval token.
"""
