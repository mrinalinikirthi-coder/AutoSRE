from app.config import ThresholdSettings
from app.detection.failure_detector import FailureDetector
from app.alerts.alert_generator import AlertGenerator


def test_detect_package_null_pointer():
    detector = FailureDetector()
    obs = {"app_logs": ["java.lang.NullPointerException: Cannot invoke getPackage() because package is null", "at com.example.StudentJobController.create(StudentJobController.java:42)"]}
    found = detector.evaluate("Campus PMS", obs, now=0)
    assert len(found) == 1
    assert found[0].incident_type == "java_npe_package"
    assert found[0].evidence["source_file"] == "StudentJobController.java"


def test_detect_minimum_cgpa_null_pointer():
    detector = FailureDetector()
    obs = {"app_logs": ["java.lang.NullPointerException: getMinimumCgpa() returned null", "at com.example.EligibilityService.check(EligibilityService.java:31)"]}
    found = detector.evaluate("Campus PMS", obs, now=0)
    assert len(found) == 1
    assert found[0].incident_type == "java_npe_cgpa"


def test_cpu_requires_sustained_duration_and_resets_on_recovery():
    detector = FailureDetector(ThresholdSettings(cpu_critical_percent=90, cpu_sustained_seconds=20))
    assert detector.evaluate("Campus PMS", {"app_cpu_percent": 95, "app": {"name": "app"}}, now=0) == []
    assert detector.evaluate("Campus PMS", {"app_cpu_percent": 96, "app": {"name": "app"}}, now=10) == []
    assert detector.evaluate("Campus PMS", {"app_cpu_percent": 30, "app": {"name": "app"}}, now=15) == []
    assert detector.evaluate("Campus PMS", {"app_cpu_percent": 95, "app": {"name": "app"}}, now=20) == []
    found = detector.evaluate("Campus PMS", {"app_cpu_percent": 95, "app": {"name": "app", "status": "running"}}, now=40)
    assert len(found) == 1
    assert found[0].incident_type == "sustained_high_cpu"
    assert found[0].evidence["sustained_duration_seconds"] == 20


def test_cpu_missing_measurement_does_not_trigger():
    detector = FailureDetector(ThresholdSettings(cpu_critical_percent=90, cpu_sustained_seconds=5))
    assert detector.evaluate("Campus PMS", {"app_cpu_percent": None}, now=0) == []
    assert detector.evaluate("Campus PMS", {"app_cpu_percent": 95}, now=10) == []


def test_detect_mysql_unhealthy_container():
    detector = FailureDetector()
    obs = {"db": {"name": "db", "status": "running", "health": "unhealthy"}, "app_logs": []}
    found = detector.evaluate("Campus PMS", obs, now=0)
    assert len(found) == 1
    assert found[0].incident_type == "mysql_connection_failure"


def test_detect_mysql_connection_exception_in_app_logs():
    # With MySQL reported as running, a log-only failure is confirmed before it is reported.
    detector = FailureDetector(ThresholdSettings(db_confirm_seconds=15))
    obs = {"db": {"name": "db", "status": "running", "health": "healthy"},
           "app_logs": ["com.mysql.cj.jdbc.exceptions.CommunicationsException: Communications link failure"]}
    assert detector.evaluate("Campus PMS", obs, now=0) == []
    found = detector.evaluate("Campus PMS", obs, now=15)
    assert len(found) == 1
    assert found[0].incident_type == "mysql_connection_failure"


def test_mysql_stopping_is_reported_with_its_exited_state():
    # Observed live: the app logged the lost connection 2 s before Docker showed MySQL as exited.
    detector = FailureDetector(ThresholdSettings(db_confirm_seconds=15))
    frames = [f"	at org.apache.catalina.Frame{i}.invoke(Frame.java:{i}) ~[tomcat.jar!/:na]" for i in range(120)]
    logs = ["2026-12-05T15:20:10.787Z ERROR 1 --- [nio-8080-exec-3] o.h.engine.jdbc.spi.SqlExceptionHelper   : Communications link failure",
            "java.io.EOFException: Can not read response from server."] + frames
    stopping = {"db": {"name": "db", "status": "running", "health": "healthy"}, "app_logs": logs}
    assert detector.evaluate("Campus PMS", stopping, now=0) == []
    stopped = {"db": {"name": "db", "status": "exited", "health": "unhealthy", "exit_code": 0}, "app_logs": logs}
    found = detector.evaluate("Campus PMS", stopped, now=5)
    assert len(found) == 1
    assert found[0].evidence["database_container"]["status"] == "exited"
    # The excerpt names the failure instead of being 80 Tomcat frames.
    assert any("Communications link failure" in line for line in found[0].logs)
    assert not any(line.lstrip().startswith("at ") for line in found[0].logs)


def test_mysql_log_error_that_clears_is_not_reported():
    detector = FailureDetector(ThresholdSettings(db_confirm_seconds=15))
    running = {"name": "db", "status": "running", "health": "healthy"}
    err = {"db": running, "app_logs": ["Communications link failure"]}
    assert detector.evaluate("Campus PMS", err, now=0) == []
    assert detector.evaluate("Campus PMS", {"db": running, "app_logs": []}, now=10) == []
    assert detector.evaluate("Campus PMS", err, now=20) == []


def test_unrelated_http_or_resource_condition_is_not_a_fifth_incident():
    detector = FailureDetector()
    # No generic HTTP 500 / host CPU incident is generated by the four-scenario detector.
    found = detector.evaluate("Campus PMS", {"app_logs": [], "app_cpu_percent": 20}, now=0)
    assert found == []


def test_duplicate_incidents_are_suppressed_until_resolved():
    detector = FailureDetector()
    obs = {"app_logs": ["java.lang.NullPointerException: getPackage()", "StudentJobController.java"]}
    assert len(detector.evaluate("Campus PMS", obs, now=0)) == 1
    assert detector.evaluate("Campus PMS", obs, now=1) == []
    assert detector.evaluate("Campus PMS", {"app_logs": []}, now=2) == []
    assert len(detector.evaluate("Campus PMS", obs, now=3)) == 1


def test_alert_uses_monitoring_to_ai_json_contract():
    detector = FailureDetector()
    obs = {"app_logs": ["java.lang.NullPointerException: getPackage()", "StudentJobController.java"]}
    failure = detector.evaluate("Campus PMS", obs, now=0)[0]
    payload = AlertGenerator().create_alert(failure).model_dump()
    assert set(payload) == {"incident_id", "application", "incident_type", "severity", "timestamp", "evidence", "logs", "source"}
    assert payload["incident_type"] == "java_npe_package"
    assert payload["source"] == "monitoring_engine"


def _spring_trace(npe: str, app_frame: str) -> list[str]:
    # Shaped like a real Campus PMS trace: exception and app frame at the top, ~100 framework frames below.
    return (["2026-12-02T13:19:23Z ERROR 1 --- [Campus-PMS] [nio-8080-exec-3] o.a.c.c.C.[.[.[/].[dispatcherServlet] : "
             f"Servlet.service() threw exception [Request processing failed: {npe}] with root cause", "", npe,
             f"\tat {app_frame} ~[!/:0.0.1-SNAPSHOT]"]
            + [f"\tat org.apache.catalina.core.Frame{i}.invoke(Frame{i}.java:{i})" for i in range(105)])


def test_long_trace_keeps_exception_and_failing_frame():
    npe = ('java.lang.NullPointerException: Cannot invoke "java.lang.Double.doubleValue()" because the return '
           'value of "com.placement.model.Job.getPackageLpa()" is null')
    frame = "com.placement.controller.StudentJobController.browseJobs(StudentJobController.java:100)"
    noise = [f"2026-12-02T13:19:00Z INFO request {i}" for i in range(30)]
    found = FailureDetector().evaluate("Campus PMS", {"app_logs": noise + _spring_trace(npe, frame)}, now=0)
    logs = found[0].logs
    assert len(logs) <= 80
    assert any(npe in line for line in logs)
    assert any("StudentJobController.java:100" in line for line in logs)
    assert "ERROR" in logs[0]
