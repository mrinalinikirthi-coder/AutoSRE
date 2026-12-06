"""Tests for SandboxManager isolation (network, ports, volumes, creds) and Docker safety."""

from __future__ import annotations

from pathlib import Path

import yaml

from docker_manager import DockerManager
from sandbox_manager import SandboxManager


def test_sandbox_uses_separate_network_volumes_ports_and_creds(test_config, fake_docker):
    sb_mgr = SandboxManager(test_config, fake_docker)
    sb = sb_mgr.create_sandbox("INC-TEST01")
    try:
        compose_path = Path(sb["compose_file"])
        assert compose_path.exists()
        data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))

        # Separate ports
        assert f"{test_config.sandbox_port}:8080" in data["services"]["app"]["ports"]
        assert f"{test_config.sandbox_db_port}:3306" in data["services"]["db"]["ports"]

        # Separate volumes (NEVER mysql_data or campus_uploads)
        vol_keys = set(data["volumes"].keys())
        assert "mysql_data" not in vol_keys
        assert "campus_uploads" not in vol_keys
        assert all(k.startswith("sb_") for k in vol_keys)

        # Separate network
        net_keys = list(data["networks"].keys())
        assert len(net_keys) == 1
        assert net_keys[0].startswith("autosre_sb_net_")

        # Separate test DB credentials
        db_env = data["services"]["db"]["environment"]
        assert db_env["MYSQL_DATABASE"] == "placement_sandbox_db"
        assert db_env["MYSQL_USER"] == "sandbox_user"
    finally:
        sb_mgr.cleanup_sandbox(sb)


def test_docker_manager_blocks_compose_down_minus_v(test_config):
    mgr = DockerManager(test_config)
    ok, msg = mgr.run_compose(
        ["down", "-v"],
        compose_file=test_config.compose_file,
        project_name="prod",
    )
    assert ok is False
    assert "-v/--volumes" in msg

    ok2, msg2 = mgr.run_compose(
        ["exec", "db", "rm", "-rf"],
        compose_file=test_config.compose_file,
        project_name="prod",
    )
    assert ok2 is False
    assert "Disallowed" in msg2
