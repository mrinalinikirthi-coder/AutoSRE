"""FastAPI Monitoring API and Prometheus metrics endpoint for the AutoSRE Monitoring Engine."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST

from app.config import Settings, configure_logging, get_settings
from app.monitoring.monitor import MonitoringEngine

logger = logging.getLogger(__name__)


def _wants_prometheus_format(accept_header: str) -> bool:
    """Return True when the HTTP client explicitly requests Prometheus/OpenMetrics text."""
    lower = accept_header.lower()
    if "application/json" in lower:
        return False
    return "application/openmetrics-text" in lower or "text/plain" in lower


def create_app(settings: Optional[Settings] = None) -> FastAPI:
    """Application factory for the AutoSRE Monitoring Engine API."""
    resolved_settings = settings or get_settings()
    configure_logging(resolved_settings.log_level)

    engine = MonitoringEngine(settings=resolved_settings)

    @asynccontextmanager
    async def lifespan(fastapi_app: FastAPI):
        fastapi_app.state.engine = engine
        logger.info(
            "AutoSRE Monitoring Engine initialized for application=%s",
            resolved_settings.application_name,
        )
        if resolved_settings.auto_start_monitoring:
            engine.start()
        try:
            yield
        finally:
            engine.stop()
            logger.info("AutoSRE Monitoring Engine shut down.")

    fastapi_app = FastAPI(
        title="AutoSRE Monitoring Engine",
        description=(
            "Continuous system and application monitoring engine with threshold-based "
            "failure detection, structured alert delivery, and Prometheus metrics."
        ),
        version="1.0.0",
        lifespan=lifespan,
    )
    fastapi_app.state.engine = engine

    @fastapi_app.get("/health", tags=["Health"])
    def get_health() -> dict:
        """Return the operational health of the Monitoring Engine service."""
        status = engine.get_status()
        return {
            "status": "healthy",
            "service": "autosre-monitoring-engine",
            "monitoring_running": status.is_running,
            "application_name": status.application_name,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    @fastapi_app.get("/metrics", tags=["Metrics"])
    def get_metrics(request: Request) -> Response:
        """Return current system metrics as JSON, or Prometheus format when requested."""
        accept = request.headers.get("accept", "")
        if _wants_prometheus_format(accept):
            payload = engine.export_prometheus_metrics()
            return Response(content=payload, media_type=CONTENT_TYPE_LATEST)

        try:
            current = engine.get_current_metrics()
            return JSONResponse(content=current)
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @fastapi_app.get("/metrics/prometheus", tags=["Metrics"])
    def get_prometheus_metrics() -> Response:
        """Expose system, application health, and alert metrics in Prometheus format."""
        payload = engine.export_prometheus_metrics()
        return Response(content=payload, media_type=CONTENT_TYPE_LATEST)

    @fastapi_app.get("/monitoring/status", tags=["Monitoring"])
    def get_monitoring_status() -> dict:
        """Return the current status of the monitoring engine and active incidents."""
        return engine.get_status().model_dump()

    @fastapi_app.post("/monitoring/start", tags=["Monitoring"])
    def start_monitoring() -> dict:
        """Start the background monitoring loop."""
        started = engine.start()
        return {
            "status": "started" if started else "already_running",
            "monitoring": engine.get_status().model_dump(),
        }

    @fastapi_app.post("/monitoring/stop", tags=["Monitoring"])
    def stop_monitoring() -> dict:
        """Stop the background monitoring loop."""
        stopped = engine.stop()
        return {
            "status": "stopped" if stopped else "not_running",
            "monitoring": engine.get_status().model_dump(),
        }

    return fastapi_app


app = create_app()
