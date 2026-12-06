"""Host/container-independent metrics retained for diagnostics, not target CPU detection."""
from __future__ import annotations
import os, time
from datetime import datetime, timezone
import psutil
from pydantic import BaseModel, Field

class SystemMetrics(BaseModel):
    cpu_usage: float = Field(description="CPU utilization visible to the monitoring process")
    memory_usage: float
    disk_usage: float
    uptime_seconds: float
    collected_at: str

class SystemMetricsCollector:
    def __init__(self, disk_path: str | None = None, cpu_interval: float = 0.1) -> None:
        self.disk_path = disk_path or os.path.abspath(os.sep)
        self.cpu_interval = cpu_interval

    def collect(self) -> SystemMetrics:
        return SystemMetrics(
            cpu_usage=round(float(psutil.cpu_percent(interval=self.cpu_interval)), 2),
            memory_usage=round(float(psutil.virtual_memory().percent), 2),
            disk_usage=round(float(psutil.disk_usage(self.disk_path).percent), 2),
            uptime_seconds=round(max(0.0, time.time() - psutil.boot_time()), 2),
            collected_at=datetime.now(timezone.utc).isoformat(),
        )
