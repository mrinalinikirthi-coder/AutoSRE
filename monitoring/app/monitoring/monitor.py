"""Orchestrates target-app observation, four-scenario detection and incident delivery."""
from __future__ import annotations
import logging
import threading
from collections import deque
from datetime import datetime, timezone
from typing import Deque, Optional
from prometheus_client import CollectorRegistry, Counter, Gauge, generate_latest
from pydantic import BaseModel, Field
from app.alerts.alert_generator import AlertGenerator, IncidentPayload
from app.collectors.application_health import ApplicationHealthChecker, ApplicationHealthResult
from app.collectors.docker_observer import DockerObserver
from app.collectors.system_metrics import SystemMetrics, SystemMetricsCollector
from app.config import Settings
from app.detection.failure_detector import DetectedFailure, FailureDetector

logger = logging.getLogger(__name__)

class MonitoringCycleResult(BaseModel):
    timestamp: str
    system_metrics: Optional[SystemMetrics] = None
    application_health: Optional[ApplicationHealthResult] = None
    docker_observation: dict = Field(default_factory=dict)
    new_failures: list[DetectedFailure] = Field(default_factory=list)
    alerts_generated: list[IncidentPayload] = Field(default_factory=list)

class MonitoringStatus(BaseModel):
    is_running: bool
    application_name: str
    target_health_url: Optional[str] = None
    backend_alert_url_configured: bool
    monitoring_interval_seconds: float
    cycles_completed: int
    started_at: Optional[str] = None
    last_check_at: Optional[str] = None
    last_error: Optional[str] = None
    active_incidents: list[DetectedFailure] = Field(default_factory=list)
    recent_alerts_count: int = 0
    docker_available: bool = False

class MonitoringEngine:
    def __init__(self, settings: Settings, system_collector=None, health_checker=None,
                 failure_detector=None, alert_generator=None, docker_observer=None,
                 registry: Optional[CollectorRegistry] = None) -> None:
        self.settings = settings
        self.system_collector = system_collector or SystemMetricsCollector(cpu_interval=settings.cpu_sample_interval_seconds)
        self.health_checker = health_checker or ApplicationHealthChecker(settings.application_name, settings.target_health_url, settings.health_check_timeout_seconds)
        self.docker_observer = docker_observer or DockerObserver(
            settings.docker_app_container, settings.docker_db_container,
            settings.docker_log_tail, settings.docker_enabled)
        self.failure_detector = failure_detector or FailureDetector(settings.thresholds)
        self.alert_generator = alert_generator or AlertGenerator(settings.backend_alert_url, settings.backend_request_timeout_seconds)
        self.registry = registry or CollectorRegistry()
        self.cpu_gauge = Gauge("autosre_target_app_container_cpu_percent", "Campus PMS app container CPU", registry=self.registry)
        self.memory_gauge = Gauge("autosre_monitoring_host_memory_percent", "Memory visible to monitoring process", registry=self.registry)
        self.target_app_memory_gauge = Gauge("autosre_target_app_container_memory_percent", "Campus PMS app container memory percentage", registry=self.registry)
        self.db_up_gauge = Gauge("autosre_target_mysql_container_up", "Campus PMS MySQL container running", registry=self.registry)
        self.incident_counter = Counter("autosre_incidents_detected_total", "Incidents detected by scenario", ["incident_type"], registry=self.registry)
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._is_running = False
        self._started_at = None
        self._last_check_at = None
        self._last_error = None
        self._cycles_completed = 0
        self._last_system_metrics = None
        self._last_app_health = None
        self._last_docker_observation: dict = {}
        self._recent_alerts: Deque[IncidentPayload] = deque(maxlen=50)

    def run_once(self) -> MonitoringCycleResult:
        now = datetime.now(timezone.utc).isoformat()
        errors = []
        system = health = None
        try:
            system = self.system_collector.collect()
        except Exception as exc:
            errors.append(f"monitoring host metrics: {exc}")
        try:
            health = self.health_checker.check()
        except Exception as exc:
            errors.append(f"application health: {exc}")
        try:
            docker_obs = self.docker_observer.observe()
        except Exception as exc:
            docker_obs = {"docker_available": False, "docker_error": str(exc), "app_logs": [], "db_logs": []}
            errors.append(f"Docker observation: {exc}")

        cpu = docker_obs.get("app_cpu_percent")
        if isinstance(cpu, (int, float)):
            self.cpu_gauge.set(float(cpu))
        app_memory = docker_obs.get("app_memory_percent")
        if isinstance(app_memory, (int, float)):
            self.target_app_memory_gauge.set(float(app_memory))
        if system is not None:
            self.memory_gauge.set(system.memory_usage)
        db = docker_obs.get("db") or {}
        self.db_up_gauge.set(1 if db.get("status") == "running" and db.get("health") != "unhealthy" else 0)

        failures = self.failure_detector.evaluate(self.settings.application_name, docker_obs, health)
        deliveries = self.alert_generator.process_failures(failures, system)
        alerts = []
        for payload, _delivered in deliveries:
            alerts.append(payload)
            self.incident_counter.labels(incident_type=payload.incident_type).inc()
        with self._lock:
            self._last_check_at = now
            self._cycles_completed += 1
            self._last_error = "; ".join(errors) or None
            self._last_system_metrics = system
            self._last_app_health = health
            self._last_docker_observation = docker_obs
            self._recent_alerts.extend(alerts)
        return MonitoringCycleResult(timestamp=now, system_metrics=system,
            application_health=health, docker_observation=docker_obs,
            new_failures=failures, alerts_generated=alerts)

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.run_once()
            except Exception as exc:
                logger.exception("Monitoring cycle failed: %s", exc)
                with self._lock:
                    self._last_error = str(exc)
            self._stop_event.wait(self.settings.monitoring_interval_seconds)

    def start(self) -> bool:
        with self._lock:
            if self._is_running:
                return False
            self._stop_event.clear()
            self._is_running = True
            self._started_at = datetime.now(timezone.utc).isoformat()
            self._thread = threading.Thread(target=self._loop, name="autosre-monitoring-loop", daemon=True)
            self._thread.start()
            return True

    def stop(self, timeout: float = 5.0) -> bool:
        with self._lock:
            if not self._is_running:
                return False
            self._stop_event.set()
            self._is_running = False
            thread = self._thread
            self._thread = None
        if thread and thread.is_alive():
            thread.join(timeout=timeout)
        return True

    def get_status(self) -> MonitoringStatus:
        with self._lock:
            return MonitoringStatus(is_running=self._is_running,
                application_name=self.settings.application_name,
                target_health_url=self.settings.target_health_url,
                backend_alert_url_configured=bool(self.alert_generator.backend_alert_url),
                monitoring_interval_seconds=self.settings.monitoring_interval_seconds,
                cycles_completed=self._cycles_completed, started_at=self._started_at,
                last_check_at=self._last_check_at, last_error=self._last_error,
                active_incidents=list(self.failure_detector.active_incidents.values()),
                recent_alerts_count=len(self._recent_alerts),
                docker_available=bool(getattr(self.docker_observer, "client", None)))

    def get_current_metrics(self) -> dict:
        with self._lock:
            return {"monitoring_host_metrics": self._last_system_metrics.model_dump() if self._last_system_metrics else None,
                    "application_health": self._last_app_health.model_dump() if self._last_app_health else None,
                    "docker_observation": self._last_docker_observation}

    def export_prometheus_metrics(self) -> bytes:
        return generate_latest(self.registry)
