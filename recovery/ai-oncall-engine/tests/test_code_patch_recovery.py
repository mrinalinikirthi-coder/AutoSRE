"""Tests for Scenario 1 (StudentJobController NPE) & Scenario 2 (EligibilityService NPE)."""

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
    VerificationCheckResult,
)


def _mock_maven_pass(monkeypatch, recovery_engine):
    monkeypatch.setattr(
        recovery_engine.verifier,
        "verify_http_health",
        lambda url=None, wait_seconds=None: VerificationCheckResult(
            name="http_health_check", passed=True, honest_assessment="fake sandbox HTTP 200", observed_state={"status_code": 200}
        ),
    )
    monkeypatch.setattr(
        recovery_engine.code_handler,
        "_request_sandbox_case",
        lambda base_url, test_spec, expect_failure: {"passed": True, "status_code": 500 if expect_failure else 200},
    )
    monkeypatch.setattr(
        recovery_engine.verifier,
        "run_maven_verification",
        lambda repo_root, run_tests=True: VerificationCheckResult(
            name="maven_test",
            passed=True,
            honest_assessment="Maven 'test' succeeded (4 tests, 0 failures).",
            observed_state={"returncode": 0, "build_success_marker": True, "test_batches": [{"run": 4, "failures": 0, "errors": 0}]},
        ),
    )


def test_precondition_rejects_mismatched_original_snippet(recovery_engine):
    req = RecoveryProposalRequest(
        scenario_type=ScenarioType.JAVA_NPE_PACKAGE,
        error_signature="StudentJobController.java:100:NullPointerException:getPackageLpa",
        diagnosis="Wrong original snippet supplied by AI",
        capability="apply_known_code_patch",
        code_patch=CodePatchSpec(
            file_path="src/main/java/com/placement/controller/StudentJobController.java",
            original_snippet="THIS_LINE_DOES_NOT_EXIST_IN_FILE();",
            patched_snippet="// patched",
        ),
        sandbox_test=SandboxHttpTest(method="POST", path="/test/package", request_json={"studentId": 1}),
    )
    with pytest.raises(RecoveryEngineError) as exc:
        recovery_engine.submit_proposal(req)
    assert exc.value.status_code == 422
    assert "Original snippet not found" in exc.value.message


def test_scenario1_student_job_controller_npe_full_recovery(monkeypatch, recovery_engine, test_config):
    _mock_maven_pass(monkeypatch, recovery_engine)

    req = RecoveryProposalRequest(
        scenario_type=ScenarioType.JAVA_NPE_PACKAGE,
        error_signature="StudentJobController.java:100:NullPointerException:getPackageLpa",
        diagnosis="NullPointerException unboxing j.getPackageLpa() when packageLpa is null.",
        capability="apply_known_code_patch",
        code_patch=CodePatchSpec(
            file_path="src/main/java/com/placement/controller/StudentJobController.java",
            original_snippet="if (minPackage != null && j.getPackageLpa() < minPackage) {",
            patched_snippet="if (minPackage != null && (j.getPackageLpa() == null || j.getPackageLpa() < minPackage)) {",
            line_hint=100,
        ),
        sandbox_test=SandboxHttpTest(method="POST", path="/test/package", request_json={"studentId": 1}, failure_status_codes=[500], expected_status_codes=[200]),
    )

    inc = recovery_engine.submit_proposal(req)
    assert inc.known_pattern_matched is True
    assert inc.matched_pattern_id == "PAT-NPE-PACKAGE"
    prop_id = inc.active_proposal_id

    # Stage 1 approval -> runs sandbox test without changing isolated_repo yet
    target_file = test_config.campus_pms_root / "src/main/java/com/placement/controller/StudentJobController.java"
    assert "j.getPackageLpa() == null" not in target_file.read_text(encoding="utf-8")

    inc = recovery_engine.process_approval(
        ApprovalRequest(
            incident_id=inc.incident_id,
            proposal_id=prop_id,
            stage=ApprovalStage.SANDBOX,
            decision=ApprovalDecision.APPROVED,
            reviewer="yogesh",
        )
    )
    assert inc.state == IncidentState.AWAITING_PRODUCTION_APPROVAL
    assert "j.getPackageLpa() == null" in inc.proposals[0].sandbox_result["diff"]
    # Production copy still untouched before Stage 2 approval
    assert "j.getPackageLpa() == null" not in target_file.read_text(encoding="utf-8")

    # Stage 2 approval -> patches production copy and runs verification
    inc = recovery_engine.process_approval(
        ApprovalRequest(
            incident_id=inc.incident_id,
            proposal_id=prop_id,
            stage=ApprovalStage.PRODUCTION,
            decision=ApprovalDecision.APPROVED,
            reviewer="yogesh",
        )
    )
    assert inc.state == IncidentState.RECOVERED
    assert "j.getPackageLpa() == null" in target_file.read_text(encoding="utf-8")
    assert inc.proposals[0].final_verification["root_cause_proven_fixed"] is False
    # The fake sandbox_test replay is not served by a running app, so the fix is not claimed as proven.
    assert "rebuild/redeploy succeeded" in inc.proposals[0].final_verification["summary"]


def test_scenario2_eligibility_service_npe_full_recovery(monkeypatch, recovery_engine, test_config):
    _mock_maven_pass(monkeypatch, recovery_engine)

    req = RecoveryProposalRequest(
        scenario_type=ScenarioType.JAVA_NPE_CGPA,
        error_signature="EligibilityService.java:141:NullPointerException:getMinCgpa",
        diagnosis="NullPointerException unboxing job.getMinCgpa() when minCgpa is null.",
        capability="apply_known_code_patch",
        code_patch=CodePatchSpec(
            file_path="src/main/java/com/placement/service/EligibilityService.java",
            original_snippet="if (student.getCgpa() == null || student.getCgpa() < job.getMinCgpa()) {",
            patched_snippet="if (job.getMinCgpa() != null && (student.getCgpa() == null || student.getCgpa() < job.getMinCgpa())) {",
            line_hint=141,
        ),
        sandbox_test=SandboxHttpTest(method="POST", path="/test/eligibility", request_json={"studentId": 1}, failure_status_codes=[500], expected_status_codes=[200]),
    )

    inc = recovery_engine.submit_proposal(req)
    assert inc.matched_pattern_id == "PAT-NPE-CGPA"
    prop_id = inc.active_proposal_id

    inc = recovery_engine.process_approval(
        ApprovalRequest(
            incident_id=inc.incident_id,
            proposal_id=prop_id,
            stage=ApprovalStage.SANDBOX,
            decision=ApprovalDecision.APPROVED,
            reviewer="yogesh",
        )
    )
    assert inc.state == IncidentState.AWAITING_PRODUCTION_APPROVAL

    inc = recovery_engine.process_approval(
        ApprovalRequest(
            incident_id=inc.incident_id,
            proposal_id=prop_id,
            stage=ApprovalStage.PRODUCTION,
            decision=ApprovalDecision.APPROVED,
            reviewer="yogesh",
        )
    )
    assert inc.state == IncidentState.RECOVERED
    target_file = test_config.campus_pms_root / "src/main/java/com/placement/service/EligibilityService.java"
    assert "job.getMinCgpa() != null" in target_file.read_text(encoding="utf-8")
