"""FastAPI HTTP integration tests covering all /recovery/* and /health endpoints."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Dict, Optional

from api import create_app
from schemas import VerificationCheckResult


@dataclass
class SimpleASGIResponse:
    status_code: int
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))


class DirectASGITestClient:
    """Calls FastAPI's full ASGI stack in-process without opening loopback sockets."""

    def __init__(self, app: Any) -> None:
        self.app = app

    def request(self, method: str, path: str, json_body: Optional[Dict[str, Any]] = None) -> SimpleASGIResponse:
        raw_body = json.dumps(json_body).encode("utf-8") if json_body is not None else b""
        headers = [(b"host", b"testserver")]
        if json_body is not None:
            headers.append((b"content-type", b"application/json"))
            headers.append((b"content-length", str(len(raw_body)).encode("ascii")))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }

        request_sent = False
        status_code = 500
        chunks: list[bytes] = []

        async def receive() -> Dict[str, Any]:
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                return {"type": "http.request", "body": raw_body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message: Dict[str, Any]) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))

        coro = self.app(scope, receive, send)
        try:
            while True:
                coro.send(None)
        except StopIteration:
            pass

        return SimpleASGIResponse(status_code=status_code, body=b"".join(chunks))

    def get(self, path: str) -> SimpleASGIResponse:
        return self.request("GET", path)

    def post(self, path: str, json: Optional[Dict[str, Any]] = None) -> SimpleASGIResponse:
        return self.request("POST", path, json_body=json)


def test_api_end_to_end_lifecycle(monkeypatch, recovery_engine):
    monkeypatch.setattr(
        recovery_engine.verifier,
        "run_maven_verification",
        lambda repo_root, run_tests=True: VerificationCheckResult(
            name="maven_test",
            passed=True,
            honest_assessment="Maven tests passed.",
            observed_state={"returncode": 0},
        ),
    )

    monkeypatch.setattr(
        recovery_engine.verifier,
        "verify_http_health",
        lambda url=None, wait_seconds=None: VerificationCheckResult(
            name="http_health_check", passed=True, honest_assessment="fake sandbox HTTP 200", observed_state={"status_code": 200}
        ),
    )
    monkeypatch.setattr(
        recovery_engine.code_handler,
        "_request_sandbox_case",
        lambda base_url, test_spec, expect_failure: {"passed": True, "status_code": 500 if expect_failure else 200},
    )
    client = DirectASGITestClient(create_app(recovery_engine))

    # 1. Health check
    health_resp = client.get("/health")
    assert health_resp.status_code == 200
    assert health_resp.json()["status"] == "ok"
    assert "apply_known_code_patch" in health_resp.json()["allowed_capabilities"]

    # 2. Submit AI proposal
    proposal_payload = {
        "source": "ai-engine",
        "scenario_type": "java_npe_package",
        "error_signature": "StudentJobController.java:100:NullPointerException:getPackageLpa",
        "diagnosis": "Null packageLpa unboxing in StudentJobController.",
        "confidence": 0.96,
        "capability": "apply_known_code_patch",
        "target_service": "app",
        "code_patch": {
            "file_path": "src/main/java/com/placement/controller/StudentJobController.java",
            "original_snippet": "if (minPackage != null && j.getPackageLpa() < minPackage) {",
            "patched_snippet": "if (minPackage != null && (j.getPackageLpa() == null || j.getPackageLpa() < minPackage)) {",
            "line_hint": 100,
        },
        "sandbox_test": {
            "method": "POST", "path": "/test/package", "request_json": {"studentId": 1},
            "failure_status_codes": [500], "expected_status_codes": [200]
        },
        "verify_with_maven": True,
    }
    post_resp = client.post("/recovery/proposals", json=proposal_payload)
    assert post_resp.status_code == 200
    inc_data = post_resp.json()
    inc_id = inc_data["incident_id"]
    prop_id = inc_data["active_proposal_id"]
    assert inc_data["state"] == "AWAITING_SANDBOX_APPROVAL"

    # 3. Inspect incident
    get_resp = client.get(f"/recovery/incidents/{inc_id}")
    assert get_resp.status_code == 200
    assert get_resp.json()["incident_id"] == inc_id

    # 4. Stage 1 approval (sandbox)
    sb_resp = client.post(
        "/recovery/approvals",
        json={
            "incident_id": inc_id,
            "proposal_id": prop_id,
            "stage": "sandbox",
            "decision": "approved",
            "reviewer": "yogesh",
        },
    )
    assert sb_resp.status_code == 200
    assert sb_resp.json()["state"] == "AWAITING_PRODUCTION_APPROVAL"

    # 5. Stage 2 approval (production)
    prod_resp = client.post(
        "/recovery/approvals",
        json={
            "incident_id": inc_id,
            "proposal_id": prop_id,
            "stage": "production",
            "decision": "approved",
            "reviewer": "yogesh",
        },
    )
    assert prod_resp.status_code == 200
    assert prod_resp.json()["state"] == "RECOVERED"

    # 6. External feedback endpoint
    fb_resp = client.post(
        "/recovery/feedback",
        json={
            "incident_id": inc_id,
            "proposal_id": prop_id,
            "stage": "production",
            "outcome": "recovered",
            "reason": "Confirmed by AI monitor",
            "attempt_number": 1,
            "max_attempts": 3,
            "can_retry": False,
        },
    )
    assert fb_resp.status_code == 200
    assert fb_resp.json()["recorded"] is True


def test_api_rejects_disallowed_capability_with_400(recovery_engine):
    client = DirectASGITestClient(create_app(recovery_engine))
    resp = client.post(
        "/recovery/proposals",
        json={
            "scenario_type": "java_npe_package",
            "error_signature": "BAD-1",
            "diagnosis": "Run bash",
            "capability": "bash_exec",
        },
    )
    assert resp.status_code == 400
    assert "CapabilityRegistry" in resp.json()["detail"]
