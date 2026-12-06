"""Tests for Scenario 3 (Sustained High CPU) & Scenario 4 (MySQL Connection Failure)."""

from __future__ import annotations

import pytest

from recovery_engine import RecoveryEngine, RecoveryEngineError
from incident_store import IncidentStore
from schemas import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalStage,
    IncidentState,
    RecoveryProposalRequest,
    ScenarioType,
    TelemetryEvidence,
    VerificationCheckResult,
)
from tests.conftest import FakeDockerManager


def test_scenario3_rejects_below_cpu_threshold(recovery_engine):
    req = RecoveryProposalRequest(
        scenario_type=ScenarioType.SUSTAINED_HIGH_CPU,
        error_signature="SUSTAINED_HIGH_CPU:app:>=90pct:120s",
        diagnosis="CPU spike observed",
        capability="restart_app",
        target_service="app",
        evidence=TelemetryEvidence(cpu_percent=45.0, cpu_duration_seconds=120),
    )
    with pytest.raises(RecoveryEngineError) as exc:
        recovery_engine.submit_proposal(req)
    assert exc.value.status_code == 422
    assert "below configured threshold" in exc.value.message


def test_scenario3_high_cpu_restarts_only_app_and_verifies_honestly(monkeypatch, test_config):
    fake = FakeDockerManager(docker_available=True, app_running=True, app_cpu=95.0)
    engine = RecoveryEngine(config=test_config, docker_manager=fake, store=IncidentStore(test_config.db_path))

    monkeypatch.setattr(
        engine.verifier,
        "verify_http_health",
        lambda url=None, wait_seconds=None: VerificationCheckResult(
            name="http_health_check",
            passed=True,
            honest_assessment="HTTP GET http://localhost:8080/ returned 200.",
            observed_state={"status_code": 200},
        ),
    )

    req = RecoveryProposalRequest(
        scenario_type=ScenarioType.SUSTAINED_HIGH_CPU,
        error_signature="SUSTAINED_HIGH_CPU:app:>=90pct:120s",
        diagnosis="App CPU sustained at 95% for 130s; restart app container only.",
        capability="restart_app",
        target_service="app",
        evidence=TelemetryEvidence(cpu_percent=95.0, cpu_duration_seconds=130),
    )

    inc = engine.submit_proposal(req)
    prop_id = inc.active_proposal_id

    inc = engine.process_approval(
        ApprovalRequest(
            incident_id=inc.incident_id,
            proposal_id=prop_id,
            stage=ApprovalStage.SANDBOX,
            decision=ApprovalDecision.APPROVED,
            reviewer="yogesh",
        )
    )
    assert inc.state == IncidentState.AWAITING_PRODUCTION_APPROVAL

    inc = engine.process_approval(
        ApprovalRequest(
            incident_id=inc.incident_id,
            proposal_id=prop_id,
            stage=ApprovalStage.PRODUCTION,
            decision=ApprovalDecision.APPROVED,
            reviewer="yogesh",
        )
    )
    assert inc.state == IncidentState.RECOVERED
    # Restarted ONLY app in production (project_name=None), never db
    prod_restarts = [svc for svc, proj in fake.restarted_services if proj is None]
    assert prod_restarts == ["app"]
    # Honest assessment: restart mitigates load, does NOT prove root cause fixed
    ver = inc.proposals[0].final_verification
    assert ver["overall_passed"] is True
    assert ver["root_cause_proven_fixed"] is False
    assert "NOT proven fixed" in ver["summary"]


def test_scenario4_refuses_blind_restart_when_mysql_healthy(test_config):
    healthy_db = FakeDockerManager(docker_available=True, db_running=True, db_health="healthy", db_reachable=True)
    engine = RecoveryEngine(config=test_config, docker_manager=healthy_db, store=IncidentStore(test_config.db_path))

    req = RecoveryProposalRequest(
        scenario_type=ScenarioType.MYSQL_CONNECTION_FAILURE,
        error_signature="MYSQL_CONNECTION_FAILURE:db:3306",
        diagnosis="Restart MySQL immediately",
        capability="restart_database",
        target_service="db",
    )
    with pytest.raises(RecoveryEngineError) as exc:
        engine.submit_proposal(req)
    assert exc.value.status_code == 422
    assert "Refusing blind DB restart" in exc.value.message
    assert healthy_db.restarted_services == []


def test_scenario4_mysql_unhealthy_recovers_preserving_mysql_data(monkeypatch, test_config):
    down_db = FakeDockerManager(
        docker_available=True,
        db_running=False,
        db_health="unhealthy",
        db_reachable=False,
        mysql_data_present=True,
    )
    engine = RecoveryEngine(config=test_config, docker_manager=down_db, store=IncidentStore(test_config.db_path))

    monkeypatch.setattr(
        engine.verifier,
        "verify_http_health",
        lambda url=None, wait_seconds=None: VerificationCheckResult(
            name="http_health_check",
            passed=True,
            honest_assessment="HTTP GET http://localhost:8080/ returned 200.",
            observed_state={"status_code": 200},
        ),
    )

    req = RecoveryProposalRequest(
        scenario_type=ScenarioType.MYSQL_CONNECTION_FAILURE,
        error_signature="MYSQL_CONNECTION_FAILURE:db:3306",
        diagnosis="MySQL container exited; inspect and restart db preserving mysql_data.",
        capability="restart_database",
        target_service="db",
        evidence=TelemetryEvidence(db_error="Communications link failure"),
    )

    inc = engine.submit_proposal(req)
    prop_id = inc.active_proposal_id

    inc = engine.process_approval(
        ApprovalRequest(
            incident_id=inc.incident_id,
            proposal_id=prop_id,
            stage=ApprovalStage.SANDBOX,
            decision=ApprovalDecision.APPROVED,
            reviewer="yogesh",
        )
    )
    assert inc.state == IncidentState.AWAITING_PRODUCTION_APPROVAL
    assert inc.proposals[0].sandbox_result["production_volumes_untouched"] == ["mysql_data", "campus_uploads"]

    inc = engine.process_approval(
        ApprovalRequest(
            incident_id=inc.incident_id,
            proposal_id=prop_id,
            stage=ApprovalStage.PRODUCTION,
            decision=ApprovalDecision.APPROVED,
            reviewer="yogesh",
        )
    )
    assert inc.state == IncidentState.RECOVERED
    prod_restarts = [svc for svc, proj in down_db.restarted_services if proj is None]
    assert prod_restarts == ["db"]
    ver = inc.proposals[0].final_verification
    assert ver["overall_passed"] is True
    assert any(c["name"] == "mysql_data_volume_preserved" and c["passed"] is True for c in ver["checks"])


def test_scenario3_rejects_missing_duration(recovery_engine):
    req = RecoveryProposalRequest(
        scenario_type=ScenarioType.SUSTAINED_HIGH_CPU,
        error_signature="SUSTAINED_HIGH_CPU:app:>=90pct",
        diagnosis="CPU is currently high but duration was not measured.",
        capability="restart_app",
        target_service="app",
        evidence=TelemetryEvidence(cpu_percent=96.0),
    )
    with pytest.raises(RecoveryEngineError) as exc:
        recovery_engine.submit_proposal(req)
    assert exc.value.status_code == 422
    assert "Missing cpu_duration_seconds" in exc.value.message
