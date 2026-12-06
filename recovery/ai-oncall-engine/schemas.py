"""Canonical Pydantic JSON contracts for AutoSRE AI Engine <-> Recovery Engine."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field, field_validator


class ScenarioType(str, Enum):
    JAVA_NPE_PACKAGE = "java_npe_package"
    JAVA_NPE_CGPA = "java_npe_cgpa"
    SUSTAINED_HIGH_CPU = "sustained_high_cpu"
    MYSQL_CONNECTION_FAILURE = "mysql_connection_failure"


class AllowedCapability(str, Enum):
    APPLY_KNOWN_CODE_PATCH = "apply_known_code_patch"
    RESTART_APP = "restart_app"
    RESTART_DATABASE = "restart_database"


class IncidentState(str, Enum):
    PROPOSED = "PROPOSED"
    AWAITING_SANDBOX_APPROVAL = "AWAITING_SANDBOX_APPROVAL"
    SANDBOX_TESTING = "SANDBOX_TESTING"
    SANDBOX_FAILED = "SANDBOX_FAILED"
    AWAITING_PRODUCTION_APPROVAL = "AWAITING_PRODUCTION_APPROVAL"
    EXECUTING_PRODUCTION = "EXECUTING_PRODUCTION"
    RECOVERED = "RECOVERED"
    VERIFICATION_FAILED = "VERIFICATION_FAILED"
    REJECTED = "REJECTED"
    CLOSED = "CLOSED"


class ApprovalStage(str, Enum):
    SANDBOX = "sandbox"
    PRODUCTION = "production"


class ApprovalDecision(str, Enum):
    APPROVED = "approved"
    REJECTED = "rejected"


class CodePatchSpec(BaseModel):
    """Exact code replacement specification for apply_known_code_patch."""

    file_path: str = Field(..., description="Relative path inside CAMPUS_PMS_ROOT, e.g. src/main/java/...")
    original_snippet: str = Field(..., min_length=1, description="Exact original code block expected in file")
    patched_snippet: str = Field(..., min_length=1, description="Replacement code block")
    line_hint: Optional[int] = Field(default=None, ge=1, description="Optional line number hint from stack trace")


class SandboxHttpTest(BaseModel):
    """Concrete request used to reproduce a Java NPE before and after the patch."""

    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = "POST"
    path: str = Field(..., min_length=2, description="Path on sandbox app, beginning with '/', never a full URL")
    query_params: Dict[str, Any] = Field(default_factory=dict)
    request_json: Optional[Dict[str, Any]] = None
    headers: Dict[str, str] = Field(default_factory=dict)
    failure_status_codes: List[int] = Field(default_factory=lambda: [500], min_length=1)
    expected_status_codes: List[int] = Field(default_factory=lambda: [200], min_length=1)

    @field_validator("path")
    @classmethod
    def validate_relative_path(cls, value: str) -> str:
        if not value.startswith("/") or value.startswith("//") or "://" in value:
            raise ValueError("sandbox_test.path must be a relative HTTP path beginning with one '/'")
        return value


class TelemetryEvidence(BaseModel):
    """Supporting evidence captured by AI Engine or monitor."""

    stack_trace: Optional[str] = None
    log_excerpt: Optional[str] = None
    cpu_percent: Optional[float] = Field(default=None, ge=0.0, le=1000.0)
    cpu_duration_seconds: Optional[int] = Field(default=None, ge=0)
    db_error: Optional[str] = None
    health_status_code: Optional[int] = None


class RecoveryProposalRequest(BaseModel):
    """Incoming JSON proposal sent by the external AI Engine over HTTP."""

    incident_id: Optional[str] = Field(
        default=None,
        description="Existing incident ID when proposing an alternative fix after rejection/failure",
    )
    proposal_id: Optional[str] = Field(default=None, description="Optional caller-supplied proposal identifier")
    source: str = Field(default="ai-engine", description="Originating AI agent/service identifier")
    scenario_type: ScenarioType
    error_signature: str = Field(..., min_length=3, description="Deterministic signature of the failure")
    diagnosis: str = Field(..., min_length=5, description="Root-cause diagnosis provided by the AI Engine")
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)
    capability: str = Field(..., description="Requested capability name (must be in CapabilityRegistry)")
    target_service: Optional[str] = Field(default=None, description="Target service name for container operations")
    code_patch: Optional[CodePatchSpec] = None
    sandbox_test: Optional[SandboxHttpTest] = None
    parameters: Dict[str, Any] = Field(default_factory=dict)
    evidence: TelemetryEvidence = Field(default_factory=TelemetryEvidence)
    verify_with_maven: bool = Field(default=True, description="Whether to run Maven compilation/tests for code patches")

    @field_validator("capability")
    @classmethod
    def normalize_capability(cls, value: str) -> str:
        return value.strip()


class RegistryValidationResult(BaseModel):
    """Result of validating a proposal against CapabilityRegistry."""

    allowed: bool
    capability: str
    reason: str
    checked_rules: List[str] = Field(default_factory=list)


class ApprovalRequest(BaseModel):
    """Human-in-the-loop approval or rejection payload."""

    incident_id: str
    proposal_id: str
    stage: ApprovalStage
    decision: ApprovalDecision
    reviewer: str = Field(..., min_length=1, description="Name or ID of human operator")
    reason: str = Field(default="", description="Mandatory explanation when rejecting; optional when approving")
    close_incident: bool = Field(
        default=False,
        description="If true on rejection, permanently closes the incident and stops further proposals",
    )


class FeedbackPayload(BaseModel):
    """Structured feedback sent back to the external AI Engine."""

    incident_id: str
    proposal_id: str
    stage: str
    outcome: Literal["rejected", "sandbox_failed", "verification_failed", "recovered", "closed"]
    reason: str
    attempt_number: int
    max_attempts: int
    can_retry: bool
    details: Dict[str, Any] = Field(default_factory=dict)
    timestamp: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class VerificationCheckResult(BaseModel):
    """Single independent verification check output."""

    name: str
    passed: bool
    honest_assessment: str
    observed_state: Dict[str, Any] = Field(default_factory=dict)


class VerificationReport(BaseModel):
    """Combined independent verification output (never just exit codes)."""

    overall_passed: bool
    root_cause_proven_fixed: bool
    summary: str
    checks: List[VerificationCheckResult] = Field(default_factory=list)
    timestamp: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class ProposalRecord(BaseModel):
    """Stored proposal and lifecycle evidence for an incident."""

    proposal_id: str
    incident_id: str
    attempt_number: int
    source: str
    scenario_type: str
    error_signature: str
    diagnosis: str
    confidence: float
    capability: str
    target_service: Optional[str] = None
    code_patch: Optional[Dict[str, Any]] = None
    parameters: Dict[str, Any] = Field(default_factory=dict)
    evidence: Dict[str, Any] = Field(default_factory=dict)
    registry_validation: Dict[str, Any] = Field(default_factory=dict)
    sandbox_approval: Optional[Dict[str, Any]] = None
    sandbox_result: Optional[Dict[str, Any]] = None
    production_approval: Optional[Dict[str, Any]] = None
    production_result: Optional[Dict[str, Any]] = None
    final_verification: Optional[Dict[str, Any]] = None
    status: str
    created_at: str


class IncidentResponse(BaseModel):
    """Full incident state returned by GET /recovery/incidents/{id} and POST endpoints."""

    incident_id: str
    error_signature: str
    scenario_type: str
    state: IncidentState
    proposal_count: int
    max_proposals: int
    known_pattern_matched: bool = False
    matched_pattern_id: Optional[str] = None
    active_proposal_id: Optional[str] = None
    proposals: List[ProposalRecord] = Field(default_factory=list)
    feedback_history: List[Dict[str, Any]] = Field(default_factory=list)
    created_at: str
    updated_at: str
    message: str = ""
