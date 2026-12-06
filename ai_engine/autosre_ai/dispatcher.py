"""Hand-off of proposals to the Recovery Engine.

Every proposal is written to the outbox as a JSON file (our own format).
When RECOVERY_ENGINE_URL is set it is also POSTed there:

- RECOVERY_CONTRACT=recovery (default): converted to the team Recovery Engine's
  RecoveryProposalRequest (recovery_contract.py). Only its four scenarios are
  sent; escalations and other incident types stay in the outbox for a human.
- RECOVERY_CONTRACT=native: our RecoveryProposal as is (mock_recovery_engine.py).
  NO_ACTION / ESCALATE_TO_HUMAN are sent too when SEND_ALL_DECISIONS is on.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from .config import Settings
from .recovery_contract import to_recovery_request
from .schemas import Decision, IncidentReport, RecoveryProposal


def _safe(name: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in name)


def write_outbox(p: RecoveryProposal, settings: Settings) -> Path:
    sub = "proposals" if p.decision == Decision.PROPOSE_RECOVERY else "escalations"
    folder = settings.outbox_dir / sub
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{_safe(p.incident_id)}_attempt{p.proposal_attempt}.json"
    path.write_text(p.model_dump_json(indent=2), encoding="utf-8")
    return path


def dispatch(p: RecoveryProposal, settings: Settings, report: Optional[IncidentReport] = None,
             recovery_incident_id: Optional[str] = None) -> dict[str, Any]:
    """report: the incident (CPU figures come from it); recovery_incident_id: the
    Recovery Engine's id for this incident when this is a follow-up proposal."""
    result: dict[str, Any] = {"outbox_file": str(write_outbox(p, settings)), "sent": False}
    if settings.recovery_contract == "native":
        if p.decision != Decision.PROPOSE_RECOVERY and not settings.send_all_decisions:
            result["note"] = f"{p.decision.value}: not sent to the Recovery Engine."
            return result
        body = p.model_dump_json()
    else:
        request, why_not = to_recovery_request(p, report, settings, recovery_incident_id)
        if request is None:
            result["note"] = f"Not sent to the Recovery Engine: {why_not}"
            return result
        body = json.dumps(request)
    if not settings.recovery_engine_url:
        result["note"] = "RECOVERY_ENGINE_URL not set; proposal saved to outbox only."
        return result
    import requests

    try:
        r = requests.post(
            settings.recovery_engine_url,
            data=body,
            headers={"Content-Type": "application/json"},
            timeout=15,
        )
        result["status_code"] = r.status_code
        try:
            result["response"] = r.json()
        except ValueError:
            result["response"] = r.text[:500]
        result["sent"] = r.ok
    except requests.RequestException as e:
        result["error"] = f"Could not reach Recovery Engine: {e}"
    return result


def load_proposal(path: Path) -> RecoveryProposal:
    return RecoveryProposal.model_validate(json.loads(path.read_text(encoding="utf-8")))
