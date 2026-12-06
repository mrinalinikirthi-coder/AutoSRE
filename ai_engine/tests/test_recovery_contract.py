"""Our proposals -> the Recovery Engine's request format, and its feedback -> ours.

The live check against the real Recovery Engine (its schema, capability registry
and handler preconditions) is the end-to-end run described in the README.
"""

import json
from dataclasses import replace

import pytest
from conftest import ROOT, load_sample
from fastapi.testclient import TestClient

from autosre_ai import dispatcher
from autosre_ai.analyzer import Analyzer
from autosre_ai.api import create_app
from autosre_ai.backends import RuleBackend
from autosre_ai.recovery_contract import SCENARIOS, to_recovery_request
from autosre_ai.schemas import IncidentReport, ProposalFeedback

TARGET_APP = ROOT.parent / "target-app"


def propose(settings, sample: str):
    report = IncidentReport.model_validate(load_sample(sample))
    return Analyzer(settings, RuleBackend()).analyze(report), report


@pytest.mark.parametrize("sample, scenario, capability, target", [
    ("01", "java_npe_package", "apply_known_code_patch", "app"),
    ("04", "java_npe_cgpa", "apply_known_code_patch", "app"),
    ("06", "sustained_high_cpu", "restart_app", "app"),
    ("07", "mysql_connection_failure", "restart_database", "db"),
])
def test_supported_scenarios_are_converted(settings, sample, scenario, capability, target):
    p, report = propose(settings, sample)
    req, why = to_recovery_request(p, report, settings)
    assert req is not None, why
    assert (req["scenario_type"], req["capability"], req["target_service"]) == (scenario, capability, target)
    assert req["error_signature"] == SCENARIOS[p.incident_type][1]
    assert req["proposal_id"] == f"{p.incident_id}--attempt-1"
    assert len(req["diagnosis"]) >= 5 and 0 <= req["confidence"] <= 1
    assert "incident_id" not in req  # first proposal: the Recovery Engine creates its own incident


@pytest.mark.parametrize("sample", ["01", "04"])
def test_code_patch_matches_the_real_source(settings, sample):
    p, report = propose(settings, sample)
    req, _ = to_recovery_request(p, report, settings)
    cp = req["code_patch"]
    assert cp["file_path"].startswith("src/main/java/")
    source = (TARGET_APP / cp["file_path"]).read_text(encoding="utf-8")
    assert cp["original_snippet"].strip() in source
    assert req["sandbox_test"]["path"].startswith("/") and req["verify_with_maven"] is True


def test_cpu_request_carries_measured_duration(settings):
    p, report = propose(settings, "06")
    req, _ = to_recovery_request(p, report, settings)
    assert req["evidence"]["cpu_percent"] >= 90
    assert req["evidence"]["cpu_duration_seconds"] >= 120


@pytest.mark.parametrize("sample", ["02", "03", "05", "08", "09"])
def test_unsupported_or_escalated_incidents_are_not_sent(settings, sample):
    p, report = propose(settings, sample)
    req, why = to_recovery_request(p, report, settings)
    assert req is None and why


def test_dispatch_sends_recovery_format(settings, monkeypatch):
    sent = {}

    class _Resp:
        status_code, ok = 200, True

        def json(self):
            return {"incident_id": "INC-REC-1", "state": "AWAITING_SANDBOX_APPROVAL"}

    import requests
    monkeypatch.setattr(requests, "post", lambda url, data, headers, timeout: sent.update(json.loads(data)) or _Resp())
    s = replace(settings, recovery_engine_url="http://recovery/recovery/proposals")
    p, report = propose(s, "07")
    res = dispatcher.dispatch(p, s, report, recovery_incident_id="INC-REC-1")
    assert res["sent"] is True
    assert sent["scenario_type"] == "mysql_connection_failure" and sent["incident_id"] == "INC-REC-1"


def recovery_feedback(our_id: str, stage: str, outcome: str, **extra) -> dict:
    # Shape of recovery/ai-oncall-engine/schemas.py FeedbackPayload
    return {"incident_id": "INC-REC-1", "proposal_id": f"{our_id}--attempt-1", "stage": stage,
            "outcome": outcome, "reason": "because", "attempt_number": 1, "max_attempts": 3,
            "can_retry": outcome not in ("closed", "recovered"), "details": {}, **extra}


@pytest.mark.parametrize("stage, outcome, details, want_stage, want_outcome, closed", [
    ("sandbox", "rejected", {"reviewer": "alice"}, "first_approval", "rejected", False),
    ("production", "rejected", {"reviewer": "alice"}, "final_approval", "rejected", False),
    ("sandbox", "closed", {"reviewer": "alice", "closed_by_human": True}, "first_approval", "rejected", True),
    ("sandbox", "sandbox_failed", {}, "sandbox_test", "failed", False),
    ("production", "verification_failed", {}, "production_verification", "failed", False),
    ("production", "closed", {}, "production_verification", "failed", True),
    ("production", "recovered", {}, "production_verification", "recovered", False),
])
def test_recovery_feedback_is_translated(stage, outcome, details, want_stage, want_outcome, closed):
    fb = ProposalFeedback.model_validate(recovery_feedback("INC9", stage, outcome, details=details))
    assert (fb.incident_id, fb.proposal_attempt, fb.recovery_incident_id) == ("INC9", 1, "INC-REC-1")
    assert (fb.stage, fb.outcome, fb.close_automatic_recovery) == (want_stage, want_outcome, closed)


def test_feedback_api_accepts_recovery_payloads(settings):
    client = TestClient(create_app(settings, RuleBackend()))
    incident = load_sample("07")
    assert client.post("/ai/incidents", json=incident).status_code == 200
    r = client.post("/ai/feedback", json=recovery_feedback(incident["incident_id"], "production", "recovered"))
    assert r.status_code == 200 and r.json()["status"] == "RESOLVED"

    other = load_sample("06")
    client.post("/ai/incidents", json=other)
    r = client.post("/ai/feedback", json=recovery_feedback(other["incident_id"], "sandbox", "rejected",
                                                            details={"reviewer": "alice"}))
    # restart_app was rejected and is the only safe action for sustained CPU -> escalate
    assert r.status_code == 200 and r.json()["status"] == "ESCALATED"
