"""Temporal tracing: the SDK's ``TracingInterceptor`` with the run named ``invoke_workflow``.

``temporalio.contrib.opentelemetry.TracingInterceptor`` carries the W3C context in the
``_tracer-data`` header of every workflow start, signal, update and activity, so the worker's spans
continue the A2A server's trace. Workflow-side spans are deterministic: they are created, already
ended, only when the workflow is not replaying. The one change is the run's span: instead of
``RunWorkflow:<type>`` it is the GenAI ``invoke_workflow <type>`` (the application, not a model,
drives the control flow) with ``gen_ai.agent.name`` = the workflow type and ``gen_ai.agent.id`` =
the workflow id (``incident-<hash>``).
"""

from typing import Any

import opentelemetry.trace
import temporalio.worker
from temporalio import workflow
from temporalio.contrib.opentelemetry import TracingInterceptor, TracingWorkflowInboundInterceptor

__all__ = ["MeshTracingInterceptor"]


class _WorkflowInbound(TracingWorkflowInboundInterceptor):
    async def execute_workflow(self, input: temporalio.worker.ExecuteWorkflowInput) -> Any:
        # The base class's body with the span renamed (its helpers are the SDK's own).
        with self._top_level_workflow_context(success_is_complete=True):
            info = workflow.info()
            self._completed_span(
                f"invoke_workflow {info.workflow_type}",
                kind=opentelemetry.trace.SpanKind.INTERNAL,
                additional_attributes={
                    "gen_ai.operation.name": "invoke_workflow",
                    "gen_ai.agent.name": info.workflow_type,
                    "gen_ai.agent.id": info.workflow_id,
                },
            )
            return await temporalio.worker.WorkflowInboundInterceptor.execute_workflow(self, input)


class MeshTracingInterceptor(TracingInterceptor):
    """Pass it to ``Client.connect(interceptors=...)``: clients and workers then both trace."""

    def workflow_interceptor_class(
        self,
        input: temporalio.worker.WorkflowInterceptorClassInput,
    ) -> type[TracingWorkflowInboundInterceptor]:
        super().workflow_interceptor_class(input)  # registers the span extern function
        return _WorkflowInbound
