"""Environment-driven settings for the AutoSRE hackathon monitoring engine."""
from __future__ import annotations

import logging
import os
from functools import lru_cache
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from pydantic import BaseModel, Field

load_dotenv()


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        logging.getLogger(__name__).warning("Invalid %s; using %s", name, default)
        return default


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        logging.getLogger(__name__).warning("Invalid %s; using %s", name, default)
        return default


def _bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    return default if value is None else value.strip().lower() in {"1", "true", "yes", "on"}


class ThresholdSettings(BaseModel):
    cpu_critical_percent: float = Field(default=90.0, ge=0, le=100)
    cpu_sustained_seconds: float = Field(default=120.0, gt=0)
    # A database error in the app logs while Docker still reports MySQL as running is
    # confirmed for this long before it is reported (MySQL takes a few seconds to stop).
    db_confirm_seconds: float = Field(default=15.0, ge=0)


class Settings(BaseModel):
    application_name: str = "Campus PMS"
    target_health_url: Optional[str] = "http://host.docker.internal:8080/"
    health_check_timeout_seconds: float = Field(default=5.0, gt=0)
    monitoring_interval_seconds: float = Field(default=10.0, gt=0)
    cpu_sample_interval_seconds: float = Field(default=0.1, ge=0)
    backend_alert_url: Optional[str] = None
    backend_request_timeout_seconds: float = Field(default=5.0, gt=0)
    auto_start_monitoring: bool = False
    log_level: str = "INFO"
    docker_app_container: str = "app"
    docker_db_container: str = "db"
    docker_app_container_id: Optional[str] = None
    docker_db_container_id: Optional[str] = None
    docker_log_tail: int = Field(default=250, ge=20, le=5000)
    docker_enabled: bool = True
    thresholds: ThresholdSettings = Field(default_factory=ThresholdSettings)

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            application_name=os.getenv("TARGET_APP_NAME", "Campus PMS"),
            target_health_url=os.getenv("TARGET_HEALTH_URL", "http://host.docker.internal:8080/") or None,
            health_check_timeout_seconds=_float("HEALTH_CHECK_TIMEOUT_SECONDS", 5),
            monitoring_interval_seconds=_float("MONITORING_INTERVAL_SECONDS", 10),
            cpu_sample_interval_seconds=_float("CPU_SAMPLE_INTERVAL_SECONDS", 0.1),
            backend_alert_url=os.getenv("AI_ENGINE_INCIDENT_URL", "").strip() or None,
            backend_request_timeout_seconds=_float("BACKEND_REQUEST_TIMEOUT_SECONDS", 5),
            auto_start_monitoring=_bool("AUTO_START_MONITORING", False),
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
            docker_app_container=os.getenv("DOCKER_APP_CONTAINER", "app"),
            docker_db_container=os.getenv("DOCKER_DB_CONTAINER", "db"),
            docker_app_container_id=os.getenv("DOCKER_APP_CONTAINER_ID") or None,
            docker_db_container_id=os.getenv("DOCKER_DB_CONTAINER_ID") or None,
            docker_log_tail=_int("DOCKER_LOG_TAIL", 250),
            docker_enabled=_bool("DOCKER_ENABLED", True),
            thresholds=ThresholdSettings(
                cpu_critical_percent=_float("CPU_CRITICAL_THRESHOLD", 90),
                cpu_sustained_seconds=_float("CPU_SUSTAINED_SECONDS", 120),
                db_confirm_seconds=_float("DB_CONFIRM_SECONDS", 15),
            ),
        )


def configure_logging(level: str = "INFO") -> None:
    logging.basicConfig(level=getattr(logging, level.upper(), logging.INFO),
                        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings.from_env()
