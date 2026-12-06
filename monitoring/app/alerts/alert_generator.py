"""Emit the agreed Monitoring -> AI incident JSON contract."""
from __future__ import annotations
import logging
from datetime import datetime, timezone
from typing import Optional
import requests
from pydantic import BaseModel, Field
from app.collectors.system_metrics import SystemMetrics
from app.detection.failure_detector import DetectedFailure

logger = logging.getLogger(__name__)

class IncidentPayload(BaseModel):
    incident_id: str
    application: str
    incident_type: str
    severity: str
    timestamp: str
    evidence: dict = Field(default_factory=dict)
    logs: list[str] = Field(default_factory=list)
    source: str = "monitoring_engine"

class AlertGenerator:
    def __init__(self, backend_alert_url: Optional[str] = None, timeout_seconds: float = 5.0) -> None:
        self.backend_alert_url = (backend_alert_url or "").strip() or None
        self.timeout_seconds = timeout_seconds

    def create_alert(self, failure: DetectedFailure, system_metrics: Optional[SystemMetrics] = None) -> IncidentPayload:
        evidence = dict(failure.evidence)
        if system_metrics is not None:
            # Clearly label these as monitoring-container/host metrics, not app-container metrics.
            evidence["monitoring_host_metrics"] = system_metrics.model_dump()
        return IncidentPayload(
            incident_id=failure.incident_id,
            application=failure.application,
            incident_type=failure.incident_type,
            severity=failure.severity,
            timestamp=failure.timestamp or datetime.now(timezone.utc).isoformat(),
            evidence=evidence,
            logs=failure.logs,
            source="monitoring_engine",
        )

    def send_alert(self, alert: IncidentPayload) -> bool:
        if not self.backend_alert_url:
            logger.warning("AI_ENGINE_INCIDENT_URL not configured; incident retained locally only: %s", alert.incident_id)
            return False
        try:
            response = requests.post(self.backend_alert_url, json=alert.model_dump(), timeout=self.timeout_seconds)
            response.raise_for_status()
            logger.info("Incident %s delivered to AI engine (%s)", alert.incident_id, response.status_code)
            return True
        except requests.RequestException as exc:
            logger.error("Incident delivery failed for %s: %s", alert.incident_id, exc)
            return False

    def process_failures(self, failures: list[DetectedFailure], system_metrics: Optional[SystemMetrics] = None) -> list[tuple[IncidentPayload, bool]]:
        results = []
        for failure in failures:
            payload = self.create_alert(failure, system_metrics)
            results.append((payload, self.send_alert(payload)))
        return results
