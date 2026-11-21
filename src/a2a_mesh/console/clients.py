"""A2A v1.0 client to ``diagnosis-agent``, public notice client to ``comms-agent`` and scenarios.

Every call to ``diagnosis-agent`` pins ``A2A-Version: 1.0`` (the repository invariant).
"""

import copy
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import httpx

from a2a_mesh.adapters.a2a_client import SKILL_METADATA_KEY, USAGE_METADATA_KEY
from a2a_mesh.contracts import ContractError, validate
from a2a_mesh.security import ClientCredentialsTokenSource, OAuth2TokenError
from a2a_mesh.telemetry.spans import a2a_client, ainject_trace

__all__ = [
    "FILTER_STATES",
    "TERMINAL_STATES",
    "CommsBoardClient",
    "DiagnosisClient",
    "DiagnosisError",
    "ReviewSubmitError",
    "ScenarioCatalog",
    "ScenarioEntry",
    "TaskPage",
    "extract_task_view",
]

_A2A_HEADERS: Final = {"A2A-Version": "1.0"}
_SCOPE_DIAGNOSE: Final = "a2a:diagnose_incident"
_SCOPE_REVIEW: Final = "a2a:review_incident"
_TASK_NOT_FOUND_CODE: Final = -32001
_MAX_INCIDENT_ID_LENGTH: Final = 64

FILTER_STATES: Final[dict[str, str]] = {
    "working": "TASK_STATE_WORKING",
    "input-required": "TASK_STATE_INPUT_REQUIRED",
    "completed": "TASK_STATE_COMPLETED",
    "failed": "TASK_STATE_FAILED",
    "canceled": "TASK_STATE_CANCELED",
    "rejected": "TASK_STATE_REJECTED",
}

TERMINAL_STATES: Final = frozenset(
    {
        "TASK_STATE_COMPLETED",
        "TASK_STATE_FAILED",
        "TASK_STATE_CANCELED",
        "TASK_STATE_REJECTED",
    }
)

_STATE_LABELS: Final[dict[str, str]] = {
    "TASK_STATE_SUBMITTED": "Enviada",
    "TASK_STATE_WORKING": "En curso",
    "TASK_STATE_INPUT_REQUIRED": "Esperando revisión",
    "TASK_STATE_COMPLETED": "Completada",
    "TASK_STATE_FAILED": "Fallida",
    "TASK_STATE_CANCELED": "Cancelada",
    "TASK_STATE_REJECTED": "Rechazada",
}


class DiagnosisError(RuntimeError):
    """The diagnosis agent could not be reached or returned an unexpected JSON-RPC payload."""


class ReviewSubmitError(ValueError):
    """The diagnosis review Update validator refused the submission with a fixed reason code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class TaskPage:
    tasks: tuple[dict[str, Any], ...]
    next_page_token: str
    total_size: int
    page_size: int


@dataclass(frozen=True, slots=True)
class ScenarioEntry:
    id: str
    title: str
    incident: dict[str, Any]


class ScenarioCatalog:
    """Recorded demo scenarios loaded from ``evals/scenarios/*.json``."""

    def __init__(self, entries: tuple[ScenarioEntry, ...]) -> None:
        self._entries = entries
        self._by_id = {entry.id: entry for entry in entries}

    @classmethod
    def load(cls, directory: Path) -> "ScenarioCatalog":
        if not directory.is_dir():
            return cls(())
        loaded: list[ScenarioEntry] = []
        for path in sorted(directory.glob("*.json")):
            data = json.loads(path.read_text(encoding="utf-8"))
            validate("scenario.v1", data)
            loaded.append(
                ScenarioEntry(
                    id=str(data["id"]),
                    title=str(data["title"]),
                    incident=dict(data["incident"]),
                )
            )
        return cls(tuple(loaded))

    def entries(self) -> tuple[ScenarioEntry, ...]:
        return self._entries

    def build_incident(self, scenario_id: str, *, fresh: bool = True) -> dict[str, Any]:
        entry = self._by_id.get(scenario_id)
        if entry is None:
            raise KeyError(f"unknown scenario: {scenario_id}")
        incident = copy.deepcopy(entry.incident)
        if fresh:
            base = str(incident["incident_id"])
            suffix = f":console-{uuid.uuid4().hex[:8]}"
            incident["incident_id"] = base[: _MAX_INCIDENT_ID_LENGTH - len(suffix)] + suffix
        validate("incident.v1", incident)
        return incident


class DiagnosisClient:
    """Typed A2A 1.0 JSON-RPC client for the operator console."""

    def __init__(
        self,
        base_url: str,
        *,
        token_source: ClientCredentialsTokenSource | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 30.0,
    ) -> None:
        self._token_source = token_source
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers=_A2A_HEADERS,
            event_hooks={"request": [ainject_trace]},
            transport=transport,
            timeout=timeout,
            follow_redirects=False,
        )

    async def aclose(self) -> None:
        await self._http.aclose()
        if self._token_source is not None:
            await self._token_source.aclose()

    async def _rpc(
        self, method: str, params: dict[str, Any], *, scope: str | None = None
    ) -> dict[str, Any]:
        body = {"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": method, "params": params}
        headers: dict[str, str] = {}
        if self._token_source is not None:
            try:
                bearer = await self._token_source.token(scope=scope)
            except OAuth2TokenError as error:
                raise DiagnosisError(f"diagnosis-agent token unavailable: {error.code}") from None
            headers["Authorization"] = f"Bearer {bearer}"
        with a2a_client(method, "diagnosis-agent"):
            try:
                response = await self._http.post("/", json=body, headers=headers)
                response.raise_for_status()
                payload: dict[str, Any] = response.json()
            except (httpx.HTTPError, ValueError) as error:
                raise DiagnosisError(
                    f"diagnosis-agent unavailable: {type(error).__name__}"
                ) from None
            if not isinstance(payload, dict):
                raise DiagnosisError("diagnosis-agent returned malformed JSON-RPC response")
            return payload

    async def list_tasks(
        self,
        *,
        status: str | None = None,
        page_size: int = 20,
        page_token: str | None = None,
        include_artifacts: bool = True,
    ) -> TaskPage:
        params: dict[str, Any] = {
            "pageSize": max(1, min(page_size, 50)),
            "includeArtifacts": include_artifacts,
        }
        if status and status in FILTER_STATES:
            params["status"] = FILTER_STATES[status]
        if page_token:
            params["pageToken"] = page_token
        payload = await self._rpc("ListTasks", params, scope=_SCOPE_REVIEW)
        if "error" in payload:
            raise DiagnosisError(str(payload["error"].get("message", "ListTasks failed")))
        result = payload.get("result")
        if not isinstance(result, dict):
            raise DiagnosisError("ListTasks returned no result")
        raw_tasks = result.get("tasks") or []
        return TaskPage(
            tasks=tuple(t for t in raw_tasks if isinstance(t, dict)),
            next_page_token=str(result.get("nextPageToken") or ""),
            total_size=int(result.get("totalSize") or 0),
            page_size=int(result.get("pageSize") or params["pageSize"]),
        )

    async def get_task(self, task_id: str) -> dict[str, Any] | None:
        payload = await self._rpc("GetTask", {"id": task_id}, scope=_SCOPE_REVIEW)
        if "error" in payload:
            error = payload["error"]
            if isinstance(error, dict) and error.get("code") == _TASK_NOT_FOUND_CODE:
                return None
            raise DiagnosisError(str(error.get("message", "GetTask failed")))
        result = payload.get("result")
        if not isinstance(result, dict):
            raise DiagnosisError("GetTask returned no task")
        return result

    async def submit_incident(
        self, incident: Mapping[str, Any], *, requested_by: str
    ) -> dict[str, Any]:
        request = {"incident": dict(incident), "requested_by": requested_by[:64] or "console"}
        validate("diagnose-incident-input.v1", request)
        message = {
            "messageId": str(uuid.uuid4()),
            "role": "ROLE_USER",
            "parts": [{"data": request, "mediaType": "application/json"}],
            "metadata": {SKILL_METADATA_KEY: "diagnose_incident"},
        }
        payload = await self._rpc("SendMessage", {"message": message}, scope=_SCOPE_DIAGNOSE)
        if "error" in payload:
            raise DiagnosisError(str(payload["error"].get("message", "SendMessage failed")))
        task = (payload.get("result") or {}).get("task")
        if not isinstance(task, dict):
            raise DiagnosisError("SendMessage returned no task")
        return task

    async def submit_review(
        self, task_id: str, context_id: str, submission: Mapping[str, Any]
    ) -> dict[str, Any]:
        validate("review-submission.v1", submission)
        message = {
            "messageId": str(uuid.uuid4()),
            "taskId": task_id,
            "contextId": context_id,
            "role": "ROLE_USER",
            "parts": [{"data": dict(submission), "mediaType": "application/json"}],
            "metadata": {SKILL_METADATA_KEY: "diagnose_incident"},
        }
        payload = await self._rpc("SendMessage", {"message": message}, scope=_SCOPE_REVIEW)
        if "error" in payload:
            error = payload["error"]
            code = (
                str(error.get("message") or "review_rejected")
                if isinstance(error, dict)
                else "review_rejected"
            )
            raise ReviewSubmitError(code)
        task = (payload.get("result") or {}).get("task")
        if not isinstance(task, dict):
            raise DiagnosisError("review SendMessage returned no task")
        return task


class CommsBoardClient:
    """Reads the public published notices feed from ``comms-agent`` (``GET /public/notices``)."""

    def __init__(
        self,
        base_url: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 10.0,
    ) -> None:
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            event_hooks={"request": [ainject_trace]},
            transport=transport,
            timeout=timeout,
            follow_redirects=False,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def latest_notices(self, *, limit: int = 50) -> list[dict[str, Any]]:
        capped = max(1, min(limit, 100))
        response = await self._http.get("/public/notices", params={"limit": capped})
        response.raise_for_status()
        data = response.json()
        notices = data.get("notices") if isinstance(data, dict) else None
        if not isinstance(notices, list):
            return []
        return [item for item in notices if isinstance(item, dict)]


def _extract_incident_from_history(task: Mapping[str, Any]) -> dict[str, Any] | None:
    history = task.get("history") or []
    for message in history:
        if not isinstance(message, dict):
            continue
        for part in message.get("parts") or []:
            if not isinstance(part, dict):
                continue
            data = part.get("data")
            if isinstance(data, dict) and isinstance(data.get("incident"), dict):
                return dict(data["incident"])
    return None


def _status_text(status: Mapping[str, Any]) -> str:
    message = status.get("message")
    if not isinstance(message, dict):
        return ""
    texts = [
        str(part["text"])
        for part in (message.get("parts") or [])
        if isinstance(part, dict) and isinstance(part.get("text"), str)
    ]
    return " ".join(texts).strip()


def extract_task_view(task: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a raw A2A task JSON dict into structured fields for console templates."""
    raw_status = task.get("status")
    status: Mapping[str, Any] = raw_status if isinstance(raw_status, dict) else {}
    state = str(status.get("state") or "TASK_STATE_UNSPECIFIED")
    raw_metadata = task.get("metadata")
    metadata: Mapping[str, Any] = raw_metadata if isinstance(raw_metadata, dict) else {}

    diagnosis: dict[str, Any] | None = None
    plan: dict[str, Any] | None = None
    drafts: list[dict[str, Any]] = []
    proposals: list[dict[str, Any]] = []
    review_request: dict[str, Any] | None = None
    published: list[dict[str, Any]] = []
    tickets: list[dict[str, Any]] = []
    report: dict[str, Any] | None = None

    for artifact in task.get("artifacts") or []:
        if not isinstance(artifact, dict):
            continue
        raw_art_meta = artifact.get("metadata")
        art_meta: Mapping[str, Any] = raw_art_meta if isinstance(raw_art_meta, dict) else {}
        contract = art_meta.get("mesh.contract")
        parts = artifact.get("parts") or []
        data = parts[0].get("data") if parts and isinstance(parts[0], dict) else None
        if not isinstance(data, dict):
            continue
        if contract == "diagnosis.v1":
            diagnosis = data
        elif contract == "action-plan.v1":
            plan = data
        elif contract == "notice-draft.v1":
            drafts.append(data)
        elif contract == "ticket-proposal.v1":
            proposals.append(data)
        elif contract == "review-request.v1":
            try:
                validate("review-request.v1", data)
                review_request = data
            except ContractError:
                review_request = None
        elif contract == "published-notice.v1":
            published.append(data)
        elif contract == "ticket-ref.v1":
            tickets.append(data)
        elif contract in {"incident-report.v2", "incident-report.v1"}:
            report = data

    incident = _extract_incident_from_history(task)
    incident_id = ""
    if incident is not None:
        incident_id = str(incident.get("incident_id") or "")
    elif review_request is not None:
        incident_id = str(review_request.get("incident_id") or "")
    elif diagnosis is not None:
        incident_id = str(diagnosis.get("incident_id") or "")
    elif report is not None:
        incident_id = str(report.get("incident_id") or "")

    timeline: list[dict[str, str]] = []
    if report is not None and isinstance(report.get("steps"), list):
        for step in report["steps"]:
            timeline.append({"step": str(step), "status": "done"})
    else:
        if diagnosis is not None:
            timeline.append({"step": "diagnose", "status": "done"})
        if plan is not None:
            timeline.append({"step": "plan_actions", "status": "done"})
        if drafts or proposals:
            timeline.append({"step": "delegate_drafts", "status": "done"})
        if review_request is not None:
            timeline.append({"step": f"review ({review_request['stage']})", "status": "active"})
    status_message = _status_text(status)
    if status_message:
        timeline.append({"step": status_message, "status": "current"})

    return {
        "id": str(task.get("id") or ""),
        "context_id": str(task.get("contextId") or ""),
        "state": state,
        "state_label": _STATE_LABELS.get(state, state),
        "is_terminal": state in TERMINAL_STATES,
        "seq": int(metadata.get("mesh.seq") or 0),
        "workflow_id": str(metadata.get("mesh.workflow_id") or ""),
        "usage": metadata.get(USAGE_METADATA_KEY),
        "status_text": status_message,
        "timestamp": str(status.get("timestamp") or ""),
        "incident_id": incident_id,
        "incident": incident,
        "diagnosis": diagnosis,
        "plan": plan,
        "drafts": drafts,
        "proposals": proposals,
        "review_request": review_request,
        "published": published,
        "tickets": tickets,
        "report": report,
        "timeline": timeline,
    }
