"""Isolated sandbox environment for code patching and container verification."""

from __future__ import annotations

import difflib
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import yaml

from config import RecoveryConfig
from docker_manager import DockerManager


class SandboxManager:
    """Creates and manages an isolated copy of Campus-PMS + separate Docker Compose config."""

    def __init__(self, config: RecoveryConfig, docker_manager: DockerManager) -> None:
        self.config = config
        self.docker_manager = docker_manager

    def create_sandbox(self, incident_id: str) -> Dict[str, Any]:
        """Copy Campus-PMS app source into an isolated temp folder with separate compose settings."""
        sandbox_id = f"{incident_id.lower().replace('-', '_')}_{uuid.uuid4().hex[:6]}"
        sandbox_dir = Path(tempfile.mkdtemp(prefix=f"autosre_sb_{sandbox_id}_"))
        project_name = f"{self.config.sandbox_project_prefix}_{sandbox_id}"

        def _ignore(_folder: str, names: list[str]) -> set[str]:
            ignored = {".git", "target", "recovery", "ai-oncall-engine", "__pycache__", "uploads"}
            return {n for n in names if n in ignored or n.endswith(".db")}

        shutil.copytree(self.config.campus_pms_root, sandbox_dir / "app_repo", dirs_exist_ok=True, ignore=_ignore)
        repo_copy = sandbox_dir / "app_repo"
        compose_path = self._write_isolated_compose(repo_copy, sandbox_id)

        return {
            "sandbox_id": sandbox_id,
            "sandbox_dir": str(sandbox_dir),
            "repo_path": str(repo_copy),
            "project_name": project_name,
            "compose_file": str(compose_path),
            "sandbox_app_port": self.config.sandbox_port,
            "sandbox_db_port": self.config.sandbox_db_port,
            "sandbox_network": f"autosre_sb_net_{sandbox_id}",
            "sandbox_volumes": [f"sb_mysql_data_{sandbox_id}", f"sb_uploads_{sandbox_id}"],
            "sandbox_db_credentials": {
                "database": "placement_sandbox_db",
                "username": "sandbox_user",
                "password": "sandbox_password",
            },
        }

    def _write_isolated_compose(self, repo_copy: Path, sandbox_id: str) -> Path:
        """Generate an isolated compose file that never shares production volumes/network/ports/creds."""
        sandbox_compose = repo_copy / "docker-compose.sandbox.yml"
        sb_net = f"autosre_sb_net_{sandbox_id}"
        sb_db_vol = f"sb_mysql_data_{sandbox_id}"
        sb_up_vol = f"sb_uploads_{sandbox_id}"

        compose_data: Dict[str, Any] = {
            "services": {
                self.config.db_service: {
                    "image": "mysql:8.0",
                    "environment": {
                        "MYSQL_DATABASE": "placement_sandbox_db",
                        "MYSQL_USER": "sandbox_user",
                        "MYSQL_PASSWORD": "sandbox_password",
                        "MYSQL_ROOT_PASSWORD": "sandbox_root_password",
                    },
                    "ports": [f"{self.config.sandbox_db_port}:3306"],
                    "volumes": [f"{sb_db_vol}:/var/lib/mysql"],
                    "networks": [sb_net],
                    "healthcheck": {
                        "test": ["CMD", "mysqladmin", "ping", "-h", "127.0.0.1"],
                        "interval": "5s",
                        "timeout": "3s",
                        "retries": 10,
                        "start_period": "20s",
                    },
                },
                self.config.app_service: {
                    "build": ".",
                    "ports": [f"{self.config.sandbox_port}:8080"],
                    "environment": {
                        "SPRING_DATASOURCE_URL": f"jdbc:mysql://{self.config.db_service}:3306/placement_sandbox_db?createDatabaseIfNotExist=true&useSSL=false&allowPublicKeyRetrieval=true&serverTimezone=UTC",
                        "SPRING_DATASOURCE_USERNAME": "sandbox_user",
                        "SPRING_DATASOURCE_PASSWORD": "sandbox_password",
                    },
                    "volumes": [f"{sb_up_vol}:/app/uploads"],
                    "depends_on": {
                        self.config.db_service: {"condition": "service_healthy"}
                    },
                    "networks": [sb_net],
                },
            },
            "networks": {sb_net: {"driver": "bridge"}},
            "volumes": {sb_db_vol: {}, sb_up_vol: {}},
        }

        sandbox_compose.write_text(yaml.safe_dump(compose_data, sort_keys=False), encoding="utf-8")
        return sandbox_compose

    @staticmethod
    def apply_snippet_patch(
        repo_root: Path, file_rel_path: str, original_snippet: str, patched_snippet: str
    ) -> Tuple[bool, str]:
        """Verify original_snippet exists in target file, replace once, and return unified diff."""
        target = (repo_root / file_rel_path).resolve()
        if not target.exists():
            return False, f"Target file does not exist: {file_rel_path}"

        raw_content = target.read_text(encoding="utf-8")
        norm_content = raw_content.replace("\r\n", "\n")
        norm_orig = original_snippet.replace("\r\n", "\n").strip()
        norm_patch = patched_snippet.replace("\r\n", "\n").strip()

        if norm_orig in norm_content:
            updated = norm_content.replace(norm_orig, norm_patch, 1)
        else:
            # Indentation-tolerant line window match
            orig_lines = [line.strip() for line in norm_orig.splitlines() if line.strip()]
            file_lines = norm_content.splitlines()
            match_idx = -1
            for idx in range(len(file_lines) - len(orig_lines) + 1):
                window = [file_lines[idx + j].strip() for j in range(len(orig_lines))]
                if window == orig_lines:
                    match_idx = idx
                    break
            if match_idx == -1:
                return False, f"Original snippet not found in '{file_rel_path}'. Patch refused."

            leading_ws = file_lines[match_idx][: len(file_lines[match_idx]) - len(file_lines[match_idx].lstrip())]
            if "\n" not in norm_patch:
                replacement_lines = [f"{leading_ws}{norm_patch}"]
            else:
                replacement_lines = norm_patch.splitlines()
            new_lines = file_lines[:match_idx] + replacement_lines + file_lines[match_idx + len(orig_lines) :]
            updated = "\n".join(new_lines) + ("\n" if norm_content.endswith("\n") else "")

        # Preserve original line ending style if CRLF
        final_content = updated.replace("\n", "\r\n") if "\r\n" in raw_content else updated
        target.write_text(final_content, encoding="utf-8")

        diff = "".join(
            difflib.unified_diff(
                raw_content.splitlines(keepends=True),
                final_content.splitlines(keepends=True),
                fromfile=f"a/{file_rel_path}",
                tofile=f"b/{file_rel_path}",
            )
        )
        return True, diff

    def cleanup_sandbox(self, sandbox_info: Dict[str, Any]) -> None:
        """Tear down sandbox containers (if Docker is up) and remove temp sandbox directory."""
        compose_file = Path(sandbox_info["compose_file"])
        project_name = sandbox_info["project_name"]
        docker_ok, _ = self.docker_manager.is_available()
        if docker_ok and compose_file.exists():
            # Safe only because the generated project name is checked against the sandbox prefix.
            self.docker_manager.cleanup_sandbox_project(compose_file, project_name)

        sandbox_dir = Path(sandbox_info["sandbox_dir"])
        if sandbox_dir.exists():
            shutil.rmtree(sandbox_dir, ignore_errors=True)
