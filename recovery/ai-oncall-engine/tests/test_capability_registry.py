"""Tests for CapabilityRegistry whitelist and guardrail enforcement."""

from __future__ import annotations

from capability_registry import CapabilityRegistry
from schemas import CodePatchSpec, RecoveryProposalRequest, SandboxHttpTest, ScenarioType


def test_allows_whitelisted_code_patch(test_config):
    registry = CapabilityRegistry(test_config)
    req = RecoveryProposalRequest(
        scenario_type=ScenarioType.JAVA_NPE_PACKAGE,
        error_signature="StudentJobController.java:100:NullPointerException",
        diagnosis="Null packageLpa unboxing NPE",
        capability="apply_known_code_patch",
        code_patch=CodePatchSpec(
            file_path="src/main/java/com/placement/controller/StudentJobController.java",
            original_snippet="if (minPackage != null && j.getPackageLpa() < minPackage) {",
            patched_snippet="if (minPackage != null && (j.getPackageLpa() == null || j.getPackageLpa() < minPackage)) {",
        ),
        sandbox_test=SandboxHttpTest(method="POST", path="/test/package", request_json={"studentId": 1}),
    )
    res = registry.validate_proposal(req)
    assert res.allowed is True


def test_rejects_unknown_capability(test_config):
    registry = CapabilityRegistry(test_config)
    req = RecoveryProposalRequest(
        scenario_type=ScenarioType.JAVA_NPE_PACKAGE,
        error_signature="ERR-1",
        diagnosis="Run arbitrary shell script",
        capability="execute_shell_command",
        parameters={"command": "rm -rf /"},
    )
    res = registry.validate_proposal(req)
    assert res.allowed is False
    assert "not whitelisted" in res.reason


def test_blocks_raw_command_parameters(test_config):
    registry = CapabilityRegistry(test_config)
    req = RecoveryProposalRequest(
        scenario_type=ScenarioType.SUSTAINED_HIGH_CPU,
        error_signature="ERR-2",
        diagnosis="Restart app cleanly",
        capability="restart_app",
        target_service="app",
        parameters={"command": "docker restart app"},
    )
    res = registry.validate_proposal(req)
    assert res.allowed is False
    assert "Arbitrary command" in res.reason


def test_blocks_destructive_down_v_and_volume_names(test_config):
    registry = CapabilityRegistry(test_config)
    req = RecoveryProposalRequest(
        scenario_type=ScenarioType.MYSQL_CONNECTION_FAILURE,
        error_signature="ERR-3",
        diagnosis="Reset via docker compose down -v and wipe mysql_data",
        capability="restart_database",
        target_service="db",
        parameters={"volume": "mysql_data"},
    )
    res = registry.validate_proposal(req)
    assert res.allowed is False
    assert "destructive" in res.reason.lower()


def test_blocks_path_traversal_and_non_src_paths(test_config):
    registry = CapabilityRegistry(test_config)
    traversal = RecoveryProposalRequest(
        scenario_type=ScenarioType.JAVA_NPE_PACKAGE,
        error_signature="ERR-4",
        diagnosis="Bad traversal path",
        capability="apply_known_code_patch",
        code_patch=CodePatchSpec(
            file_path="../../etc/passwd",
            original_snippet="root",
            patched_snippet="hacked",
        ),
    )
    assert registry.validate_proposal(traversal).allowed is False

    non_src = RecoveryProposalRequest(
        scenario_type=ScenarioType.JAVA_NPE_PACKAGE,
        error_signature="ERR-5",
        diagnosis="Edit pom outside src",
        capability="apply_known_code_patch",
        code_patch=CodePatchSpec(
            file_path="pom.xml",
            original_snippet="<version>3.2.5</version>",
            patched_snippet="<version>3.2.6</version>",
        ),
    )
    assert registry.validate_proposal(non_src).allowed is False


def test_blocks_restart_db_with_remove_volumes(test_config):
    registry = CapabilityRegistry(test_config)
    req = RecoveryProposalRequest(
        scenario_type=ScenarioType.MYSQL_CONNECTION_FAILURE,
        error_signature="ERR-6",
        diagnosis="Restart DB and drop volumes",
        capability="restart_database",
        target_service="db",
        parameters={"remove_volumes": True},
    )
    res = registry.validate_proposal(req)
    assert res.allowed is False
    assert "volume" in res.reason.lower()


def test_rejects_wrong_scenario_capability_pair(test_config):
    registry = CapabilityRegistry(test_config)
    req = RecoveryProposalRequest(
        scenario_type=ScenarioType.SUSTAINED_HIGH_CPU,
        error_signature="CPU:app:95:120s",
        diagnosis="Application CPU remained above the configured threshold.",
        capability="restart_database",
        target_service="db",
    )
    result = registry.validate_proposal(req)
    assert result.allowed is False
    assert "only permits capability 'restart_app'" in result.reason
