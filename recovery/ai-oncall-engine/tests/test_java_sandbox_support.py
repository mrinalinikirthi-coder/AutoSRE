"""Pieces that let a Java NPE be reproduced and verified on a host without a JDK."""

from __future__ import annotations

import subprocess
from dataclasses import replace

from docker_manager import DockerManager
from fault_reproduction import sandbox_fault_sql
from verifier import RecoveryVerifier


def test_fault_sql_exists_only_for_registered_java_scenarios():
    assert any("package_lpa = NULL" in s for s in sandbox_fault_sql("java_npe_package"))
    assert any("min_cgpa = NULL" in s for s in sandbox_fault_sql("java_npe_cgpa"))
    assert sandbox_fault_sql("mysql_connection_failure") == []


def test_sandbox_sql_is_refused_outside_a_sandbox(test_config):
    dm = DockerManager(test_config)
    res = dm.exec_sandbox_sql("db", "campus-pms-java-project", "placement_db", "u", "p", ["SELECT 1"])
    assert res["success"] is False and "restricted" in res["error"]


def test_maven_runs_in_docker_when_the_host_has_no_jdk(test_config, monkeypatch, tmp_path):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout="Tests run: 4, Failures: 0, Errors: 0, Skipped: 0\nBUILD SUCCESS", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    v = RecoveryVerifier(replace(test_config, maven_runner="docker"), docker_manager=None)
    result = v.run_maven_verification(tmp_path)
    assert result.passed and result.observed_state["runner"] == "docker"
    assert seen["cmd"][:3] == ["docker", "run", "--rm"] and "maven:3.9.6-eclipse-temurin-17" in seen["cmd"]
    assert seen["cmd"][-2:] == ["test", "-B"]
