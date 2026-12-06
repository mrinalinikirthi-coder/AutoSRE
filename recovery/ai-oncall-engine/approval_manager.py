"""Two-stage human approval gate and AI feedback dispatcher."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

import httpx

from config import RecoveryConfig
from incident_store import IncidentStore
from schemas import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalStage,
    FeedbackPayload,
    IncidentState,
)


class ApprovalManager:
    """Enforces two-stage human approval (sandbox -> production) and rejection feedback."""

    def __init__(self, config: RecoveryConfig, store: IncidentStore) -> None:
        self.config = config
        self.store = store

    def validate_approval_transition(
        self, incident: Dict[str, Any], proposal: Dict[str, Any], req: ApprovalRequest
    ) -> Tuple[bool, str]:
        """Ensure the requested approval matches the incident and proposal's current stage."""
        if incident["state"] == IncidentState.CLOSED.value:
            return False, f"Incident {incident['incident_id']} is CLOSED and accepts no further actions."
        if incident["state"] == IncidentState.RECOVERED.value:
            return False, f"Incident {incident['incident_id']} is already RECOVERED."

        if req.decision == ApprovalDecision.REJECTED and not req.reason.strip():
            return False, "A non-empty 'reason' is required when rejecting a proposal."

        if req.stage == ApprovalStage.SANDBOX:
            if incident["state"] != IncidentState.AWAITING_SANDBOX_APPROVAL.value:
                return (
                    False,
                    f"Cannot process sandbox approval while incident state is '{incident['state']}'.",
                )
            if proposal["status"] != IncidentState.AWAITING_SANDBOX_APPROVAL.value:
                return (
                    False,
                    f"Proposal {proposal['proposal_id']} is not awaiting sandbox approval (status='{proposal['status']}').",
                )
            return True, "Valid sandbox stage approval."

        if req.stage == ApprovalStage.PRODUCTION:
            if incident["state"] != IncidentState.AWAITING_PRODUCTION_APPROVAL.value:
                return (
                    False,
                    f"Cannot process production approval while incident state is '{incident['state']}'.",
                )
            if proposal["status"] != IncidentState.AWAITING_PRODUCTION_APPROVAL.value:
                return (
                    False,
                    f"Proposal {proposal['proposal_id']} is not awaiting production approval (status='{proposal['status']}').",
                )
            return True, "Valid production stage approval."

        return False, f"Unsupported approval stage: {req.stage}"

    def record_decision(
        self, incident: Dict[str, Any], proposal: Dict[str, Any], req: ApprovalRequest
    ) -> Tuple[Dict[str, Any], Optional[FeedbackPayload]]:
        """Persist human decision; on rejection, build and dispatch AI Engine feedback."""
        decision_record = {
            "stage": req.stage.value,
            "decision": req.decision.value,
            "reviewer": req.reviewer,
            "reason": req.reason.strip() or ("Approved by human operator." if req.decision == ApprovalDecision.APPROVED else ""),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        if req.decision == ApprovalDecision.APPROVED:
            if req.stage == ApprovalStage.SANDBOX:
                self.store.update_proposal_stage(
                    proposal["proposal_id"],
                    status=IncidentState.SANDBOX_TESTING.value,
                    sandbox_approval=decision_record,
                )
                self.store.update_incident_state(
                    incident["incident_id"],
                    state=IncidentState.SANDBOX_TESTING,
                    active_proposal_id=proposal["proposal_id"],
                )
            else:
                self.store.update_proposal_stage(
                    proposal["proposal_id"],
                    status=IncidentState.EXECUTING_PRODUCTION.value,
                    production_approval=decision_record,
                )
                self.store.update_incident_state(
                    incident["incident_id"],
                    state=IncidentState.EXECUTING_PRODUCTION,
                    active_proposal_id=proposal["proposal_id"],
                )
            return decision_record, None

        # Rejection path
        attempt = int(proposal["attempt_number"])
        max_attempts = int(incident["max_proposals"])
        should_close = req.close_incident or attempt >= max_attempts
        next_state = IncidentState.CLOSED if should_close else IncidentState.REJECTED
        outcome = "closed" if should_close else "rejected"

        if req.stage == ApprovalStage.SANDBOX:
            self.store.update_proposal_stage(
                proposal["proposal_id"],
                status=next_state.value,
                sandbox_approval=decision_record,
            )
        else:
            self.store.update_proposal_stage(
                proposal["proposal_id"],
                status=next_state.value,
                production_approval=decision_record,
            )

        self.store.update_incident_state(
            incident["incident_id"],
            state=next_state,
            active_proposal_id=proposal["proposal_id"],
        )

        feedback = FeedbackPayload(
            incident_id=incident["incident_id"],
            proposal_id=proposal["proposal_id"],
            stage=req.stage.value,
            outcome=outcome,  # type: ignore[arg-type]
            reason=decision_record["reason"],
            attempt_number=attempt,
            max_attempts=max_attempts,
            can_retry=(not should_close),
            details={"reviewer": req.reviewer, "closed_by_human": req.close_incident},
        )
        self.dispatch_feedback(feedback)
        return decision_record, feedback

    def dispatch_feedback(self, feedback: FeedbackPayload) -> bool:
        """Record feedback in SQLite and optionally POST to external AI Engine webhook."""
        dispatched = False
        payload_dict = feedback.model_dump()
        if self.config.ai_feedback_url:
            try:
                with httpx.Client(timeout=5.0) as client:
                    resp = client.post(self.config.ai_feedback_url, json=payload_dict)
                    dispatched = 200 <= resp.status_code < 300
            except Exception:
                dispatched = False

        self.store.record_feedback(
            incident_id=feedback.incident_id,
            proposal_id=feedback.proposal_id,
            stage=feedback.stage,
            outcome=feedback.outcome,
            reason=feedback.reason,
            payload=payload_dict,
            dispatched=dispatched,
        )
        return dispatched
