"""Handler for Scenario 3: Sustained high CPU recovery (restart app only, honest assessment)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Tuple

from config import RecoveryConfig
from docker_manager import DockerManager
from sandbox_manager import SandboxManager
from verifier import RecoveryVerifier


class CpuRecoveryHandler:
    """Handles sustained high CPU by validating thresholds, sandbox-testing restart, and restarting app only."""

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

    def check_preconditions(self, proposal: Dict[str, Any]) -> Tuple[bool, str]:
        """Verify CPU anomaly exceeds configured threshold and sustained duration."""
        evidence = proposal.get("evidence") or {}
        cpu_pct = evidence.get("cpu_percent")
        duration = evidence.get("cpu_duration_seconds")

        if cpu_pct is None:
            docker_ok, _ = self.docker_manager.is_available()
            if docker_ok:
                cpu_pct = self.docker_manager.get_container_cpu_percent(self.config.app_service)

        if cpu_pct is None:
            return False, "No CPU telemetry provided and live Docker container stats are unavailable."

        if float(cpu_pct) < self.config.cpu_threshold:
            return (
                False,
                f"Observed CPU {cpu_pct}% is below configured threshold {self.config.cpu_threshold}%.",
            )

        if duration is None:
            return False, (
                "Missing cpu_duration_seconds evidence. A single CPU sample cannot prove "
                f"sustained usage; provide a measured duration of at least {self.config.cpu_duration_seconds}s."
            )
        if int(duration) < self.config.cpu_duration_seconds:
            return (
                False,
                f"CPU spike duration {duration}s is shorter than sustained threshold {self.config.cpu_duration_seconds}s.",
            )

        return (
            True,
            f"Sustained high CPU confirmed ({cpu_pct}% for {duration}s >= {self.config.cpu_duration_seconds}s).",
        )

    def run_sandbox(self, incident_id: str, proposal: Dict[str, Any]) -> Dict[str, Any]:
        """Create synthetic CPU load in the isolated app, restart it, and verify recovery."""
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
                        "error": "Could not start isolated app+DB for CPU test.", "output": up_output[-3000:]}

            # Load and restart a fully started app: restarting it while it is still seeding
            # its fresh database would test a crash, not the restart path.
            app_url = f"http://localhost:{sandbox_info['sandbox_app_port']}/"
            baseline = self.verifier.verify_http_health(app_url, wait_seconds=max(180, self.config.health_timeout_seconds))
            if not baseline.passed:
                return {"passed": False, "sandbox_id": sandbox_info["sandbox_id"],
                        "error": "Sandbox app never became healthy, so the CPU test could not run.",
                        "baseline_app_health": baseline.model_dump()}
            settled = self.docker_manager.wait_for_quiet_logs(self.config.app_service, project_name=project)
            if not settled.get("settled"):
                return {"passed": False, "sandbox_id": sandbox_info["sandbox_id"],
                        "error": "Sandbox app did not finish starting up, so the CPU test could not run.",
                        "baseline_app_health": baseline.model_dump(), "app_startup_settled": settled}
            load = self.docker_manager.start_sandbox_cpu_load(self.config.app_service, project)
            if not load.get("success"):
                return {"passed": False, "sandbox_id": sandbox_info["sandbox_id"],
                        "error": "Could not start controlled CPU load in sandbox app.", "load_result": load}

            # Restarting the sandbox app terminates the deliberately-created load process.
            restart = self.docker_manager.restart_service(self.config.app_service, project_name=project)
            if not restart.get("success"):
                return {"passed": False, "sandbox_id": sandbox_info["sandbox_id"],
                        "error": "Sandbox app restart failed after synthetic CPU load.", "restart_result": restart}

            sandbox_health = self.verifier.verify_http_health(app_url, wait_seconds=max(180, self.config.health_timeout_seconds))
            return {
                "passed": sandbox_health.passed,
                "sandbox_id": sandbox_info["sandbox_id"],
                "project_name": project,
                "baseline_app_health": baseline.model_dump(),
                "synthetic_cpu_load_started": True,
                "load_result": load,
                "restart_result": restart,
                "startup_check": sandbox_health.model_dump(),
                "production_volumes_untouched": list(self.config.preserved_volumes),
                "note": "Sandbox-only synthetic CPU load was terminated by restarting the sandbox app. This tests the restart path, not a permanent fix for the workload's root cause.",
            }
        finally:
            self.sandbox_manager.cleanup_sandbox(sandbox_info)

    def execute_production(self, proposal: Dict[str, Any]) -> Dict[str, Any]:
        """Restart ONLY the app container in production and verify resulting CPU & health."""
        target = proposal.get("target_service") or self.config.app_service
        restart_res = self.docker_manager.restart_service(target)
        if not restart_res.get("success"):
            return {
                "success": False,
                "restart_result": restart_res,
                "error": restart_res.get("error", "App restart failed."),
            }

        check_http = bool(proposal.get("parameters", {}).get("check_http_after_restart", True))
        report = self.verifier.verify_cpu_recovery(target, check_http=check_http)
        return {
            "success": report.overall_passed,
            "restart_result": restart_res,
            "verification": report.model_dump(),
        }
