"""Read-only Docker observations used by the monitoring service (never executes recovery)."""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any, Optional

logger = logging.getLogger(__name__)


class DockerObserver:
    """Reads target container status, health, CPU stats and recent logs via Docker SDK."""

    def __init__(self, app_container: str, db_container: str, log_tail: int = 250,
                 enabled: bool = True, client: Any = None) -> None:
        self.app_container_name = app_container
        self.db_container_name = db_container
        self.log_tail = log_tail
        self.enabled = enabled
        self.client = client
        self.initialization_error: Optional[str] = None
        if enabled and client is None:
            try:
                import docker  # type: ignore
                self.client = docker.from_env()
                self.client.ping()
            except Exception as exc:  # Docker may not be available during local unit tests.
                self.initialization_error = str(exc)
                logger.warning("Docker observation unavailable: %s", exc)

    @staticmethod
    def _container_snapshot(container: Any) -> dict[str, Any]:
        container.reload()
        attrs = getattr(container, "attrs", {}) or {}
        state = attrs.get("State", {})
        health = state.get("Health", {})
        return {
            "name": getattr(container, "name", "unknown"),
            "status": getattr(container, "status", state.get("Status", "unknown")),
            "health": health.get("Status", "not_configured"),
            "exit_code": state.get("ExitCode"),
            "observed_at": datetime.now(timezone.utc).isoformat(),
        }

    @staticmethod
    def _cpu_percent(stats: dict[str, Any]) -> Optional[float]:
        try:
            cpu = stats["cpu_stats"]
            previous = stats["precpu_stats"]
            cpu_delta = cpu["cpu_usage"]["total_usage"] - previous["cpu_usage"]["total_usage"]
            system_delta = cpu["system_cpu_usage"] - previous["system_cpu_usage"]
            online = cpu.get("online_cpus") or len(cpu["cpu_usage"].get("percpu_usage", [])) or 1
            if cpu_delta < 0 or system_delta <= 0:
                return None
            return round((cpu_delta / system_delta) * online * 100.0, 2)
        except (KeyError, TypeError, ZeroDivisionError):
            return None

    def _get_container(self, name: str) -> Any:
        if not self.client:
            return None
        # Container name may be either the Compose service name or the actual container name.
        try:
            return self.client.containers.get(name)
        except Exception:
            try:
                matches = self.client.containers.list(all=True, filters={"label": [f"com.docker.compose.service={name}"]})
                return matches[0] if matches else None
            except Exception:
                return None

    def observe(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "docker_available": bool(self.client),
            "docker_error": self.initialization_error,
            "app": None,
            "db": None,
            "app_cpu_percent": None,
            "app_logs": [],
            "db_logs": [],
            "collected_at": datetime.now(timezone.utc).isoformat(),
        }
        if not self.enabled or not self.client:
            return result
        app = self._get_container(self.app_container_name)
        db = self._get_container(self.db_container_name)
        if app is not None:
            try:
                result["app"] = self._container_snapshot(app)
                stats = app.stats(stream=False)
                result["app_cpu_percent"] = self._cpu_percent(stats)
                memory = stats.get("memory_stats", {})
                memory_usage = memory.get("usage")
                memory_limit = memory.get("limit")
                result["app_memory_usage_bytes"] = memory_usage
                result["app_memory_limit_bytes"] = memory_limit
                result["app_memory_percent"] = round((memory_usage / memory_limit) * 100.0, 2) if memory_usage and memory_limit else None
                raw = app.logs(tail=self.log_tail, timestamps=True)
                result["app_logs"] = raw.decode("utf-8", errors="replace").splitlines()
            except Exception as exc:
                result["app_observation_error"] = str(exc)
        else:
            result["app_observation_error"] = f"App container not found: {self.app_container_name}"
        if db is not None:
            try:
                result["db"] = self._container_snapshot(db)
                raw = db.logs(tail=min(self.log_tail, 100), timestamps=True)
                result["db_logs"] = raw.decode("utf-8", errors="replace").splitlines()
            except Exception as exc:
                result["db_observation_error"] = str(exc)
        else:
            result["db_observation_error"] = f"DB container not found: {self.db_container_name}"
        return result


# Keep the classifier patterns narrow to the two agreed Campus PMS Java failures.
_PACKAGE_MARKERS = re.compile(r"package|getpackage|packageid|package_name", re.IGNORECASE)
_CGPA_MARKERS = re.compile(r"cgpa|min(?:imum)?[_ ]?cgpa|minimumcgpa", re.IGNORECASE)
_DB_MARKERS = re.compile(r"communications link failure|communicationsException|could not open jdbc|jdbcconnectionexception|connection refused|communications link failure|unable to acquire jdbc connection|cannot connect to mysql", re.IGNORECASE)


def classify_app_logs(lines: list[str]) -> dict[str, Any]:
    """Extract bounded evidence for only the two Java NPEs and MySQL connection failure."""
    text = "\n".join(lines[-250:])
    lower = text.lower()
    evidence: dict[str, Any] = {"logs": lines[-80:]}
    if "nullpointerexception" in lower and "studentjobcontroller.java" in lower and _PACKAGE_MARKERS.search(text):
        evidence["java_scenario"] = "java_npe_package"
        evidence["source_file"] = "StudentJobController.java"
        evidence["exception_type"] = "NullPointerException"
        return evidence
    if "nullpointerexception" in lower and "eligibilityservice.java" in lower and _CGPA_MARKERS.search(text):
        evidence["java_scenario"] = "java_npe_cgpa"
        evidence["source_file"] = "EligibilityService.java"
        evidence["exception_type"] = "NullPointerException"
        return evidence
    if _DB_MARKERS.search(text):
        evidence["database_error_detected"] = True
        evidence["exception_type"] = "DatabaseConnectionFailure"
    return evidence
