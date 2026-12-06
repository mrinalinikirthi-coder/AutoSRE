"""Centralized environment-driven configuration for the AutoSRE Recovery Engine."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _default_repo_root() -> Path:
    """Resolve the repository root dynamically without hardcoded OS paths."""
    return Path(__file__).resolve().parents[2] / "target-app"


def _default_compose_file(root: Path) -> Path:
    """Resolve the compose file inside CAMPUS_PMS_ROOT."""
    return root / "docker-compose.yml"


@dataclass(frozen=True)
class RecoveryConfig:
    """Runtime configuration loaded from environment variables."""

    campus_pms_root: Path
    compose_file: Path
    app_service: str = "app"
    compose_project_name: str = "campus-pms-java-project"
    db_service: str = "db"
    cpu_threshold: float = 90.0
    cpu_duration_seconds: int = 120
    health_check_url: str = "http://localhost:8080/"
    db_path: Path = field(default_factory=lambda: Path(__file__).resolve().parent / "incidents.db")
    ai_feedback_url: str = ""
    max_proposals_per_incident: int = 3
    sandbox_port: int = 18080
    sandbox_db_port: int = 13306
    sandbox_project_prefix: str = "autosre_sandbox"
    preserved_volumes: tuple[str, ...] = ("mysql_data", "campus_uploads")
    maven_timeout_seconds: int = 300
    health_timeout_seconds: int = 60
    # "auto" runs Maven on the host when it is installed, otherwise in a Maven container.
    maven_runner: str = "auto"
    maven_docker_image: str = "maven:3.9.6-eclipse-temurin-17"
    maven_cache_volume: str = "autosre_m2_cache"
    # Campus PMS pages need a signed-in user. These are the demo student the app seeds
    # into every fresh database (DataSeeder), so they also exist in each sandbox.
    app_login_email: str = "aarav.sharma@college.edu"
    app_login_password: str = "Student@123"

    @classmethod
    def from_env(cls) -> "RecoveryConfig":
        """Load configuration from environment variables with safe defaults."""
        root_env = os.environ.get("CAMPUS_PMS_ROOT")
        campus_pms_root = Path(root_env).expanduser().resolve() if root_env else _default_repo_root()

        compose_env = os.environ.get("COMPOSE_FILE")
        if compose_env:
            compose_candidate = Path(compose_env).expanduser()
            compose_file = (
                compose_candidate.resolve()
                if compose_candidate.is_absolute()
                else (campus_pms_root / compose_candidate).resolve()
            )
        else:
            compose_file = _default_compose_file(campus_pms_root)

        db_env = os.environ.get("RECOVERY_DB_PATH")
        db_path = (
            Path(db_env).expanduser().resolve()
            if db_env
            else (Path(__file__).resolve().parent / "incidents.db")
        )

        return cls(
            campus_pms_root=campus_pms_root,
            compose_file=compose_file,
            app_service=os.environ.get("APP_SERVICE", "app"),
            compose_project_name=os.environ.get("COMPOSE_PROJECT_NAME", "campus-pms-java-project"),
            db_service=os.environ.get("DB_SERVICE", "db"),
            cpu_threshold=float(os.environ.get("CPU_THRESHOLD", "90.0")),
            cpu_duration_seconds=int(os.environ.get("CPU_DURATION_SECONDS", "120")),
            health_check_url=os.environ.get("HEALTH_CHECK_URL", "http://localhost:8080/"),
            db_path=db_path,
            ai_feedback_url=os.environ.get("AI_FEEDBACK_URL", ""),
            max_proposals_per_incident=int(os.environ.get("MAX_PROPOSALS_PER_INCIDENT", "3")),
            sandbox_port=int(os.environ.get("SANDBOX_APP_PORT", "18080")),
            sandbox_db_port=int(os.environ.get("SANDBOX_DB_PORT", "13306")),
            sandbox_project_prefix=os.environ.get("SANDBOX_PROJECT_PREFIX", "autosre_sandbox"),
            maven_timeout_seconds=int(os.environ.get("MAVEN_TIMEOUT_SECONDS", "300")),
            health_timeout_seconds=int(os.environ.get("HEALTH_TIMEOUT_SECONDS", "60")),
            maven_runner=os.environ.get("MAVEN_RUNNER", "auto"),
            maven_docker_image=os.environ.get("MAVEN_DOCKER_IMAGE", "maven:3.9.6-eclipse-temurin-17"),
            maven_cache_volume=os.environ.get("MAVEN_CACHE_VOLUME", "autosre_m2_cache"),
            app_login_email=os.environ.get("APP_LOGIN_EMAIL", "aarav.sharma@college.edu"),
            app_login_password=os.environ.get("APP_LOGIN_PASSWORD", "Student@123"),
        )


def get_config() -> RecoveryConfig:
    """Return a fresh RecoveryConfig loaded from current environment variables."""
    return RecoveryConfig.from_env()
