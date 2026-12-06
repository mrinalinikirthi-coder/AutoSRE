"""Pytest fixtures providing isolated repo copies, SQLite DBs, and mocked Docker managers."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import pytest

ENGINE_ROOT = Path(__file__).resolve().parents[1]
if str(ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(ENGINE_ROOT))

from config import RecoveryConfig  # noqa: E402
from incident_store import IncidentStore  # noqa: E402
from recovery_engine import RecoveryEngine  # noqa: E402


class FakeDockerManager:
    """Deterministic DockerManager test double for unit and integration tests."""

    def __init__(
        self,
        docker_available: bool = True,
        app_running: bool = True,
        app_cpu: float = 12.0,
        db_running: bool = False,
        db_health: str = "unhealthy",
        db_reachable: bool = False,
        mysql_data_present: bool = True,
    ) -> None:
        self.docker_available = docker_available
        self.app_running = app_running
        self.app_cpu = app_cpu
        self.db_running = db_running
        self.db_health = db_health
        self.db_reachable = db_reachable
        self.mysql_data_present = mysql_data_present
        self.restarted_services: list[Tuple[str, Optional[str]]] = []
        self.compose_calls: list[Tuple[list[str], str]] = []

    def is_available(self) -> Tuple[bool, str]:
        return (self.docker_available, "Fake Docker reachable." if self.docker_available else "Fake Docker down.")

    def inspect_container(self, service_name: str, project_name: Optional[str] = None) -> Dict[str, Any]:
        if service_name == "app":
            return {
                "found": True,
                "service": "app",
                "status": "running" if self.app_running else "exited",
                "running": self.app_running,
                "health": "healthy" if self.app_running else "unhealthy",
                "restart_count": 0,
            }
        if service_name == "db":
            return {
                "found": True,
                "service": "db",
                "status": "running" if self.db_running else "exited",
                "running": self.db_running,
                "health": self.db_health,
                "restart_count": 1,
            }
        return {"found": False, "service": service_name, "status": "not_found", "running": False, "health": "unknown"}

    def get_container_cpu_percent(self, service_name: str, project_name: Optional[str] = None) -> Optional[float]:
        return self.app_cpu if service_name == "app" else 2.0

    def check_preserved_volumes(self) -> Dict[str, Any]:
        return {
            "docker_reachable": self.docker_available,
            "volumes": {
                "mysql_data": self.mysql_data_present,
                "campus_uploads": True,
            },
        }

    def restart_service(self, service_name: str, project_name: Optional[str] = None, timeout: int = 20) -> Dict[str, Any]:
        self.restarted_services.append((service_name, project_name))
        if project_name is None:
            if service_name == "app":
                self.app_running = True
                self.app_cpu = 8.5
            elif service_name == "db":
                self.db_running = True
                self.db_health = "healthy"
                self.db_reachable = True
        return {
            "success": True,
            "service": service_name,
            "resulting_status": "running",
            "resulting_health": "healthy",
        }

    def exec_mysql_probe(self, service_name: Optional[str] = None, project_name: Optional[str] = None) -> Dict[str, Any]:
        return {
            "reachable": self.db_reachable,
            "exit_code": 0 if self.db_reachable else 1,
            "output": "mysqld is alive" if self.db_reachable else "Can't connect to MySQL server",
        }

    def start_sandbox_cpu_load(self, service_name: str, project_name: str) -> Dict[str, Any]:
        return {"success": True, "simulated": True}

    def wait_for_quiet_logs(self, service_name: str, project_name: Optional[str] = None,
                            quiet_seconds: float = 10.0, max_seconds: float = 180.0) -> Dict[str, Any]:
        return {"settled": True, "waited_seconds": 0.0}

    def exec_sandbox_sql(self, service_name: str, project_name: str, database: str,
                         username: str, password: str, statements: list[str]) -> Dict[str, Any]:
        self.sandbox_sql = getattr(self, "sandbox_sql", []) + [(project_name, statements)]
        return {"success": True, "exit_code": 0, "statements": statements, "output": ""}

    def cleanup_sandbox_project(self, compose_file: Path, project_name: str):
        return True, "fake sandbox cleaned"

    def deploy_app_image(self, compose_file: Path, project_name: str, timeout: int = 600):
        return {"success": True, "stage": "deploy", "database_service_touched": False}

    def run_compose(
        self,
        args: list[str],
        compose_file: Path,
        project_name: str,
        cwd: Optional[Path] = None,
        timeout: int = 120,
    ) -> Tuple[bool, str]:
        self.compose_calls.append((args, project_name))
        if "-v" in args or "--volumes" in args:
            return False, "Forbidden -v"
        if args and args[0] == "stop" and "db" in args:
            self.db_running = False
            self.db_reachable = False
        if args and args[0] == "up" and "db" in args:
            self.db_running = True
            self.db_health = "healthy"
            self.db_reachable = True
        return True, "ok"


@pytest.fixture
def isolated_repo(tmp_path: Path) -> Path:
    """Create a temporary copy of real Campus-PMS src/ and pom.xml so production files stay untouched."""
    repo_copy = tmp_path / "campus_pms_copy"
    package_dir = repo_copy / "src/main/java/com/placement/controller"
    service_dir = repo_copy / "src/main/java/com/placement/service"
    package_dir.mkdir(parents=True)
    service_dir.mkdir(parents=True)
    (package_dir / "StudentJobController.java").write_text(
        "package com.placement.controller;\nclass StudentJobController {\n"
        "if (minPackage != null && j.getPackageLpa() < minPackage) {\n}\n}\n", encoding="utf-8"
    )
    (service_dir / "EligibilityService.java").write_text(
        "package com.placement.service;\nclass EligibilityService {\n"
        "if (student.getCgpa() == null || student.getCgpa() < job.getMinCgpa()) {\n}\n}\n", encoding="utf-8"
    )
    (repo_copy / "pom.xml").write_text("<project></project>", encoding="utf-8")
    (repo_copy / "Dockerfile").write_text("FROM eclipse-temurin:17-jre\n", encoding="utf-8")
    (repo_copy / "docker-compose.yml").write_text(
        "services:\n  app:\n    image: campus-pms:latest\n  db:\n    image: mysql:8.0\n", encoding="utf-8"
    )
    return repo_copy


@pytest.fixture
def test_config(isolated_repo: Path, tmp_path: Path) -> RecoveryConfig:
    """Build a RecoveryConfig pointing at isolated_repo and a temp SQLite DB."""
    return RecoveryConfig(
        campus_pms_root=isolated_repo,
        compose_file=isolated_repo / "docker-compose.yml",
        app_service="app",
        db_service="db",
        cpu_threshold=90.0,
        cpu_duration_seconds=120,
        health_check_url="http://localhost:8080/",
        db_path=tmp_path / "test_incidents.db",
        max_proposals_per_incident=3,
    )


@pytest.fixture
def fake_docker() -> FakeDockerManager:
    return FakeDockerManager()


@pytest.fixture
def recovery_engine(test_config: RecoveryConfig, fake_docker: FakeDockerManager) -> RecoveryEngine:
    store = IncidentStore(test_config.db_path)
    return RecoveryEngine(config=test_config, docker_manager=fake_docker, store=store)
