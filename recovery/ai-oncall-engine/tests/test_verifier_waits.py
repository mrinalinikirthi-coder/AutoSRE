"""A just-(re)started MySQL or app needs time: checks retry until healthy or the timeout."""

from __future__ import annotations

import verifier as verifier_module
from schemas import VerificationCheckResult
from verifier import RecoveryVerifier


class _Clock:
    """Fake time: sleep() advances monotonic() instantly."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class _Docker:
    def __init__(self, ready_after: int) -> None:
        self.calls, self.ready_after = 0, ready_after

    def exec_mysql_probe(self, service, project_name=None):
        self.calls += 1
        ok = self.calls > self.ready_after
        return {"reachable": ok, "exit_code": 0 if ok else 1, "output": "mysqld is alive" if ok else "can't connect"}


def _patch_time(monkeypatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr(verifier_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(verifier_module.time, "sleep", clock.sleep)
    return clock


def test_mysql_probe_waits_until_mysql_answers(test_config, monkeypatch):
    _patch_time(monkeypatch)
    docker = _Docker(ready_after=5)
    probe = RecoveryVerifier(test_config, docker).wait_for_mysql("db", wait_seconds=60)
    assert probe["reachable"] is True and docker.calls == 6


def test_mysql_probe_gives_up_after_timeout(test_config, monkeypatch):
    _patch_time(monkeypatch)
    probe = RecoveryVerifier(test_config, _Docker(ready_after=10_000)).wait_for_mysql("db", wait_seconds=10)
    assert probe["reachable"] is False and probe["waited_seconds"] >= 10


def _http(results):
    it = iter(results)

    def once(url):
        ok = next(it)
        return VerificationCheckResult(name="http_health_check", passed=ok, honest_assessment="",
                                       observed_state={"url": url})
    return once


def test_http_health_waits_for_the_app(test_config, monkeypatch):
    _patch_time(monkeypatch)
    v = RecoveryVerifier(test_config, _Docker(0))
    monkeypatch.setattr(v, "_http_health_once", _http([False, False, True]))
    assert v.verify_http_health("http://localhost:18080/", wait_seconds=60).passed is True


def test_http_health_fails_honestly_after_timeout(test_config, monkeypatch):
    _patch_time(monkeypatch)
    v = RecoveryVerifier(test_config, _Docker(0))
    monkeypatch.setattr(v, "_http_health_once", _http([False] * 100))
    r = v.verify_http_health("http://localhost:18080/", wait_seconds=9)
    assert r.passed is False and r.observed_state["waited_seconds"] >= 9


def test_probe_counts_access_denied_as_reachable(test_config):
    # A running MySQL answers `mysqladmin ping` with exit 0 but prints "Access denied"
    # when no credentials are given (observed live); exit code 0 means the server is up.
    from docker_manager import DockerManager

    class _Exec:
        exit_code = 0
        output = b"mysqladmin: connect to server at '127.0.0.1' failed\nerror: 'Access denied for user 'root'@'127.0.0.1' (using password: NO)'"

    class _Container:
        def exec_run(self, cmd, demux=False):
            assert cmd[:4] == ["mysqladmin", "ping", "-h", "127.0.0.1"]
            return _Exec()

    dm = DockerManager(test_config)
    dm.find_container = lambda name, project_name=None: _Container()
    assert dm.exec_mysql_probe("db")["reachable"] is True


def test_cpu_check_waits_for_jvm_startup_to_settle(test_config, monkeypatch):
    # Observed behaviour of a restarting JVM: high CPU while it boots, then it settles.
    _patch_time(monkeypatch)

    class _CpuDocker(_Docker):
        def __init__(self):
            super().__init__(0)
            self.readings = iter([180.0, 140.0, 95.0, 6.5])

        def get_container_cpu_percent(self, service, project_name=None):
            return next(self.readings)

        def inspect_container(self, service, project_name=None):
            return {"found": True, "status": "running", "running": True}

    v = RecoveryVerifier(test_config, _CpuDocker())
    report = v.verify_cpu_recovery("app", check_http=False)
    cpu_check = next(c for c in report.checks if c.name == "post_restart_cpu_check")
    assert cpu_check.passed and cpu_check.observed_state["samples"] == [180.0, 140.0, 95.0, 6.5]
    assert report.root_cause_proven_fixed is False


def test_cpu_check_fails_honestly_if_cpu_stays_high(test_config, monkeypatch):
    _patch_time(monkeypatch)

    class _HotDocker(_Docker):
        def get_container_cpu_percent(self, service, project_name=None):
            return 199.0

        def inspect_container(self, service, project_name=None):
            return {"found": True, "status": "running", "running": True}

    report = RecoveryVerifier(test_config, _HotDocker(0)).verify_cpu_recovery("app", check_http=False)
    assert report.overall_passed is False
