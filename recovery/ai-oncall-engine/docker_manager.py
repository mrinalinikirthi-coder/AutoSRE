"""Controlled Docker SDK and Compose wrapper (AI never gets raw Docker access)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import docker
    from docker.errors import DockerException, NotFound
except ImportError:  # Allows unit tests with FakeDockerManager when SDK is not installed.
    docker = None  # type: ignore[assignment]

    class DockerException(Exception):
        pass

    class NotFound(Exception):
        pass

from config import RecoveryConfig


class DockerManager:
    """Safe, allowlisted Docker operations for Campus-PMS containers."""

    def __init__(self, config: RecoveryConfig, client: Optional[Any] = None) -> None:
        self.config = config
        self._client = client

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        if docker is None:
            raise RuntimeError("Docker SDK is not installed. Run: pip install -r requirements.txt")
        self._client = docker.from_env()
        return self._client

    def is_available(self) -> Tuple[bool, str]:
        """Check whether the Docker daemon is reachable."""
        try:
            client = self._get_client()
            client.ping()
            return True, "Docker daemon reachable."
        except Exception as exc:
            return False, f"Docker daemon unavailable: {exc}"

    def find_container(self, service_name: str, project_name: Optional[str] = None) -> Optional[Any]:
        """Locate a container by compose service label or container name."""
        client = self._get_client()
        filters: Dict[str, Any] = {"label": [f"com.docker.compose.service={service_name}"]}
        if project_name:
            filters["label"].append(f"com.docker.compose.project={project_name}")

        matches = client.containers.list(all=True, filters=filters)
        if matches:
            return matches[0]

        # Fallback: direct container name match when project_name is not specified
        if not project_name:
            try:
                return client.containers.get(service_name)
            except NotFound:
                pass
            for container in client.containers.list(all=True):
                if service_name in (container.name or ""):
                    return container
        return None

    def inspect_container(self, service_name: str, project_name: Optional[str] = None) -> Dict[str, Any]:
        """Inspect container state, health, restart count, mounts, and recent logs."""
        try:
            container = self.find_container(service_name, project_name=project_name)
            if container is None:
                return {
                    "found": False,
                    "service": service_name,
                    "status": "not_found",
                    "health": "unknown",
                    "error": f"No container found for service '{service_name}'.",
                }

            container.reload()
            attrs = container.attrs or {}
            state = attrs.get("State", {})
            health = state.get("Health", {}).get("Status", "none")
            mounts = [
                {
                    "type": m.get("Type"),
                    "name": m.get("Name"),
                    "source": m.get("Source"),
                    "destination": m.get("Destination"),
                }
                for m in attrs.get("Mounts", [])
            ]
            logs_raw = container.logs(tail=40)
            recent_logs = (
                logs_raw.decode("utf-8", errors="replace")
                if isinstance(logs_raw, (bytes, bytearray))
                else str(logs_raw)
            )
            return {
                "found": True,
                "service": service_name,
                "container_id": container.short_id,
                "container_name": container.name,
                "status": container.status,
                "running": bool(state.get("Running", container.status == "running")),
                "health": health,
                "restart_count": attrs.get("RestartCount", 0),
                "mounts": mounts,
                "recent_logs": recent_logs,
            }
        except DockerException as exc:
            return {
                "found": False,
                "service": service_name,
                "status": "docker_error",
                "health": "unknown",
                "error": str(exc),
            }
        except Exception as exc:
            return {
                "found": False,
                "service": service_name,
                "status": "error",
                "health": "unknown",
                "error": str(exc),
            }

    def get_container_cpu_percent(self, service_name: str, project_name: Optional[str] = None) -> Optional[float]:
        """Compute instantaneous container CPU percentage from Docker stats."""
        container = self.find_container(service_name, project_name=project_name)
        if container is None:
            return None
        stats = container.stats(stream=False)
        cpu_stats = stats.get("cpu_stats", {})
        precpu_stats = stats.get("precpu_stats", {})

        cpu_delta = cpu_stats.get("cpu_usage", {}).get("total_usage", 0) - precpu_stats.get("cpu_usage", {}).get("total_usage", 0)
        system_delta = cpu_stats.get("system_cpu_usage", 0) - precpu_stats.get("system_cpu_usage", 0)
        online_cpus = cpu_stats.get("online_cpus") or len(cpu_stats.get("cpu_usage", {}).get("percpu_usage", []) or [1])

        if system_delta > 0 and cpu_delta >= 0:
            return round((cpu_delta / system_delta) * online_cpus * 100.0, 2)
        return 0.0

    def check_preserved_volumes(self) -> Dict[str, Any]:
        """Verify that production volumes (mysql_data, campus_uploads) remain intact."""
        try:
            client = self._get_client()
            existing = {v.name for v in client.volumes.list()}
            details: Dict[str, bool] = {}
            for vol_name in self.config.preserved_volumes:
                # Compose may prefix volumes as <project>_<vol_name>
                details[vol_name] = any(name == vol_name or name.endswith(f"_{vol_name}") for name in existing)
            return {"docker_reachable": True, "volumes": details}
        except Exception as exc:
            return {"docker_reachable": False, "error": str(exc), "volumes": {}}

    def restart_service(self, service_name: str, project_name: Optional[str] = None, timeout: int = 20) -> Dict[str, Any]:
        """Restart ONLY the specified service container (never touches volumes)."""
        if service_name not in {self.config.app_service, self.config.db_service}:
            return {
                "success": False,
                "service": service_name,
                "error": f"Refused to restart unapproved service '{service_name}'.",
            }

        container = self.find_container(service_name, project_name=project_name)
        if container is None:
            return {
                "success": False,
                "service": service_name,
                "error": f"Container for service '{service_name}' not found.",
            }

        container.restart(timeout=timeout)
        container.reload()
        state = (container.attrs or {}).get("State", {})
        return {
            "success": container.status == "running",
            "service": service_name,
            "container_id": container.short_id,
            "container_name": container.name,
            "resulting_status": container.status,
            "resulting_health": state.get("Health", {}).get("Status", "none"),
        }

    def exec_mysql_probe(self, service_name: Optional[str] = None, project_name: Optional[str] = None) -> Dict[str, Any]:
        """Run a read-only mysqladmin ping inside the DB container."""
        target = service_name or self.config.db_service
        container = self.find_container(target, project_name=project_name)
        if container is None:
            return {"reachable": False, "error": f"DB container '{target}' not found."}
        try:
            exec_res = container.exec_run(["mysqladmin", "ping", "-h", "127.0.0.1"], demux=False)
            exit_code = getattr(exec_res, "exit_code", exec_res[0] if isinstance(exec_res, tuple) else 1)
            raw_out = getattr(exec_res, "output", exec_res[1] if isinstance(exec_res, tuple) else b"")
            output = raw_out.decode("utf-8", errors="replace") if isinstance(raw_out, (bytes, bytearray)) else str(raw_out)
            return {
                # mysqladmin ping exits 0 whenever the server is up, even when it prints
                # "Access denied" (no credentials are passed here), so the exit code decides.
                "reachable": exit_code == 0,
                "exit_code": exit_code,
                "output": output.strip(),
            }
        except Exception as exc:
            return {"reachable": False, "error": str(exc)}


    def wait_for_quiet_logs(self, service_name: str, project_name: Optional[str] = None,
                            quiet_seconds: float = 10.0, max_seconds: float = 180.0) -> Dict[str, Any]:
        """Wait until a container has logged nothing new for `quiet_seconds` (it finished starting up).

        A fresh Campus PMS answers HTTP while it is still seeding its database; stopping
        MySQL during that window crashes the app instead of reproducing a DB outage.
        """
        import time

        container = self.find_container(service_name, project_name=project_name)
        if container is None:
            return {"settled": False, "error": f"Container '{service_name}' not found."}
        start = last_change = time.monotonic()
        last_size = -1
        while True:
            try:
                container.reload()
                if container.status != "running":
                    return {"settled": False, "status": container.status,
                            "waited_seconds": round(time.monotonic() - start, 1)}
                size = len(container.logs())
            except Exception as exc:
                return {"settled": False, "error": str(exc)}
            now = time.monotonic()
            if size != last_size:
                last_size, last_change = size, now
            elif now - last_change >= quiet_seconds:
                return {"settled": True, "waited_seconds": round(now - start, 1)}
            if now - start >= max_seconds:
                return {"settled": False, "waited_seconds": round(now - start, 1),
                        "error": f"Still logging after {max_seconds:.0f}s."}
            time.sleep(2)

    def deploy_app_image(self, compose_file: Path, project_name: str, timeout: int = 600) -> Dict[str, Any]:
        """Build the app image and recreate ONLY the app service (DB/volumes untouched)."""
        build_ok, build_output = self.run_compose(
            ["build", self.config.app_service], compose_file, project_name, timeout=timeout
        )
        if not build_ok:
            return {"success": False, "stage": "build", "output": build_output}
        up_ok, up_output = self.run_compose(
            ["up", "-d", "--no-deps", self.config.app_service],
            compose_file, project_name, timeout=timeout
        )
        return {
            "success": up_ok,
            "stage": "deploy" if up_ok else "recreate", 
            "build_output": build_output[-4000:],
            "deploy_output": up_output[-4000:],
            "service": self.config.app_service,
            "database_service_touched": False,
        }

    def exec_sandbox_sql(self, service_name: str, project_name: str, database: str,
                         username: str, password: str, statements: list[str]) -> Dict[str, Any]:
        """Run SQL in a sandbox database container. Refused for any non-sandbox project."""
        if service_name != self.config.db_service or not project_name.startswith(f"{self.config.sandbox_project_prefix}_"):
            return {"success": False, "error": "SQL execution is restricted to an AutoSRE sandbox database."}
        container = self.find_container(service_name, project_name=project_name)
        if container is None or container.status != "running":
            return {"success": False, "error": "Sandbox database container is not running."}
        try:
            result = container.exec_run(
                ["mysql", f"-u{username}", f"-p{password}", database, "-e", "; ".join(statements)],
                demux=False,
            )
            code = getattr(result, "exit_code", result[0] if isinstance(result, tuple) else 1)
            raw = getattr(result, "output", result[1] if isinstance(result, tuple) else b"")
            output = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
            return {"success": code == 0, "exit_code": code, "statements": statements,
                    "output": output.replace("mysql: [Warning] Using a password on the command line interface can be insecure.", "").strip()}
        except Exception as exc:
            return {"success": False, "error": str(exc), "statements": statements}

    def start_sandbox_cpu_load(self, service_name: str, project_name: str) -> Dict[str, Any]:
        """Start a bounded, disposable CPU loop inside the sandbox app container only."""
        if service_name != self.config.app_service or not project_name.startswith(self.config.sandbox_project_prefix):
            return {"success": False, "error": "CPU stress is restricted to an AutoSRE sandbox app."}
        container = self.find_container(service_name, project_name=project_name)
        if container is None or container.status != "running":
            return {"success": False, "error": "Sandbox app container is not running."}
        try:
            result = container.exec_run(
                ["sh", "-c", "(while :; do :; done) >/dev/null 2>&1 & echo $! > /tmp/autosre_cpu.pid"],
                detach=False,
            )
            code = getattr(result, "exit_code", result[0] if isinstance(result, tuple) else 1)
            return {"success": code == 0, "exit_code": code, "note": "Disposable sandbox-only CPU loop started; restarting sandbox app terminates it."}
        except Exception as exc:
            return {"success": False, "error": str(exc)}

    def cleanup_sandbox_project(self, compose_file: Path, project_name: str) -> Tuple[bool, str]:
        """Remove containers, network AND volumes only for a generated sandbox project."""
        if not project_name.startswith(f"{self.config.sandbox_project_prefix}_"):
            return False, "Refused cleanup: project name is not an AutoSRE sandbox."
        cmd = ["docker", "compose", "-f", str(compose_file), "-p", project_name,
               "down", "--volumes", "--remove-orphans"]
        try:
            proc = subprocess.run(cmd, cwd=str(compose_file.parent), capture_output=True,
                                  text=True, timeout=120)
            output = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
            return proc.returncode == 0, output.strip()
        except Exception as exc:
            return False, f"Sandbox cleanup failed: {exc}"

    def run_compose(
        self,
        args: List[str],
        compose_file: Path,
        project_name: str,
        cwd: Optional[Path] = None,
        timeout: int = 120,
    ) -> Tuple[bool, str]:
        """Execute a strictly allowlisted docker compose subcommand (never allows -v)."""
        allowed_subcommands = {"up", "down", "restart", "stop", "ps", "logs", "build"}
        if not args or args[0] not in allowed_subcommands:
            return False, f"Disallowed docker compose subcommand: {args}"
        if "-v" in args or "--volumes" in args:
            return False, "Passing -v/--volumes to docker compose is strictly forbidden."

        cmd = [
            "docker",
            "compose",
            "-f",
            str(compose_file),
            "-p",
            project_name,
            *args,
        ]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(cwd or compose_file.parent),
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            combined = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
            return proc.returncode == 0, combined.strip()
        except FileNotFoundError:
            return False, "Docker CLI not found on PATH."
        except Exception as exc:
            return False, f"docker compose failed: {exc}"
