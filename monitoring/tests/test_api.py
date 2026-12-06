from fastapi.testclient import TestClient
from app.config import Settings
from app.main import create_app


def test_monitoring_api_health_and_status():
    app = create_app(Settings(auto_start_monitoring=False, docker_enabled=False, target_health_url=None))
    with TestClient(app) as client:
        assert client.get('/health').status_code == 200
        assert client.get('/monitoring/status').json()['is_running'] is False
        assert client.get('/metrics/prometheus').status_code == 200
