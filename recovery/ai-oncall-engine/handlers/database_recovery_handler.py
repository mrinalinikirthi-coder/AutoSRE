"""Handler for Scenario 4: MySQL connection failure (inspect first, never drop mysql_data)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Tuple

from config import RecoveryConfig
from docker_manager import DockerManager
from sandbox_manager import SandboxManager
from verifier import RecoveryVerifier


class DatabaseRecoveryHandler:
    """Inspects MySQL container state first, avoids blind restarts, and preserves mysql_data."""

    def __init__(
        self,
        config: RecoveryConfig,
        docker_manager: DockerManager,
        sandbox_manager: SandboxManager,
        verifier: RecoveryVerifier,
    ) -> None:
        self.config = config
        self.docker_manager = docker_manager
        self.sandbox_manager = sandbox_manager
        self.verifier = verifier

    def inspect_database_state(self) -> Dict[str, Any]:
        """Inspect DB container status, health, mysqladmin ping, and preserved volumes."""
        insp = self.docker_manager.inspect_container(self.config.db_service)
        probe = self.docker_manager.exec_mysql_probe(self.config.db_service) if insp.get("running") else {"reachable": False}
        volumes = self.docker_manager.check_preserved_volumes()
        return {
            "container_inspection": insp,
            "mysql_probe": probe,
            "volumes": volumes,
        }

    def check_preconditions(self, proposal: Dict[str, Any]) -> Tuple[bool, str]:
        """Inspect DB container first; refuse blind restarts if DB is already healthy and reachable."""
        docker_ok, docker_msg = self.docker_manager.is_available()
        if not docker_ok:
            return False, f"Cannot inspect MySQL container: {docker_msg}"

        state = self.inspect_database_state()
        insp = state["container_inspection"]
        probe = state["mysql_probe"]

        if not insp.get("found"):
            return False, f"Database container '{self.config.db_service}' was not found."

        # Do NOT blindly restart a healthy, reachable database
        if insp.get("running") and insp.get("health") in ("healthy", "none") and probe.get("reachable"):
            return (
                False,
                "Inspection shows MySQL container is already running and responding 'alive'. "
                "Refusing blind DB restart; check app datasource credentials or connection pool instead.",
            )

        return (
            True,
            f"Inspection confirmed DB issue (status={insp.get('status')}, health={insp.get('health')}, reachable={probe.get('reachable')}).",
        )

    def run_sandbox(self, incident_id: str, proposal: Dict[str, Any]) -> Dict[str, Any]:
        """Reproduce an isolated DB outage, recover its DB, and verify DB/app health."""
        sandbox_info = self.sandbox_manager.create_sandbox(incident_id)
        try:
            compose_file = Path(sandbox_info["compose_file"])
            project = sandbox_info["project_name"]
            up_ok, up_output = self.docker_manager.run_compose(
                ["up", "-d", self.config.db_service, self.config.app_service],
                compose_file=compose_file, project_name=project, timeout=600,
            )
            if not up_ok:
                return {"passed": False, "sandbox_id": sandbox_info["sandbox_id"],
                        "error": "Could not start isolated app+MySQL sandbox.", "output": up_output[-3000:]}

            # The app seeds the database while it starts; stopping MySQL before it is up
            # would crash the sandbox app instead of reproducing a DB outage.
            app_url = f"http://localhost:{sandbox_info['sandbox_app_port']}/"
            baseline = self.verifier.verify_http_health(app_url, wait_seconds=max(180, self.config.health_timeout_seconds))
            if not baseline.passed:
                return {"passed": False, "sandbox_id": sandbox_info["sandbox_id"],
                        "error": "Sandbox app never became healthy, so the outage could not be reproduced.",
                        "baseline_app_health": baseline.model_dump()}
            # It answers HTTP before it has finished seeding the fresh database.
            settled = self.docker_manager.wait_for_quiet_logs(self.config.app_service, project_name=project)
            if not settled.get("settled"):
                return {"passed": False, "sandbox_id": sandbox_info["sandbox_id"],
                        "error": "Sandbox app did not finish starting up, so the outage could not be reproduced.",
                        "baseline_app_health": baseline.model_dump(), "app_startup_settled": settled}

            stop_ok, stop_output = self.docker_manager.run_compose(
                ["stop", self.config.db_service], compose_file=compose_file, project_name=project
            )
            if not stop_ok:
                return {"passed": False, "sandbox_id": sandbox_info["sandbox_id"],
                        "error": "Could not reproduce the isolated MySQL outage.", "output": stop_output[-3000:]}

            outage_state = self.docker_manager.inspect_container(self.config.db_service, project_name=project)
            if outage_state.get("running"):
                return {"passed": False, "sandbox_id": sandbox_info["sandbox_id"],
                        "error": "Sandbox MySQL still appears to be running after stop; outage reproduction failed."}

            recover_ok, recover_output = self.docker_manager.run_compose(
                ["up", "-d", self.config.db_service], compose_file=compose_file,
                project_name=project, timeout=300,
            )
            if not recover_ok:
                return {"passed": False, "sandbox_id": sandbox_info["sandbox_id"],
                        "error": "Sandbox MySQL did not restart.", "output": recover_output[-3000:]}

            probe = self.verifier.wait_for_mysql(self.config.db_service, project_name=project)
            app_health = self.verifier.verify_http_health(app_url)
            passed = bool(probe.get("reachable") and app_health.passed)
            return {
                "passed": passed,
                "sandbox_id": sandbox_info["sandbox_id"],
                "project_name": project,
                "baseline_app_health": baseline.model_dump(),
                "outage_reproduced": True,
                "mysql_probe_after_recovery": probe,
                "app_startup_check": app_health.model_dump(),
                "production_volumes_untouched": list(self.config.preserved_volumes),
            }
        finally:
            self.sandbox_manager.cleanup_sandbox(sandbox_info)

    def execute_production(self, proposal: Dict[str, Any]) -> Dict[str, Any]:
        """Restart db service in production without touching mysql_data, then verify connectivity."""
        pre_inspection = self.inspect_database_state()
        target = proposal.get("target_service") or self.config.db_service
        restart_res = self.docker_manager.restart_service(target)
        if not restart_res.get("success"):
            return {
                "success": False,
                "pre_inspection": pre_inspection,
                "restart_result": restart_res,
                "error": restart_res.get("error", "Database restart failed."),
            }

        check_http = bool(proposal.get("parameters", {}).get("check_http_after_restart", True))
        report = self.verifier.verify_database_recovery(
            db_service=target,
            app_service=self.config.app_service,
            check_http=check_http,
        )
        return {
            "success": report.overall_passed,
            "pre_inspection": pre_inspection,
            "restart_result": restart_res,
            "verification": report.model_dump(),
        }
