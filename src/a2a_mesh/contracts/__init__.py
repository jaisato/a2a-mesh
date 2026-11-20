"""Versioned data contracts shared by the three agents.

Python models for Incident, Diagnosis, ActionPlan, NoticeDraft, TicketProposal and Approval that
mirror ``contracts/*.v1.schema.json``; the Java and Go agents validate the same fixtures. This is
the shared vocabulary, so it imports no other ``a2a_mesh`` package.
"""
