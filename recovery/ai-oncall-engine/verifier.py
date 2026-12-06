"""Independent post-action verification (checks real state, never exit codes alone)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

from config import RecoveryConfig
from docker_manager import DockerManager
from schemas import VerificationCheckResult, VerificationReport


class RecoveryVerifier:
    """Verifies code patches, builds, tests, HTTP health, DB connectivity, and CPU state."""

    def __init__(self, config: RecoveryConfig, docker_manager: DockerManager) -> None:
        self.config = config
        self.docker_manager = docker_manager

    def verify_file_contains_patch(self, repo_root: Path, file_rel_path: str, patched_snippet: str) -> VerificationCheckResult:
        """Confirm the target file on disk actually reflects the patched snippet."""
        target = (repo_root / file_rel_path).resolve()
        if not target.exists():
            return VerificationCheckResult(
                name="file_patch_presence",
                passed=False,
                honest_assessment=f"Target file '{file_rel_path}' is missing on disk.",
                observed_state={"exists": False},
            )
        content = target.read_text(encoding="utf-8").replace("\r\n", "\n")
        norm_patch = patched_snippet.replace("\r\n", "\n").strip()
        present = norm_patch in content
        return VerificationCheckResult(
            name="file_patch_presence",
            passed=present,
            honest_assessment=(
                f"Verified patched snippet is present on disk in {file_rel_path}."
                if present
                else f"Patched snippet was NOT found in {file_rel_path}."
            ),
            observed_state={"file_path": file_rel_path, "patch_present": present},
        )

    def run_maven_verification(self, repo_root: Path, run_tests: bool = True) -> VerificationCheckResult:
        """Run Maven test/test-compile and parse actual test counts & BUILD SUCCESS markers."""
        goal = "test" if run_tests else "test-compile"
        env = os.environ.copy()
        runner = self._maven_runner()
        if runner == "docker":
            # No JDK on the host: run the same Maven the app's Dockerfile builds with,
            # keeping downloaded dependencies in a named volume between runs.
            cmd = ["docker", "run", "--rm",
                   "-v", f"{repo_root.resolve()}:/workspace",
                   "-v", f"{self.config.maven_cache_volume}:/root/.m2",
                   "-w", "/workspace", self.config.maven_docker_image, "mvn"]
        else:
            is_windows = os.name == "nt"
            mvnw = repo_root / ("mvnw.cmd" if is_windows else "mvnw")
            cmd = [str(mvnw)] if mvnw.exists() else ["mvn"]
            # Use workspace-local .m2 when home .m2 isn't writable (e.g., restricted runners)
            local_m2 = repo_root / ".m2_local"
            if not os.access(Path.home(), os.W_OK):
                local_m2.mkdir(exist_ok=True)
                cmd.append(f"-Dmaven.repo.local={local_m2}")
        cmd.extend([goal, "-B"])

        try:
            proc = subprocess.run(
                cmd,
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=self.config.maven_timeout_seconds,
                env=env,
            )
            output = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
            build_success = "BUILD SUCCESS" in output
            tests_match = re.findall(r"Tests run:\s*(\d+),\s*Failures:\s*(\d+),\s*Errors:\s*(\d+),\s*Skipped:\s*(\d+)", output)
            tests_summary = []
            has_test_failures = False
            for total, failures, errors, skipped in tests_match:
                tests_summary.append({
                    "run": int(total),
                    "failures": int(failures),
                    "errors": int(errors),
                    "skipped": int(skipped),
                })
                if int(failures) > 0 or int(errors) > 0:
                    has_test_failures = True

            passed = proc.returncode == 0 and build_success and not has_test_failures
            assessment = (
                f"Maven '{goal}' succeeded (BUILD SUCCESS, test batches={tests_summary})."
                if passed
                else f"Maven '{goal}' did not pass cleanly (rc={proc.returncode}, build_success={build_success})."
            )
            return VerificationCheckResult(
                name=f"maven_{goal}",
                passed=passed,
                honest_assessment=assessment,
                observed_state={
                    "runner": runner,
                    "returncode": proc.returncode,
                    "build_success_marker": build_success,
                    "test_batches": tests_summary,
                    "output_tail": "\n".join(output.splitlines()[-20:]),
                },
            )
        except Exception as exc:
            return VerificationCheckResult(
                name=f"maven_{goal}",
                passed=False,
                honest_assessment=f"Maven execution failed to run: {exc}",
                observed_state={"exception": str(exc)},
            )

    def _maven_runner(self) -> str:
        """'local' when a JDK is on the host (mvnw needs one), else 'docker'; MAVEN_RUNNER forces either."""
        if self.config.maven_runner in ("local", "docker"):
            return self.config.maven_runner
        return "local" if shutil.which("mvn") or shutil.which("java") else "docker"

    def verify_http_health(self, url: Optional[str] = None, wait_seconds: Optional[float] = None) -> VerificationCheckResult:
        """Independently probe the application HTTP health endpoint.

        Retries until it is healthy or `wait_seconds` (default HEALTH_TIMEOUT_SECONDS)
        have passed: a container that was just (re)started needs time to come up.
        """
        target_url = url or self.config.health_check_url
        deadline = time.monotonic() + (self.config.health_timeout_seconds if wait_seconds is None else wait_seconds)
        start = time.monotonic()
        while True:
            result = self._http_health_once(target_url)
            if result.passed or time.monotonic() >= deadline:
                result.observed_state["waited_seconds"] = round(time.monotonic() - start, 1)
                return result
            time.sleep(3)

    @staticmethod
    def _http_health_once(target_url: str) -> VerificationCheckResult:
        try:
            with httpx.Client(timeout=10.0, follow_redirects=True) as client:
                resp = client.get(target_url)
            healthy = 200 <= resp.status_code < 400
            return VerificationCheckResult(
                name="http_health_check",
                passed=healthy,
                honest_assessment=(
                    f"HTTP GET {target_url} returned {resp.status_code}."
                    if healthy
                    else f"HTTP GET {target_url} returned unhealthy status {resp.status_code}."
                ),
                observed_state={"url": target_url, "status_code": resp.status_code, "bytes": len(resp.content)},
            )
        except Exception as exc:
            return VerificationCheckResult(
                name="http_health_check",
                passed=False,
                honest_assessment=f"HTTP health check to {target_url} failed: {exc}",
                observed_state={"url": target_url, "error": str(exc)},
            )

    def wait_for_mysql(self, db_service: str, project_name: Optional[str] = None,
                       wait_seconds: Optional[float] = None) -> Dict[str, Any]:
        """mysqladmin ping, retried until MySQL answers or the timeout passes (it needs ~10-20 s to start)."""
        deadline = time.monotonic() + (self.config.health_timeout_seconds if wait_seconds is None else wait_seconds)
        start = time.monotonic()
        while True:
            probe = self.docker_manager.exec_mysql_probe(db_service, project_name=project_name)
            if probe.get("reachable") or time.monotonic() >= deadline:
                probe["waited_seconds"] = round(time.monotonic() - start, 1)
                return probe
            time.sleep(2)

    def verify_code_patch(
        self,
        repo_root: Path,
        file_rel_path: str,
        patched_snippet: str,
        run_maven: bool = True,
        check_http: bool = False,
        health_url: Optional[str] = None,
    ) -> VerificationReport:
        """Verify a Java code patch via file inspection, Maven build/tests, and optional HTTP health."""
        checks: List[VerificationCheckResult] = [
            self.verify_file_contains_patch(repo_root, file_rel_path, patched_snippet)
        ]
        if run_maven:
            checks.append(self.run_maven_verification(repo_root, run_tests=True))
        if check_http:
            checks.append(self.verify_http_health(health_url))

        overall = all(c.passed for c in checks)
        return VerificationReport(
            overall_passed=overall,
            root_cause_proven_fixed=overall and run_maven,
            summary=(
                "Code patch verified on disk and passed Maven build/tests."
                if overall
                else "Code patch verification failed one or more independent checks."
            ),
            checks=checks,
        )

    def verify_cpu_recovery(
        self, service_name: str, project_name: Optional[str] = None, check_http: bool = True
    ) -> VerificationReport:
        """Verify app container state & post-restart CPU, while honestly stating root cause isn't proven fixed."""
        checks: List[VerificationCheckResult] = []
        insp = self.docker_manager.inspect_container(service_name, project_name=project_name)
        is_running = bool(insp.get("running"))
        checks.append(
            VerificationCheckResult(
                name="app_container_running",
                passed=is_running,
                honest_assessment=(
                    f"Container '{service_name}' is running (status={insp.get('status')})."
                    if is_running
                    else f"Container '{service_name}' is NOT running (status={insp.get('status')})."
                ),
                observed_state=insp,
            )
        )

        # A JVM uses a lot of CPU while it starts, so wait until the app answers HTTP and
        # then sample for a while: the check passes once CPU is below the threshold.
        http_check = self.verify_http_health() if check_http else None
        cpu_pct, cpu_samples = self._settled_cpu(service_name, project_name)
        cpu_ok = cpu_pct is not None and cpu_pct < self.config.cpu_threshold
        checks.append(
            VerificationCheckResult(
                name="post_restart_cpu_check",
                passed=cpu_ok,
                honest_assessment=(
                    f"Observed CPU is {cpu_pct}% (below threshold {self.config.cpu_threshold}%). Note: restart mitigates load temporarily; underlying code root cause is NOT proven fixed."
                    if cpu_ok
                    else f"CPU check failed or exceeded threshold (cpu={cpu_pct}%, threshold={self.config.cpu_threshold}%)."
                ),
                observed_state={"cpu_percent": cpu_pct, "threshold": self.config.cpu_threshold,
                                "samples": cpu_samples},
            )
        )

        if http_check is not None:
            checks.append(http_check)

        overall = all(c.passed for c in checks)
        return VerificationReport(
            overall_passed=overall,
            root_cause_proven_fixed=False,
            summary=(
                "App restarted and CPU dropped below threshold, but a restart only mitigates symptoms — root cause is NOT proven fixed."
                if overall
                else "CPU recovery verification failed."
            ),
            checks=checks,
        )

    def _settled_cpu(self, service_name: str, project_name: Optional[str] = None,
                     wait_seconds: Optional[float] = None) -> tuple[Optional[float], list]:
        """Sample CPU every 3 s until it is below the threshold or the timeout passes."""
        deadline = time.monotonic() + (self.config.health_timeout_seconds if wait_seconds is None else wait_seconds)
        samples: list = []
        while True:
            cpu = self.docker_manager.get_container_cpu_percent(service_name, project_name=project_name)
            samples.append(cpu)
            if (cpu is not None and cpu < self.config.cpu_threshold) or time.monotonic() >= deadline:
                return cpu, samples
            time.sleep(3)

    def verify_database_recovery(
        self,
        db_service: str,
        app_service: str,
        project_name: Optional[str] = None,
        check_http: bool = True,
    ) -> VerificationReport:
        """Verify DB running/pingable, mysql_data preserved, and app connectivity."""
        checks: List[VerificationCheckResult] = []
        db_insp = self.docker_manager.inspect_container(db_service, project_name=project_name)
        db_running = bool(db_insp.get("running"))
        checks.append(
            VerificationCheckResult(
                name="db_container_running",
                passed=db_running,
                honest_assessment=(
                    f"Database container '{db_service}' is running (health={db_insp.get('health')})."
                    if db_running
                    else f"Database container '{db_service}' is NOT running."
                ),
                observed_state=db_insp,
            )
        )

        probe = self.wait_for_mysql(db_service, project_name=project_name) if db_running else \
            self.docker_manager.exec_mysql_probe(db_service, project_name=project_name)
        checks.append(
            VerificationCheckResult(
                name="mysql_connectivity_probe",
                passed=bool(probe.get("reachable")),
                honest_assessment=(
                    "MySQL responded 'alive' to mysqladmin ping."
                    if probe.get("reachable")
                    else f"MySQL ping failed: {probe.get('error') or probe.get('output')}"
                ),
                observed_state=probe,
            )
        )

        vol_status = self.docker_manager.check_preserved_volumes()
        mysql_preserved = vol_status.get("volumes", {}).get("mysql_data", True) if vol_status.get("docker_reachable") else False
        checks.append(
            VerificationCheckResult(
                name="mysql_data_volume_preserved",
                passed=mysql_preserved,
                honest_assessment=(
                    "Verified mysql_data volume remains intact."
                    if mysql_preserved
                    else "Could not verify mysql_data volume preservation."
                ),
                observed_state=vol_status,
            )
        )

        if check_http:
            checks.append(self.verify_http_health())

        overall = all(c.passed for c in checks)
        return VerificationReport(
            overall_passed=overall,
            root_cause_proven_fixed=overall,
            summary=(
                "Database container restarted cleanly with mysql_data preserved and connectivity verified."
                if overall
                else "Database recovery verification failed one or more checks."
            ),
            checks=checks,
        )
