"""Hand-off to the (mock) Recovery Engine, and dataset consistency."""

import json
from dataclasses import replace

from conftest import load_sample
from fastapi.testclient import TestClient

import mock_recovery_engine
from autosre_ai import dispatcher
from autosre_ai.analyzer import Analyzer
from autosre_ai.backends import RuleBackend
from autosre_ai.schemas import IncidentReport


def test_dispatch_posts_to_mock_recovery_engine(settings, monkeypatch):
    mock = TestClient(mock_recovery_engine.app)
    monkeypatch.setattr(mock_recovery_engine, "RECEIVED", settings.outbox_dir / "mock_received")

    class _Resp:
        def __init__(self, r):
            self.status_code, self.ok, self._r = r.status_code, r.status_code < 400, r

        def json(self):
            return self._r.json()

    def fake_post(url, data, headers, timeout):
        return _Resp(mock.post("/recovery/proposals", content=data, headers=headers))

    import requests
    monkeypatch.setattr(requests, "post", fake_post)
    s = replace(settings, recovery_engine_url="http://mock/recovery/proposals", recovery_contract="native")
    for prefix, action in [("01", "apply_known_code_patch"), ("06", "restart_app"), ("07", "restart_database")]:
        p = Analyzer(s, RuleBackend()).analyze(IncidentReport.model_validate(load_sample(prefix)))
        res = dispatcher.dispatch(p, s)
        assert res["sent"] is True, res
        assert res["response"]["recovery_status"] == "AWAITING_FIRST_APPROVAL"
        assert res["response"]["proposed_action"]["action"] == action


def test_escalations_not_sent_when_send_all_disabled(settings):
    s = replace(settings, recovery_engine_url="http://should-not-be-called", send_all_decisions=False,
                recovery_contract="native")
    p = Analyzer(s, RuleBackend()).analyze(IncidentReport.model_validate(load_sample("09")))
    res = dispatcher.dispatch(p, s)
    assert res["sent"] is False and "ESCALATE_TO_HUMAN" in res["note"]


def test_escalations_sent_with_suggested_fix(settings, monkeypatch):
    from fastapi.testclient import TestClient

    import mock_recovery_engine

    mock = TestClient(mock_recovery_engine.app)

    class _Resp:
        def __init__(self, r):
            self.status_code, self.ok, self._r = r.status_code, r.status_code < 400, r

        def json(self):
            return self._r.json()

    import requests
    monkeypatch.setattr(requests, "post", lambda url, data, headers, timeout:
                        _Resp(mock.post("/recovery/proposals", content=data, headers=headers)))
    s = replace(settings, recovery_engine_url="http://mock/recovery/proposals", send_all_decisions=True,
                recovery_contract="native")
    for prefix, status in [("09", "NEEDS_HUMAN"), ("08", "NO_ACTION_MONITORING")]:
        p = Analyzer(s, RuleBackend()).analyze(IncidentReport.model_validate(load_sample(prefix)))
        assert p.proposed_action is None and p.suggested_fix.steps
        res = dispatcher.dispatch(p, s)
        assert res["sent"] is True, res
        assert res["response"]["recovery_status"] == status


def test_every_incident_type_has_a_suggested_fix():
    from autosre_ai.catalog import CATALOG
    from autosre_ai.fixes import _FIXES

    assert set(_FIXES) == set(CATALOG)
    for name, t in CATALOG.items():
        if t.patch_id:
            assert _FIXES[name].fix_type == "code_patch" and _FIXES[name].code_change


def test_generator_labels_match_rules_and_targets_are_valid_json():
    import random

    from generate_dataset import build, to_sft

    from autosre_ai.catalog import INCIDENT_TYPES
    from autosre_ai.prompts import ASSESSMENT_KEYS

    rows = build(per_type=5, seed=123)  # build() itself asserts label == rules
    assert {r["incident_type"] for r in rows} == set(INCIDENT_TYPES)
    for r in random.Random(0).sample(rows, 20):
        ex = to_sft(r)
        target = json.loads(ex["completion"][0]["content"])
        assert list(target) == ASSESSMENT_KEYS
        assert target["incident_type"] == r["incident_type"]
        assert ex["prompt"][0]["role"] == "system" and ex["prompt"][1]["role"] == "user"
