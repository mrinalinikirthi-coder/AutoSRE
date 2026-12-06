"""Handler for Scenario 1 & 2: Java NPE / source code patch recovery."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlsplit

import httpx

from config import RecoveryConfig
from fault_reproduction import SANDBOX_FAULTS, sandbox_fault_sql
from sandbox_manager import SandboxManager
from verifier import RecoveryVerifier


class CodePatchHandler:
    """Applies, sandbox-tests, and verifies targeted Java source code patches."""

    def __init__(
        self,
        config: RecoveryConfig,
        sandbox_manager: SandboxManager,
        verifier: RecoveryVerifier,
    ) -> None:
        self.config = config
        self.sandbox_manager = sandbox_manager
        self.verifier = verifier

    def check_preconditions(self, proposal: Dict[str, Any]) -> Tuple[bool, str]:
        """Verify original_snippet actually exists in the target file before accepting."""
        code_patch = proposal.get("code_patch")
        if not code_patch:
            return False, "Missing code_patch payload."
        if not proposal.get("parameters", {}).get("verify_with_maven", True):
            return False, "Java patch proposals must keep verify_with_maven=true for the hackathon sandbox/build check."

        target = (self.config.campus_pms_root / code_patch["file_path"]).resolve()
        if not target.exists():
            return False, f"Target file not found: {code_patch['file_path']}"

        content = target.read_text(encoding="utf-8").replace("\r\n", "\n")
        orig = code_patch["original_snippet"].replace("\r\n", "\n").strip()
        if orig in content:
            return True, "Original code snippet verified in target file."

        # Line-by-line whitespace-tolerant check
        orig_lines = [line.strip() for line in orig.splitlines() if line.strip()]
        file_lines = content.splitlines()
        for idx in range(len(file_lines) - len(orig_lines) + 1):
            if [file_lines[idx + j].strip() for j in range(len(orig_lines))] == orig_lines:
                return True, "Original code snippet verified in target file (whitespace-normalized)."

        return False, f"Original snippet not found in '{code_patch['file_path']}'."

    _CSRF = re.compile(r'name="_csrf"\s+value="([^"]+)"')

    def _login(self, client: httpx.Client, base_url: str) -> Optional[str]:
        """Sign in through the app's form login. Returns an error message, or None when signed in."""
        try:
            page = client.get(base_url.rstrip("/") + "/login")
            token = self._CSRF.search(page.text)
            form = {"email": self.config.app_login_email, "password": self.config.app_login_password}
            if token:
                form["_csrf"] = token.group(1)
            resp = client.post(base_url.rstrip("/") + "/login", data=form)
        except Exception as exc:
            return f"Login request failed: {exc}"
        location = resp.headers.get("location", "")
        if resp.status_code not in (302, 303) or "/login" in location:
            return f"Login as {self.config.app_login_email} failed (status {resp.status_code}, redirect '{location}')."
        return None

    def _request_sandbox_case(self, base_url: str, test_spec: Dict[str, Any], expect_failure: bool) -> Dict[str, Any]:
        """Run the same supplied request before/after patch and compare expected status.

        Campus PMS pages need a signed-in user, so the request is sent in a session that
        first signs in; without it every page answers 302 to /login.
        """
        expected = test_spec.get("failure_status_codes", [500]) if expect_failure else test_spec.get("expected_status_codes", [200])
        try:
            with httpx.Client(timeout=20.0, follow_redirects=False) as client:
                login_error = self._login(client, base_url)
                if login_error:
                    return {"passed": False, "error": login_error, "expected_status_codes": expected}
                response = client.request(
                    method=test_spec.get("method", "POST"),
                    url=base_url.rstrip("/") + test_spec["path"],
                    params=test_spec.get("query_params") or None,
                    json=test_spec.get("request_json"),
                    headers=test_spec.get("headers") or None,
                )
            passed = response.status_code in expected
            return {
                "passed": passed,
                "signed_in_as": self.config.app_login_email,
                "status_code": response.status_code,
                "expected_status_codes": expected,
                "response_excerpt": response.text[:300],
            }
        except Exception as exc:
            return {"passed": False, "error": str(exc), "expected_status_codes": expected}

    def _wait_until_ready(self, sandbox_info: Dict[str, Any], wait_seconds: float) -> Dict[str, Any]:
        """HTTP health, then quiet logs: the app answers HTTP while it is still seeding its database."""
        url = f"http://localhost:{sandbox_info['sandbox_app_port']}/"
        health = self.verifier.verify_http_health(url, wait_seconds=wait_seconds)
        if not health.passed:
            return {"ready": False, "health": health.model_dump()}
        settled = self.sandbox_manager.docker_manager.wait_for_quiet_logs(
            self.config.app_service, project_name=sandbox_info["project_name"])
        return {"ready": bool(settled.get("settled")), "health": health.model_dump(), "settled": settled}

    def run_sandbox(self, incident_id: str, proposal: Dict[str, Any]) -> Dict[str, Any]:
        """Clone repo into isolated sandbox, apply patch, generate diff, and run Maven verification."""
        code_patch = proposal["code_patch"]
        test_spec = proposal.get("parameters", {}).get("sandbox_test")
        if not test_spec:
            return {"passed": False, "error": "Missing sandbox_test; refusing to claim Java NPE reproduction without a concrete request."}
        sandbox_info = self.sandbox_manager.create_sandbox(incident_id)
        try:
            sb_repo = Path(sandbox_info["repo_path"])
            compose_file = Path(sandbox_info["compose_file"])
            project_name = sandbox_info["project_name"]
            baseline_ok, baseline_output = self.sandbox_manager.docker_manager.run_compose(
                ["up", "-d", "--build", self.config.db_service, self.config.app_service],
                compose_file=compose_file, project_name=project_name, timeout=600,
            )
            if not baseline_ok:
                return {"passed": False, "sandbox_id": sandbox_info["sandbox_id"],
                        "error": "Could not boot unpatched baseline app for failure reproduction.",
                        "compose_output": baseline_output[-3000:]}
            ready = self._wait_until_ready(sandbox_info, wait_seconds=max(300, self.config.health_timeout_seconds))
            if not ready["ready"]:
                return {"passed": False, "sandbox_id": sandbox_info["sandbox_id"],
                        "error": "Unpatched sandbox app never finished starting.", "baseline_startup": ready}
            fault = None
            statements = sandbox_fault_sql(proposal.get("scenario_type", ""))
            if statements:
                creds = sandbox_info["sandbox_db_credentials"]
                fault = self.sandbox_manager.docker_manager.exec_sandbox_sql(
                    self.config.db_service, project_name, creds["database"], creds["username"],
                    creds["password"], statements)
                fault["description"] = SANDBOX_FAULTS[proposal["scenario_type"]]["description"]
                if not fault.get("success"):
                    return {"passed": False, "sandbox_id": sandbox_info["sandbox_id"],
                            "error": "Could not recreate the failing data in the sandbox database.",
                            "fault_reproduction": fault}
            baseline_case = self._request_sandbox_case(
                f"http://localhost:{sandbox_info['sandbox_app_port']}", test_spec, expect_failure=True
            )
            baseline_case["fault_reproduction"] = fault
            if not baseline_case.get("passed"):
                return {"passed": False, "sandbox_id": sandbox_info["sandbox_id"],
                        "error": "The supplied request did not reproduce the expected pre-patch failure status.",
                        "baseline_test": baseline_case}

            applied, diff_or_err = self.sandbox_manager.apply_snippet_patch(
                sb_repo,
                code_patch["file_path"],
                code_patch["original_snippet"],
                code_patch["patched_snippet"],
            )
            if not applied:
                return {
                    "passed": False,
                    "sandbox_id": sandbox_info["sandbox_id"],
                    "error": diff_or_err,
                    "diff": "",
                }

            run_maven = bool(proposal.get("parameters", {}).get("verify_with_maven", True))
            report = self.verifier.verify_code_patch(
                repo_root=sb_repo,
                file_rel_path=code_patch["file_path"],
                patched_snippet=code_patch["patched_snippet"],
                run_maven=run_maven,
                check_http=False,
            )
            if not report.overall_passed:
                return {
                    "passed": False,
                    "sandbox_id": sandbox_info["sandbox_id"],
                    "error": "Patched source did not pass file/Maven verification.",
                    "verification": report.model_dump(),
                }
            # Rebuild/recreate only the sandbox app after the exact failure was reproduced.
            build_ok, build_output = self.sandbox_manager.docker_manager.run_compose(
                ["up", "-d", "--build", "--no-deps", self.config.app_service],
                compose_file=Path(sandbox_info["compose_file"]),
                project_name=sandbox_info["project_name"],
                timeout=600,
            )
            if not build_ok:
                return {
                    "passed": False,
                    "sandbox_id": sandbox_info["sandbox_id"],
                    "error": "Sandbox application failed to build/start after patch.",
                    "compose_output": build_output[-4000:],
                    "verification": report.model_dump(),
                }
            sandbox_health = self.verifier.verify_http_health(
                f"http://localhost:{sandbox_info['sandbox_app_port']}/",
                wait_seconds=max(180, self.config.health_timeout_seconds),
            )
            recovered_case = self._request_sandbox_case(
                f"http://localhost:{sandbox_info['sandbox_app_port']}", test_spec, expect_failure=False
            )
            return {
                "passed": report.overall_passed and sandbox_health.passed and recovered_case.get("passed", False),
                "sandbox_id": sandbox_info["sandbox_id"],
                "project_name": sandbox_info["project_name"],
                "isolated_network": sandbox_info["sandbox_network"],
                "isolated_volumes": sandbox_info["sandbox_volumes"],
                "diff": diff_or_err,
                "verification": report.model_dump(),
                "sandbox_build_output": build_output[-4000:],
                "sandbox_startup_check": sandbox_health.model_dump(),
                "baseline_failure_reproduction": baseline_case,
                "post_patch_functional_test": recovered_case,
                "test_scope": "Same scenario-specific HTTP request must fail before the patch and return an expected success status after the patch.",
            }
        finally:
            self.sandbox_manager.cleanup_sandbox(sandbox_info)

    def execute_production(self, proposal: Dict[str, Any]) -> Dict[str, Any]:
        """Apply approved patch, test, rebuild/redeploy app only, and rollback on failure."""
        code_patch = proposal["code_patch"]
        target = (self.config.campus_pms_root / code_patch["file_path"]).resolve()
        try:
            target.relative_to(self.config.campus_pms_root.resolve())
        except ValueError:
            return {"success": False, "error": "Patch path escapes Campus PMS root."}
        if not target.exists():
            return {"success": False, "error": f"Target file not found: {target}"}

        original_bytes = target.read_bytes()
        applied, diff_or_err = self.sandbox_manager.apply_snippet_patch(
            self.config.campus_pms_root,
            code_patch["file_path"],
            code_patch["original_snippet"],
            code_patch["patched_snippet"],
        )
        if not applied:
            return {"success": False, "error": diff_or_err, "diff": ""}

        run_maven = bool(proposal.get("parameters", {}).get("verify_with_maven", True))
        source_report = self.verifier.verify_code_patch(
            repo_root=self.config.campus_pms_root,
            file_rel_path=code_patch["file_path"],
            patched_snippet=code_patch["patched_snippet"],
            run_maven=run_maven,
            check_http=False,
        )
        if not source_report.overall_passed:
            target.write_bytes(original_bytes)
            return {
                "success": False,
                "error": "Source verification failed; original source file restored. Production image was not rebuilt.",
                "diff": diff_or_err,
                "verification": source_report.model_dump(),
                "rollback": {"source_restored": True, "image_redeploy_attempted": False},
            }

        deploy = self.sandbox_manager.docker_manager.deploy_app_image(
            self.config.compose_file,
            project_name=self.config.compose_project_name,
            timeout=600,
        )
        if deploy.get("success"):
            health = self.verifier.verify_http_health(wait_seconds=max(180, self.config.health_timeout_seconds))
            deploy["production_health_check"] = health.model_dump()
            if health.passed:
                # Replay the request that failed (read-only GET in the registered scenarios)
                # against the running app: this is what shows the root cause is fixed.
                test_spec = proposal.get("parameters", {}).get("sandbox_test")
                functional = None
                if test_spec and test_spec.get("method", "POST") == "GET":
                    base = urlsplit(self.config.health_check_url)
                    functional = self._request_sandbox_case(f"{base.scheme}://{base.netloc}", test_spec, expect_failure=False)
                proven = bool(functional and functional.get("passed"))
                checks = [health.model_dump()]
                if functional is not None:
                    checks.append({
                        "name": "production_functional_replay",
                        "passed": proven,
                        "honest_assessment": (
                            f"{test_spec['method']} {test_spec['path']} now returns {functional.get('status_code')} on the running app."
                            if proven else
                            f"{test_spec['method']} {test_spec['path']} still fails on the running app: {functional.get('status_code') or functional.get('error')}."),
                        "observed_state": functional,
                    })
                return {
                    "success": True,
                    "diff": diff_or_err,
                    "source_verification": source_report.model_dump(),
                    "deployment": deploy,
                    "verification": {
                        "overall_passed": True,
                        "root_cause_proven_fixed": proven,
                        "summary": (
                            "Patched source passed Maven checks, the app-only image was rebuilt and redeployed, and the request that failed now succeeds on the running app."
                            if proven else
                            "Patched source passed Maven checks and the app-only image rebuild/redeploy succeeded, but the original failing request was not shown to succeed on the running app."),
                        "checks": checks,
                    },
                }

        # Roll back source and rebuild/redeploy the previous application code.
        target.write_bytes(original_bytes)
        rollback_deploy = self.sandbox_manager.docker_manager.deploy_app_image(
            self.config.compose_file,
            project_name=self.config.compose_project_name,
            timeout=600,
        )
        rollback_health = self.verifier.verify_http_health() if rollback_deploy.get("success") else None
        rollback_ok = bool(rollback_deploy.get("success") and rollback_health and rollback_health.passed)
        return {
            "success": False,
            "error": "Patched deployment or post-deployment health verification failed. Original source was restored and rollback redeployment was attempted.",
            "diff": diff_or_err,
            "source_verification": source_report.model_dump(),
            "deployment": deploy,
            "rollback": {
                "source_restored": True,
                "redeployment": rollback_deploy,
                "health_check": rollback_health.model_dump() if rollback_health else None,
                "rollback_verified": rollback_ok,
            },
            "verification": {
                "overall_passed": False,
                "root_cause_proven_fixed": False,
                "summary": "Recovery was not reported as successful. See deployment and rollback results.",
                "checks": [],
            },
        }
