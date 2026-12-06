"""Tests for two-stage human approval, rejection feedback, and max-3 proposal limit."""

from __future__ import annotations

import pytest

from recovery_engine import RecoveryEngineError
from schemas import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalStage,
    CodePatchSpec,
    IncidentState,
    RecoveryProposalRequest,
    SandboxHttpTest,
    ScenarioType,
)


def _sample_patch_proposal(incident_id: str | None = None) -> RecoveryProposalRequest:
    return RecoveryProposalRequest(
        incident_id=incident_id,
        scenario_type=ScenarioType.JAVA_NPE_PACKAGE,
        error_signature="StudentJobController.java:100:NullPointerException:getPackageLpa",
        diagnosis="Null packageLpa check missing",
        capability="apply_known_code_patch",
        code_patch=CodePatchSpec(
            file_path="src/main/java/com/placement/controller/StudentJobController.java",
            original_snippet="if (minPackage != null && j.getPackageLpa() < minPackage) {",
            patched_snippet="if (minPackage != null && (j.getPackageLpa() == null || j.getPackageLpa() < minPackage)) {",
        ),
        sandbox_test=SandboxHttpTest(method="POST", path="/test/package", request_json={"studentId": 1}),
        verify_with_maven=True,
    )


def test_production_approval_blocked_before_sandbox_approval(recovery_engine):
    inc = recovery_engine.submit_proposal(_sample_patch_proposal())
    assert inc.state == IncidentState.AWAITING_SANDBOX_APPROVAL

    with pytest.raises(RecoveryEngineError) as exc:
        recovery_engine.process_approval(
            ApprovalRequest(
                incident_id=inc.incident_id,
                proposal_id=inc.active_proposal_id,
                stage=ApprovalStage.PRODUCTION,
                decision=ApprovalDecision.APPROVED,
                reviewer="admin",
            )
        )
    assert exc.value.status_code == 409


def test_rejection_requires_reason_and_records_feedback(recovery_engine):
    inc = recovery_engine.submit_proposal(_sample_patch_proposal())
    prop_id = inc.active_proposal_id

    # Missing reason rejected
    with pytest.raises(RecoveryEngineError):
        recovery_engine.process_approval(
            ApprovalRequest(
                incident_id=inc.incident_id,
                proposal_id=prop_id,
                stage=ApprovalStage.SANDBOX,
                decision=ApprovalDecision.REJECTED,
                reviewer="admin",
                reason="",
            )
        )

    # Rejection with reason transitions to REJECTED and stores AI feedback
    rejected = recovery_engine.process_approval(
        ApprovalRequest(
            incident_id=inc.incident_id,
            proposal_id=prop_id,
            stage=ApprovalStage.SANDBOX,
            decision=ApprovalDecision.REJECTED,
            reviewer="yogesh",
            reason="Need to verify negative package values too.",
        )
    )
    assert rejected.state == IncidentState.REJECTED
    assert len(rejected.feedback_history) == 1
    assert rejected.feedback_history[0]["outcome"] == "rejected"
    assert rejected.feedback_history[0]["payload"]["can_retry"] is True


def test_max_three_proposals_enforced_and_closes_incident(recovery_engine):
    inc = recovery_engine.submit_proposal(_sample_patch_proposal())
    inc_id = inc.incident_id

    for attempt in range(1, 4):
        if attempt > 1:
            inc = recovery_engine.submit_proposal(_sample_patch_proposal(incident_id=inc_id))
        inc = recovery_engine.process_approval(
            ApprovalRequest(
                incident_id=inc_id,
                proposal_id=inc.active_proposal_id,
                stage=ApprovalStage.SANDBOX,
                decision=ApprovalDecision.REJECTED,
                reviewer="yogesh",
                reason=f"Rejected attempt {attempt}",
            )
        )

    assert inc.proposal_count == 3
    assert inc.state == IncidentState.CLOSED
    assert inc.feedback_history[-1]["payload"]["can_retry"] is False

    with pytest.raises(RecoveryEngineError) as exc:
        recovery_engine.submit_proposal(_sample_patch_proposal(incident_id=inc_id))
    assert exc.value.status_code == 409


def test_human_can_close_incident_on_first_rejection(recovery_engine):
    inc = recovery_engine.submit_proposal(_sample_patch_proposal())
    closed = recovery_engine.process_approval(
        ApprovalRequest(
            incident_id=inc.incident_id,
            proposal_id=inc.active_proposal_id,
            stage=ApprovalStage.SANDBOX,
            decision=ApprovalDecision.REJECTED,
            reviewer="yogesh",
            reason="Duplicate false alarm.",
            close_incident=True,
        )
    )
    assert closed.state == IncidentState.CLOSED


def test_blocks_new_proposal_while_previous_is_pending(recovery_engine):
    incident = recovery_engine.submit_proposal(_sample_patch_proposal())
    with pytest.raises(RecoveryEngineError) as exc:
        recovery_engine.submit_proposal(_sample_patch_proposal(incident_id=incident.incident_id))
    assert exc.value.status_code == 409
    assert "already has an active proposal" in exc.value.message
