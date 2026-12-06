"""JSON contracts.

Contract 1 (Monitoring -> AI):         IncidentReport
Contract 2 (AI -> Recovery Engine):    RecoveryProposal
Feedback   (Recovery Engine -> AI):    ProposalFeedback
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


# --------------------------------------------------------------------------
# Contract 1: incident report sent by the Monitoring component
# --------------------------------------------------------------------------
class ContainerState(BaseModel):
    """State of one container, as seen by Monitoring (docker inspect)."""

    status: Literal["running", "exited", "restarting", "paused", "created", "dead", "unknown"] = "unknown"
    health: Literal["healthy", "unhealthy", "starting", "none", "unknown"] = "unknown"
    exit_code: Optional[int] = None


class Metrics(BaseModel):
    """Resource metrics for the application container.

    cpu_percent / cpu_samples are "% of the CPU available to the container"
    (0-100). Docker's own CPUPerc is per core, so Monitoring must divide it by
    the number of cores the container can use.
    """

    cpu_percent: Optional[float] = Field(default=None, ge=0, le=100)
    memory_percent: Optional[float] = Field(default=None, ge=0, le=100)
    cpu_samples: list[float] = Field(default_factory=list, description="Oldest first, each 0-100")
    sample_interval_seconds: Optional[float] = Field(default=None, gt=0)
    response_time_ms: Optional[float] = Field(default=None, ge=0)
    # Used when Monitoring sends no samples, only how long it measured CPU above
    # cpu_sustained_threshold (the Monitoring Engine's format).
    cpu_sustained_seconds: Optional[float] = Field(default=None, ge=0)
    cpu_sustained_threshold: Optional[float] = Field(default=None, ge=0, le=100)

    @field_validator("cpu_samples")
    @classmethod
    def _samples_in_range(cls, v: list[float]) -> list[float]:
        if any(s < 0 or s > 100 for s in v):
            raise ValueError("cpu_samples must be between 0 and 100")
        return v


_DOCKER_TS = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{9}(?:Z|[+-]\d{2}:\d{2}) ", re.MULTILINE)

# Monitoring Engine incident_type -> this engine's failure_type hint.
_MONITORING_TYPES = {
    "java_npe_package": "APP_EXCEPTION",
    "java_npe_cgpa": "APP_EXCEPTION",
    "sustained_high_cpu": "HIGH_CPU",
    "mysql_connection_failure": "DB_CONNECTION_FAILURE",
}
_STATUSES = {"running", "exited", "restarting", "paused", "created", "dead"}
_HEALTHS = {"healthy", "unhealthy", "starting", "none"}


def _container_state(c: dict) -> dict:
    """Monitoring's {name, status, health} -> ContainerState; unknown values become 'unknown'."""
    status = str(c.get("status") or "").lower()
    health = str(c.get("health") or "").lower()
    if health in {"not_configured", "no_healthcheck"}:
        health = "none"
    out = {"status": status if status in _STATUSES else "unknown",
           "health": health if health in _HEALTHS else "unknown"}
    if isinstance(c.get("exit_code"), int):
        out["exit_code"] = c["exit_code"]
    return out


class IncidentReport(BaseModel):
    model_config = ConfigDict(extra="ignore")

    incident_id: str = Field(min_length=1, max_length=100)
    application: str = "Campus PMS"
    detected_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    # Monitoring's own label (a hint only; the AI does its own analysis).
    failure_type: Literal["HTTP_500", "APP_EXCEPTION", "HIGH_CPU", "DB_CONNECTION_FAILURE", "APP_DOWN", "UNKNOWN"] = "UNKNOWN"
    endpoint: Optional[str] = None
    http_status: Optional[int] = Field(default=None, ge=100, le=599)
    logs: str = Field(default="", description="Raw log text (stack traces included)")
    metrics: Metrics = Field(default_factory=Metrics)
    app_container: ContainerState = Field(default_factory=ContainerState)
    db_container: ContainerState = Field(default_factory=ContainerState)
    recent_deployment: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def _from_monitoring_engine(cls, data: Any) -> Any:
        """Accept the Monitoring Engine's payload as well (monitoring/app/alerts/alert_generator.py).

        It sends incident_type / timestamp / evidence{...} instead of failure_type /
        detected_at / metrics / app_container / db_container. Fields already given in
        this engine's own format always win.
        """
        if not isinstance(data, dict) or not isinstance(data.get("evidence"), dict):
            return data
        d = dict(data)
        ev = d["evidence"]

        if "failure_type" not in d and d.get("incident_type") in _MONITORING_TYPES:
            d["failure_type"] = _MONITORING_TYPES[d["incident_type"]]
        if "detected_at" not in d and d.get("timestamp"):
            d["detected_at"] = d["timestamp"]

        if "db_container" not in d and isinstance(ev.get("database_container"), dict):
            d["db_container"] = _container_state(ev["database_container"])
        if "app_container" not in d and ev.get("container_status"):
            d["app_container"] = _container_state({"status": ev["container_status"]})

        if "metrics" not in d and ev.get("cpu_usage_percent") is not None:
            m: dict[str, Any] = {"cpu_percent": min(100.0, max(0.0, float(ev["cpu_usage_percent"])))}
            if ev.get("sustained_duration_seconds") is not None:
                m["cpu_sustained_seconds"] = ev["sustained_duration_seconds"]
                m["cpu_sustained_threshold"] = ev.get("threshold_percent")
            if ev.get("app_memory_usage_percent") is not None:
                m["memory_percent"] = ev["app_memory_usage_percent"]
            d["metrics"] = m
        return d

    @field_validator("logs", mode="before")
    @classmethod
    def _join_log_lines(cls, v: Any) -> str:
        if v is None:
            return ""
        text = "\n".join(str(x) for x in v) if isinstance(v, list) else str(v)
        # `docker logs --timestamps` (used by the Monitoring Engine) prefixes every line with an
        # RFC3339 timestamp with exactly 9 fraction digits; drop it so "\tat ..." frames still parse.
        return _DOCKER_TS.sub("", text)


# --------------------------------------------------------------------------
# Contract 2: recovery proposal sent to the Recovery Engine
# --------------------------------------------------------------------------
class Decision(str, Enum):
    PROPOSE_RECOVERY = "PROPOSE_RECOVERY"     # sent to the Recovery Engine
    NO_ACTION = "NO_ACTION"                   # e.g. a brief CPU spike: keep monitoring
    ESCALATE_TO_HUMAN = "ESCALATE_TO_HUMAN"   # not a known, safely recoverable incident


class ActionName(str, Enum):
    APPLY_KNOWN_CODE_PATCH = "apply_known_code_patch"
    RESTART_APP = "restart_app"
    RESTART_DATABASE = "restart_database"


class ProposedAction(BaseModel):
    action: ActionName
    target: str
    parameters: dict[str, Any] = Field(default_factory=dict)


class FailureDetails(BaseModel):
    summary: str
    endpoint: Optional[str] = None
    http_status: Optional[int] = None
    exception: Optional[str] = None
    location: Optional[str] = None


class CodeChange(BaseModel):
    file_path: str
    line: Optional[int] = None
    before: str
    after: str


class SuggestedFix(BaseModel):
    """Human-readable remedy for the incident (also present for escalations)."""
    fix_type: Literal["code_patch", "restart", "manual", "monitor"]
    summary: str
    steps: list[str]
    code_change: Optional[CodeChange] = None
    verification: list[str] = Field(default_factory=list)


class AnalysisInfo(BaseModel):
    backend: str
    model: Optional[str] = None
    fallback_used: bool = False
    guardrail_notes: list[str] = Field(default_factory=list)
    generated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class RecoveryProposal(BaseModel):
    # --- fields from the agreed Recovery Engine contract ---
    incident_id: str
    incident_type: str
    severity: Literal["low", "medium", "high", "critical"]
    application: str
    failure_details: FailureDetails
    evidence: list[str]
    proposed_action: Optional[ProposedAction]
    reason: str
    suggested_fix: SuggestedFix
    # --- investigation details (for the human reviewer) ---
    decision: Decision
    probable_cause: str
    confidence: Literal["high", "medium", "low"]
    alternative_causes: list[str] = Field(default_factory=list)
    missing_information: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    explanation: str
    requires_human_review: bool = True
    proposal_attempt: int = 1
    analysis: AnalysisInfo


# --------------------------------------------------------------------------
# Feedback from the Recovery Engine (human rejection, etc.)
# --------------------------------------------------------------------------
# proposal_id we give the Recovery Engine: "<incident_id>--attempt-<n>" (recovery_contract.py).
PROPOSAL_ID_SEP = "--attempt-"


class ProposalFeedback(BaseModel):
    incident_id: str
    proposal_attempt: int = Field(ge=1)
    stage: Literal["first_approval", "final_approval", "sandbox_test", "production_verification"]
    outcome: Literal["rejected", "failed", "recovered"]
    reason: str = Field(min_length=1)
    close_automatic_recovery: bool = False
    # Optional fresh evidence collected after the rejection.
    updated_incident: Optional[IncidentReport] = None
    # The Recovery Engine's own id for this incident (needed to send it another proposal).
    recovery_incident_id: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def _from_recovery_engine(cls, data: Any) -> Any:
        """Accept the Recovery Engine's FeedbackPayload (recovery/ai-oncall-engine/schemas.py).

        It sends its own incident_id plus the proposal_id we gave it, stage
        "sandbox" | "production" and outcome rejected | sandbox_failed |
        verification_failed | recovered | closed.
        """
        if not (isinstance(data, dict) and "proposal_id" in data and "proposal_attempt" not in data):
            return data
        pid = str(data.get("proposal_id") or "")
        if PROPOSAL_ID_SEP not in pid:
            raise ValueError(f"proposal_id {pid!r} was not issued by this AI engine")
        our_id, _, attempt = pid.rpartition(PROPOSAL_ID_SEP)
        outcome = data.get("outcome")
        production = data.get("stage") == "production"
        # A human decision carries the reviewer; "closed" is then a rejection that also closes the incident.
        by_human = outcome == "rejected" or "reviewer" in (data.get("details") or {})
        if outcome == "recovered":
            stage, ours = "production_verification", "recovered"
        elif by_human:
            stage, ours = ("final_approval" if production else "first_approval"), "rejected"
        else:
            stage, ours = ("production_verification" if production else "sandbox_test"), "failed"
        return {
            "incident_id": our_id,
            "proposal_attempt": attempt,
            "stage": stage,
            "outcome": ours,
            "reason": data.get("reason") or str(outcome),
            "close_automatic_recovery": outcome == "closed",
            "recovery_incident_id": data.get("incident_id"),
        }


class FeedbackResponse(BaseModel):
    incident_id: str
    status: Literal["NEW_PROPOSAL", "ESCALATED", "CLOSED", "RESOLVED"]
    message: str
    proposal: Optional[RecoveryProposal] = None
    delivery: Optional[dict[str, Any]] = None
