from app.collectors.docker_observer import DockerObserver


def test_docker_cpu_percentage_calculation():
    stats = {
        "cpu_stats": {"cpu_usage": {"total_usage": 300}, "system_cpu_usage": 1000, "online_cpus": 2},
        "precpu_stats": {"cpu_usage": {"total_usage": 100}, "system_cpu_usage": 500},
    }
    assert DockerObserver._cpu_percent(stats) == 80.0


def test_invalid_docker_cpu_stats_return_none():
    assert DockerObserver._cpu_percent({}) is None
