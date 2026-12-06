"""Application HTTP health checker using requests."""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Iterable, List, Optional

import requests
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


class ApplicationHealthResult(BaseModel):
    """Result of probing a target application's health endpoint."""

    application_name: str
    url: str
    is_available: bool = Field(
        description="True when the application responded over HTTP; False on connection/timeout failures."
    )
    is_healthy: bool = Field(
        description="True when available and HTTP status is 2xx/3xx."
    )
    status_code: Optional[int] = None
    response_time_seconds: Optional[float] = None
    error_details: Optional[str] = None
    checked_at: str


class ApplicationHealthChecker:
    """Checks target application availability, status codes, and response latency."""

    def __init__(
        self,
        application_name: str,
        health_url: Optional[str] = None,
        timeout_seconds: float = 5.0,
    ) -> None:
        self.application_name = application_name
        self.health_url = health_url
        self.timeout_seconds = timeout_seconds

    def check(self, url: Optional[str] = None) -> Optional[ApplicationHealthResult]:
        """Probe the configured or specified health-check URL.

        Returns None when no health-check URL is configured.
        """
        target_url = (url or self.health_url or "").strip()
        if not target_url:
            logger.debug("No health-check URL configured; skipping application check.")
            return None

        checked_at = datetime.now(timezone.utc).isoformat()
        start = time.perf_counter()

        try:
            response = requests.get(target_url, timeout=self.timeout_seconds)
            elapsed = round(time.perf_counter() - start, 4)
            is_healthy = 200 <= response.status_code < 400
            error_details = (
                None
                if is_healthy
                else f"Unexpected HTTP status code {response.status_code} from {target_url}"
            )

            result = ApplicationHealthResult(
                application_name=self.application_name,
                url=target_url,
                is_available=True,
                is_healthy=is_healthy,
                status_code=response.status_code,
                response_time_seconds=elapsed,
                error_details=error_details,
                checked_at=checked_at,
            )
            logger.debug(
                "Health check %s -> status=%s latency=%.4fs",
                target_url,
                response.status_code,
                elapsed,
            )
            return result

        except requests.exceptions.Timeout as exc:
            elapsed = round(time.perf_counter() - start, 4)
            error_msg = f"Request timed out after {self.timeout_seconds}s: {exc}"
            logger.warning("Application health timeout for %s: %s", target_url, error_msg)
            return ApplicationHealthResult(
                application_name=self.application_name,
                url=target_url,
                is_available=False,
                is_healthy=False,
                status_code=None,
                response_time_seconds=elapsed,
                error_details=error_msg,
                checked_at=checked_at,
            )

        except requests.exceptions.ConnectionError as exc:
            elapsed = round(time.perf_counter() - start, 4)
            error_msg = f"Connection failed to {target_url}: {exc}"
            logger.warning("Application connection failure for %s: %s", target_url, error_msg)
            return ApplicationHealthResult(
                application_name=self.application_name,
                url=target_url,
                is_available=False,
                is_healthy=False,
                status_code=None,
                response_time_seconds=elapsed,
                error_details=error_msg,
                checked_at=checked_at,
            )

        except requests.exceptions.RequestException as exc:
            elapsed = round(time.perf_counter() - start, 4)
            error_msg = f"HTTP request error for {target_url}: {exc}"
            logger.warning("Application request exception for %s: %s", target_url, error_msg)
            return ApplicationHealthResult(
                application_name=self.application_name,
                url=target_url,
                is_available=False,
                is_healthy=False,
                status_code=None,
                response_time_seconds=elapsed,
                error_details=error_msg,
                checked_at=checked_at,
            )

    def check_many(self, urls: Iterable[str]) -> List[ApplicationHealthResult]:
        """Probe multiple health-check URLs and return all results."""
        results: List[ApplicationHealthResult] = []
        for url in urls:
            res = self.check(url=url)
            if res is not None:
                results.append(res)
        return results
