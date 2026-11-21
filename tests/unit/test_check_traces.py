"""Unit tests for scripts/check-traces.py and the local observability configs."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def _load_check_traces() -> Any:
    spec = importlib.util.spec_from_file_location("check_traces", ROOT / "scripts/check-traces.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _valid_trace(trace_id: str = "a" * 32) -> dict[str, Any]:
    return {
        "data": [
            {
                "traceID": trace_id,
                "processes": {
                    "p1": {"serviceName": "mesh-diagnosis-agent"},
                    "p2": {"serviceName": "mesh-diagnosis-worker"},
                    "p3": {"serviceName": "mesh-tools"},
                    "p4": {"serviceName": "mesh-comms-agent"},
                    "p5": {"serviceName": "mesh-ops-agent"},
                },
                "spans": [
                    {
                        "traceID": trace_id,
                        "spanID": "0000000000000001",
                        "operationName": "SendMessage",
                        "references": [],
                        "tags": [{"key": "a2a.method.name", "value": "SendMessage"}],
                        "logs": [],
                        "processID": "p1",
                    },
                    {
                        "traceID": trace_id,
                        "spanID": "0000000000000002",
                        "operationName": "RunWorkflow:DiagnosisWorkflow",
                        "references": [
                            {
                                "refType": "CHILD_OF",
                                "traceID": trace_id,
                                "spanID": "0000000000000001",
                            }
                        ],
                        "tags": [{"key": "mesh.outcome", "value": "published"}],
                        "logs": [],
                        "processID": "p2",
                    },
                    {
                        "traceID": trace_id,
                        "spanID": "0000000000000003",
                        "operationName": "tools/call",
                        "references": [
                            {
                                "refType": "CHILD_OF",
                                "traceID": trace_id,
                                "spanID": "0000000000000002",
                            }
                        ],
                        "tags": [{"key": "mcp.method.name", "value": "tools/call"}],
                        "logs": [],
                        "processID": "p3",
                    },
                    {
                        "traceID": trace_id,
                        "spanID": "0000000000000004",
                        "operationName": "SendMessage",
                        "references": [
                            {
                                "refType": "CHILD_OF",
                                "traceID": trace_id,
                                "spanID": "0000000000000002",
                            }
                        ],
                        "tags": [{"key": "mesh.skill", "value": "publish_notice"}],
                        "logs": [],
                        "processID": "p4",
                    },
                    {
                        "traceID": trace_id,
                        "spanID": "0000000000000005",
                        "operationName": "SendMessage",
                        "references": [
                            {
                                "refType": "CHILD_OF",
                                "traceID": trace_id,
                                "spanID": "0000000000000002",
                            }
                        ],
                        "tags": [{"key": "mesh.skill", "value": "open_ticket"}],
                        "logs": [],
                        "processID": "p5",
                    },
                ],
            }
        ]
    }


def test_verify_trace_accepts_continuous_five_service_trace() -> None:
    check_traces = _load_check_traces()
    counts = check_traces.verify_trace("a" * 32, _valid_trace(), forbidden_values=["CANARY-1"])
    assert counts == {
        "mesh-diagnosis-agent": 1,
        "mesh-diagnosis-worker": 1,
        "mesh-tools": 1,
        "mesh-comms-agent": 1,
        "mesh-ops-agent": 1,
    }


def test_verify_trace_rejects_missing_service_or_broken_link() -> None:
    check_traces = _load_check_traces()

    missing_service = _valid_trace()
    missing_service["data"][0]["spans"].pop()
    with pytest.raises(ValueError, match="missing services"):
        check_traces.verify_trace("a" * 32, missing_service)

    broken_parent = _valid_trace()
    broken_parent["data"][0]["spans"][3]["references"][0]["spanID"] = "ffffffffffffffff"
    with pytest.raises(ValueError, match="broken CHILD_OF link"):
        check_traces.verify_trace("a" * 32, broken_parent)

    missing_hop = _valid_trace()
    missing_hop["data"][0]["spans"][4]["references"] = []
    with pytest.raises(ValueError, match="missing cross-service"):
        check_traces.verify_trace("a" * 32, missing_hop)


def test_verify_trace_rejects_forbidden_keys_and_leaked_canaries() -> None:
    check_traces = _load_check_traces()

    with_prompt = _valid_trace()
    with_prompt["data"][0]["spans"][0]["tags"].append({"key": "gen_ai.prompt", "value": "hello"})
    with pytest.raises(ValueError, match="forbidden span attribute"):
        check_traces.verify_trace("a" * 32, with_prompt)

    with_log_secret = _valid_trace()
    with_log_secret["data"][0]["spans"][1]["logs"].append(
        {"fields": [{"key": "exception.type", "value": "CANARY-LEAK"}]}
    )
    with pytest.raises(ValueError, match="secret leaked"):
        check_traces.verify_trace("a" * 32, with_log_secret, forbidden_values=["CANARY-LEAK"])


def test_observability_configs_and_dashboard_are_valid() -> None:
    collector = yaml.safe_load(
        (ROOT / "docker/observability/otel-collector.yaml").read_text(encoding="utf-8")
    )
    assert "health_check" in collector["extensions"]
    assert "transform/redact" in collector["processors"]
    assert "tail_sampling" in collector["processors"]
    assert "otlp_grpc/jaeger" in collector["exporters"]
    assert "traces" in collector["service"]["pipelines"]

    obs = yaml.safe_load((ROOT / "compose.observability.yaml").read_text(encoding="utf-8"))
    for service in (
        "jaeger",
        "otel-collector",
        "console",
        "comms-agent",
        "ops-agent",
        "mesh-tools",
        "diagnosis-agent",
        "diagnosis-worker",
    ):
        assert service in obs["services"]

    assert _load_check_traces().SCENARIO_PATH.is_file()

    observatory = yaml.safe_load((ROOT / "compose.observatory.yaml").read_text(encoding="utf-8"))
    assert observatory["networks"]["observatory"]["external"] is True
    assert observatory["networks"]["observatory"]["name"] == "observatory_default"

    dashboard = json.loads(
        (ROOT / "docker/observability/grafana/a2a-mesh.json").read_text(encoding="utf-8")
    )
    assert dashboard["schemaVersion"] == 39
    assert dashboard["uid"] == "a2a-mesh-overview"
    assert len(dashboard["panels"]) == 8
    for panel in dashboard["panels"]:
        assert panel["datasource"] == {"type": "prometheus", "uid": "prometheus"}
        assert panel["targets"]
