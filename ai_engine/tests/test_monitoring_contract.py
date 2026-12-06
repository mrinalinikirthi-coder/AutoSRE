"""Payloads in the Monitoring Engine's exact format (monitoring/app/alerts/alert_generator.py).

Logs are the real Campus PMS logs in data/real_logs, cut to at most 80 lines starting
at the exception, the way Monitoring's FailureDetector sends them.
"""

import pytest
from conftest import ROOT

from autosre_ai.analyzer import Analyzer
from autosre_ai.backends import RuleBackend
from autosre_ai.schemas import IncidentReport

REAL = ROOT / "data" / "real_logs"


def monitoring_payload(incident_type: str, evidence: dict, logs: list[str]) -> dict:
    return {"incident_id": f"mon-{incident_type}", "application": "Campus PMS",
            "incident_type": incident_type, "severity": "critical",
            "timestamp": "2026-12-04T12:00:00+00:00", "evidence": evidence,
            "logs": logs, "source": "monitoring_engine"}


def real_log(name: str) -> list[str]:
    return (REAL / name).read_text(encoding="utf-8", errors="ignore").splitlines()[:80]  # each log starts at its exception


def analyze(settings, payload: dict):
    return Analyzer(settings, RuleBackend()).analyze(IncidentReport.model_validate(payload))


NPE_EVIDENCE = {"exception_type": "NullPointerException"}


@pytest.mark.parametrize("monitoring_type, log, expected", [
    ("java_npe_package", "npe_package_job_filter.log", "NPE_PACKAGE_JOB_FILTER"),
    ("java_npe_cgpa", "npe_min_cgpa_job_details.log", "NPE_MIN_CGPA_ELIGIBILITY"),
    ("java_npe_cgpa", "npe_min_cgpa_job_list.log", "NPE_MIN_CGPA_ELIGIBILITY"),
])
def test_java_npe_from_monitoring(settings, monitoring_type, log, expected):
    p = analyze(settings, monitoring_payload(monitoring_type, NPE_EVIDENCE, real_log(log)))
    assert p.incident_type == expected
    assert p.decision.value == "PROPOSE_RECOVERY"
    assert p.proposed_action.action.value == "apply_known_code_patch"


def test_mysql_stopped_from_monitoring(settings):
    ev = {"database_service": "db",
          "database_container": {"name": "db", "status": "exited", "health": "not_configured"},
          "application_database_error_detected": True}
    p = analyze(settings, monitoring_payload("mysql_connection_failure", ev, real_log("db_container_stopped.log")))
    assert p.incident_type == "DB_CONNECTION_FAILURE"
    assert p.proposed_action.action.value == "restart_database"


def test_mysql_healthy_container_is_not_restarted(settings):
    ev = {"database_service": "db",
          "database_container": {"name": "db", "status": "running", "health": "healthy"},
          "application_database_error_detected": True}
    p = analyze(settings, monitoring_payload("mysql_connection_failure", ev, real_log("db_container_stopped.log")))
    assert p.decision.value == "ESCALATE_TO_HUMAN"


def cpu_evidence(cpu: float, seconds: float, threshold: float = 90.0) -> dict:
    return {"container": "app", "cpu_usage_percent": cpu, "threshold_percent": threshold,
            "sustained_duration_seconds": seconds, "container_status": "running",
            "app_memory_usage_percent": 54.2}


def test_sustained_cpu_from_monitoring(settings):
    p = analyze(settings, monitoring_payload("sustained_high_cpu", cpu_evidence(96.5, 120.0), []))
    assert p.incident_type == "HIGH_CPU_SUSTAINED"
    assert p.proposed_action.action.value == "restart_app"


def test_cpu_measured_with_a_looser_threshold_is_not_trusted(settings):
    p = analyze(settings, monitoring_payload("sustained_high_cpu", cpu_evidence(85.0, 300.0, threshold=80.0), []))
    assert p.proposed_action is None


def test_monitoring_fields_are_mapped(settings):
    r = IncidentReport.model_validate(monitoring_payload(
        "mysql_connection_failure",
        {"database_container": {"name": "db", "status": "exited", "health": "not_configured"}}, []))
    assert r.failure_type == "DB_CONNECTION_FAILURE"
    assert r.db_container.status == "exited" and r.db_container.health == "none"
    assert r.detected_at.year == 2026


def test_own_format_fields_win_over_evidence(settings):
    payload = monitoring_payload("sustained_high_cpu", cpu_evidence(96.5, 120.0), [])
    payload["metrics"] = {"cpu_percent": 10.0}
    assert IncidentReport.model_validate(payload).metrics.cpu_percent == 10.0


@pytest.mark.parametrize("log, expected", [
    ("npe_package_job_filter.log", "NPE_PACKAGE_JOB_FILTER"),
    ("npe_min_cgpa_job_list.log", "NPE_MIN_CGPA_ELIGIBILITY"),
])
def test_docker_timestamped_logs(settings, log, expected):
    # Monitoring reads `docker logs --timestamps`: every line starts with a 9-digit-fraction timestamp.
    logs = [f"2026-12-05T14:00:00.123456789Z {line}" for line in real_log(log)]
    p = analyze(settings, monitoring_payload("java_npe_package", NPE_EVIDENCE, logs))
    assert p.incident_type == expected


def test_spring_timestamps_are_kept():
    line = "2026-12-02T13:19:23.641Z ERROR 1 --- [Campus-PMS] boom"
    assert IncidentReport(incident_id="x", logs=[line]).logs == line


def test_db_stopped_before_any_app_error(settings):
    # Live case: Monitoring reports the stopped container within seconds, before the app
    # has logged any JDBC error; the logs are MySQL's own shutdown lines.
    ev = {"database_service": "db",
          "database_container": {"name": "campus-pms-java-project-db-1", "status": "exited",
                                 "health": "unhealthy", "exit_code": 0},
          "application_database_error_detected": False}
    logs = ["2026-12-05T14:17:36.983034411Z 2026-12-05T14:17:36.982747Z 0 [System] [MY-013172] [Server] "
            "Received SHUTDOWN from user <via user signal>. Shutting down mysqld (Version: 8.0.46).",
            "2026-12-05T14:17:39.901059190Z 2026-12-05T14:17:39.900804Z 0 [System] [MY-010910] [Server] "
            "/usr/sbin/mysqld: Shutdown complete (mysqld 8.0.46)  MySQL Community Server - GPL."]
    p = analyze(settings, monitoring_payload("mysql_connection_failure", ev, logs))
    assert p.incident_type == "DB_CONNECTION_FAILURE"
    assert p.proposed_action.action.value == "restart_database"
    assert "Communications link failure" not in p.explanation


def test_running_db_without_errors_is_not_restarted(settings):
    ev = {"database_container": {"name": "db", "status": "running", "health": "healthy"}}
    p = analyze(settings, monitoring_payload("mysql_connection_failure", ev, []))
    assert p.proposed_action is None
