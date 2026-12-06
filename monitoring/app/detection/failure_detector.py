"""Detect exactly the four AutoSRE hackathon scenarios with evidence and deduplication."""
from __future__ import annotations
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Optional
from pydantic import BaseModel, Field
from app.collectors.application_health import ApplicationHealthResult
from app.collectors.system_metrics import SystemMetrics
from app.config import ThresholdSettings

ALLOWED_SCENARIOS = {
    "java_npe_package", "java_npe_cgpa", "sustained_high_cpu", "mysql_connection_failure"
}

class DetectedFailure(BaseModel):
    incident_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    application: str
    incident_type: str
    severity: str = "critical"
    timestamp: str
    summary: str
    evidence: dict[str, Any] = Field(default_factory=dict)
    logs: list[str] = Field(default_factory=list)
    source: str = "monitoring_engine"

MAX_INCIDENT_LOG_LINES = 80


def _trace_window(lines: list[str], source_file: str, limit: int = MAX_INCIDENT_LOG_LINES) -> list[str]:
    """Up to `limit` lines starting at the NullPointerException whose trace mentions `source_file`.

    A Spring stack trace is ~110 lines with the exception and the failing
    application frame at the top, so the last `limit` lines would drop them.
    """
    source_file = source_file.lower()
    frame = next((i for i in range(len(lines) - 1, -1, -1) if source_file in lines[i].lower()), None)
    if frame is None:
        return lines[-limit:]
    start = next((i for i in range(frame, -1, -1) if "nullpointerexception" in lines[i].lower()), frame)
    # Keep the logger's ERROR header line, if it is just above the exception.
    start = next((i for i in range(start - 1, max(-1, start - 4), -1) if " ERROR " in lines[i]), start)
    return lines[start:start + limit]


DB_ERROR_TOKENS = ("communications link failure", "communicationsexception", "jdbcconnectionexception",
                   "connection refused", "unable to acquire jdbc connection", "cannot connect to mysql")
# Also kept in a database incident's log excerpt: the lines that name the cause.
_DB_CAUSE_TOKENS = DB_ERROR_TOKENS + ("unknownhostexception", "connection is not available", "access denied for user",
                                      "unknown database", "sockettimeoutexception", "eofexception")


def _db_error_lines(lines: list[str], limit: int = MAX_INCIDENT_LOG_LINES) -> list[str]:
    """The database error and 'Caused by' lines, without the stack frames.

    A JDBC failure logs ~100 frames per request, so the last `limit` lines would
    hold only frames and not say what failed.
    """
    keep = [line for line in lines
            if line.lstrip().startswith("Caused by:") or any(t in line.lower() for t in _DB_CAUSE_TOKENS)]
    return keep[-limit:]


class FailureDetector:
    def __init__(self, thresholds: Optional[ThresholdSettings] = None) -> None:
        self.thresholds = thresholds or ThresholdSettings()
        self._active: dict[str, DetectedFailure] = {}
        self._cpu_high_since: Optional[float] = None
        self._db_log_error_since: Optional[float] = None

    @property
    def active_incidents(self) -> dict[str, DetectedFailure]:
        return dict(self._active)

    def reset(self) -> None:
        self._active.clear()
        self._cpu_high_since = None
        self._db_log_error_since = None

    def evaluate(self, application_name: str, docker_observation: Optional[dict[str, Any]] = None,
                 app_health: Optional[ApplicationHealthResult] = None,
                 now: Optional[float] = None) -> list[DetectedFailure]:
        now = time.monotonic() if now is None else now
        observation = docker_observation or {}
        logs = observation.get("app_logs") or []
        log_text = "\n".join(logs).lower()
        candidates: dict[str, DetectedFailure] = {}

        def add(kind: str, summary: str, evidence: dict[str, Any], relevant_logs: list[str] | None = None) -> None:
            if kind not in ALLOWED_SCENARIOS:
                return
            candidates[kind] = DetectedFailure(
                application=application_name, incident_type=kind, summary=summary,
                timestamp=datetime.now(timezone.utc).isoformat(),
                evidence=evidence, logs=(relevant_logs or [])[-MAX_INCIDENT_LOG_LINES:]
            )

        # Java failure 1: require NPE + exact source file + package-related marker.
        if "nullpointerexception" in log_text and "studentjobcontroller.java" in log_text and any(x in log_text for x in ("package", "getpackage", "packageid")):
            add("java_npe_package", "NullPointerException associated with package handling in StudentJobController.java.",
                {"source_file": "StudentJobController.java", "exception_type": "NullPointerException"}, _trace_window(logs, "StudentJobController.java"))
        # Java failure 2: require NPE + exact source file + CGPA-related marker.
        if "nullpointerexception" in log_text and "eligibilityservice.java" in log_text and any(x in log_text for x in ("cgpa", "minimumcgpa", "min_cgpa")):
            add("java_npe_cgpa", "NullPointerException associated with minimum CGPA handling in EligibilityService.java.",
                {"source_file": "EligibilityService.java", "exception_type": "NullPointerException"}, _trace_window(logs, "EligibilityService.java"))

        # CPU is measured on the Campus PMS app container, never on this monitoring container.
        cpu = observation.get("app_cpu_percent")
        if isinstance(cpu, (int, float)) and cpu >= self.thresholds.cpu_critical_percent:
            if self._cpu_high_since is None:
                self._cpu_high_since = now
            duration = max(0.0, now - self._cpu_high_since)
            if duration >= self.thresholds.cpu_sustained_seconds:
                app = observation.get("app") or {}
                add("sustained_high_cpu", f"Campus PMS app container CPU remained above threshold for {duration:.1f}s.",
                    {"container": app.get("name", "app"), "cpu_usage_percent": float(cpu),
                     "threshold_percent": self.thresholds.cpu_critical_percent,
                     "sustained_duration_seconds": round(duration, 2),
                     "container_status": app.get("status", "unknown"),
                     "app_memory_usage_percent": observation.get("app_memory_percent")}, [])
        else:
            self._cpu_high_since = None

        db = observation.get("db") or {}
        db_unhealthy = db and (db.get("status") in {"exited", "dead", "created"} or db.get("health") == "unhealthy")
        db_error = bool(observation.get("db_observation_error")) and "not found" in str(observation.get("db_observation_error")).lower()
        app_db_error = any(token in log_text for token in DB_ERROR_TOKENS)
        # MySQL needs a few seconds to stop: the app logs the lost connection while Docker
        # still reports the container as running. Report a log-only failure once it has
        # lasted db_confirm_seconds, so the incident carries the container's real state.
        if app_db_error:
            if self._db_log_error_since is None:
                self._db_log_error_since = now
        else:
            self._db_log_error_since = None
        app_db_confirmed = app_db_error and now - self._db_log_error_since >= self.thresholds.db_confirm_seconds
        if db_unhealthy or db_error or app_db_confirmed:
            evidence = {"database_service": "db", "database_container": db,
                        "database_container_observation_error": observation.get("db_observation_error"),
                        "application_database_error_detected": app_db_error}
            add("mysql_connection_failure", "MySQL container is unhealthy/unavailable or Campus PMS logs show a database connection failure.", evidence,
                observation.get("db_logs", []) + (_db_error_lines(logs) if app_db_error else []))

        # A configured health endpoint is useful evidence, but generic HTTP 500/unavailability
        # is deliberately not promoted to a fifth incident category.
        if app_health is not None and not app_health.is_available:
            for failure in candidates.values():
                failure.evidence.setdefault("application_health", app_health.model_dump())

        # Clear recovered incidents and emit only newly active ones.
        for key in list(self._active):
            if key not in candidates:
                self._active.pop(key, None)
        emitted = []
        for key, failure in candidates.items():
            if key not in self._active:
                self._active[key] = failure
                emitted.append(failure)
        return emitted
