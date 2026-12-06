"""Main Recovery Engine orchestrator coordinating registry, sandbox, approvals, and verification."""

from __future__ import annotations

import uuid
from typing import Any, Dict, Optional

from approval_manager import ApprovalManager
from capability_registry import CapabilityRegistry
from config import RecoveryConfig, get_config
from docker_manager import DockerManager
from handlers.code_patch_handler import CodePatchHandler
from handlers.cpu_recovery_handler import CpuRecoveryHandler
from handlers.database_recovery_handler import DatabaseRecoveryHandler
from incident_store import IncidentStore
from sandbox_manager import SandboxManager
from schemas import (
    AllowedCapability,
    ApprovalDecision,
    ApprovalRequest,
    ApprovalStage,
    FeedbackPayload,
    IncidentResponse,
    IncidentState,
    ProposalRecord,
    RecoveryProposalRequest,
)
from verifier import RecoveryVerifier


class RecoveryEngineError(Exception):
    """Domain error raised with HTTP status hint for API mapping."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class RecoveryEngine:
    """Orchestrates proposal intake, capability validation, sandbox testing, approvals, and execution."""

    def __init__(
        self,
        config: Optional[RecoveryConfig] = None,
        docker_manager: Optional[DockerManager] = None,
        store: Optional[IncidentStore] = None,
    ) -> None:
        self.config = config or get_config()
        self.store = store or IncidentStore(self.config.db_path)
        self.registry = CapabilityRegistry(self.config)
        self.docker_manager = docker_manager or DockerManager(self.config)
        self.sandbox_manager = SandboxManager(self.config, self.docker_manager)
        self.verifier = RecoveryVerifier(self.config, self.docker_manager)
        self.approval_manager = ApprovalManager(self.config, self.store)

        self.code_handler = CodePatchHandler(self.config, self.sandbox_manager, self.verifier)
        self.cpu_handler = CpuRecoveryHandler(
            self.config, self.docker_manager, self.sandbox_manager, self.verifier
        )
        self.db_handler = DatabaseRecoveryHandler(
            self.config, self.docker_manager, self.sandbox_manager, self.verifier
        )

    def _handler_for_capability(self, capability: str) -> Any:
        if capability == AllowedCapability.APPLY_KNOWN_CODE_PATCH.value:
            return self.code_handler
        if capability == AllowedCapability.RESTART_APP.value:
            return self.cpu_handler
        if capability == AllowedCapability.RESTART_DATABASE.value:
            return self.db_handler
        raise RecoveryEngineError(f"Unsupported capability: {capability}", status_code=400)

    def submit_proposal(self, req: RecoveryProposalRequest) -> IncidentResponse:
        """Accept an AI JSON proposal, validate registry + preconditions, and gate on Stage 1 approval."""
        matched_pattern = self.store.match_known_pattern(req.error_signature, req.scenario_type.value)

        if req.incident_id:
            incident = self.store.get_incident(req.incident_id)
            if not incident:
                raise RecoveryEngineError(f"Incident '{req.incident_id}' not found.", status_code=404)
            if incident["state"] in (IncidentState.CLOSED.value, IncidentState.RECOVERED.value):
                raise RecoveryEngineError(
                    f"Incident '{req.incident_id}' is already '{incident['state']}' and cannot accept proposals.",
                    status_code=409,
                )
            active_states = {
                IncidentState.AWAITING_SANDBOX_APPROVAL.value,
                IncidentState.SANDBOX_TESTING.value,
                IncidentState.AWAITING_PRODUCTION_APPROVAL.value,
                IncidentState.EXECUTING_PRODUCTION.value,
            }
            if incident["state"] in active_states:
                raise RecoveryEngineError(
                    f"Incident '{req.incident_id}' already has an active proposal "
                    f"({incident['state']}). Resolve or reject it before submitting another.",
                    status_code=409,
                )
            if incident["proposal_count"] >= incident["max_proposals"]:
                self.store.update_incident_state(req.incident_id, IncidentState.CLOSED)
                raise RecoveryEngineError(
                    f"Maximum proposals ({incident['max_proposals']}) reached for incident '{req.incident_id}'. Incident closed.",
                    status_code=409,
                )
        else:
            incident = self.store.create_incident(
                error_signature=req.error_signature,
                scenario_type=req.scenario_type.value,
                max_proposals=self.config.max_proposals_per_incident,
                known_pattern_matched=(matched_pattern is not None),
                matched_pattern_id=matched_pattern["pattern_id"] if matched_pattern else None,
            )

        # 1. Capability Registry validation
        reg_result = self.registry.validate_proposal(req)
        if not reg_result.allowed:
            raise RecoveryEngineError(
                f"Proposal rejected by CapabilityRegistry: {reg_result.reason}",
                status_code=400,
            )

        # 2. Precondition validation via specific handler
        attempt_number = int(incident["proposal_count"]) + 1
        proposal_id = req.proposal_id or f"PROP-{uuid.uuid4().hex[:8].upper()}"
        params = dict(req.parameters)
        params.setdefault("verify_with_maven", req.verify_with_maven)
        if req.sandbox_test is not None:
            params["sandbox_test"] = req.sandbox_test.model_dump()

        proposal_dict: Dict[str, Any] = {
            "proposal_id": proposal_id,
            "incident_id": incident["incident_id"],
            "attempt_number": attempt_number,
            "source": req.source,
            "scenario_type": req.scenario_type.value,
            "error_signature": req.error_signature,
            "diagnosis": req.diagnosis,
            "confidence": req.confidence,
            "capability": req.capability,
            "target_service": req.target_service,
            "code_patch": req.code_patch.model_dump() if req.code_patch else None,
            "parameters": params,
            "evidence": req.evidence.model_dump(),
        }

        handler = self._handler_for_capability(req.capability)
        pre_ok, pre_msg = handler.check_preconditions(proposal_dict)
        if not pre_ok:
            raise RecoveryEngineError(f"Precondition check failed: {pre_msg}", status_code=422)

        # 3. Persist proposal and enter Stage 1 (Human Sandbox Approval)
        self.store.create_proposal(
            proposal_id=proposal_id,
            incident_id=incident["incident_id"],
            attempt_number=attempt_number,
            source=req.source,
            scenario_type=req.scenario_type.value,
            error_signature=req.error_signature,
            diagnosis=req.diagnosis,
            confidence=req.confidence,
            capability=req.capability,
            target_service=req.target_service,
            code_patch=proposal_dict["code_patch"],
            parameters=params,
            evidence=proposal_dict["evidence"],
            registry_validation=reg_result.model_dump(),
            status=IncidentState.AWAITING_SANDBOX_APPROVAL.value,
        )
        self.store.update_incident_state(
            incident["incident_id"],
            state=IncidentState.AWAITING_SANDBOX_APPROVAL,
            active_proposal_id=proposal_id,
            increment_proposals=True,
        )

        updated = self.store.get_incident(incident["incident_id"])
        return self._to_incident_response(
            updated,  # type: ignore[arg-type]
            message=(
                f"Proposal {proposal_id} validated ({pre_msg}). "
                "Awaiting Stage 1 human approval before running sandbox tests."
            ),
        )

    def process_approval(self, req: ApprovalRequest) -> IncidentResponse:
        """Process Stage 1 (sandbox) or Stage 2 (production) human decision."""
        incident = self.store.get_incident(req.incident_id)
        if not incident:
            raise RecoveryEngineError(f"Incident '{req.incident_id}' not found.", status_code=404)

        proposal = self.store.get_proposal(req.proposal_id)
        if not proposal or proposal["incident_id"] != req.incident_id:
            raise RecoveryEngineError(
                f"Proposal '{req.proposal_id}' not found under incident '{req.incident_id}'.",
                status_code=404,
            )

        valid, msg = self.approval_manager.validate_approval_transition(incident, proposal, req)
        if not valid:
            raise RecoveryEngineError(msg, status_code=409)

        _, feedback = self.approval_manager.record_decision(incident, proposal, req)

        # Handle rejection immediately
        if req.decision == ApprovalDecision.REJECTED:
            updated = self.store.get_incident(req.incident_id)
            return self._to_incident_response(
                updated,  # type: ignore[arg-type]
                message=f"Proposal {req.proposal_id} rejected at {req.stage.value} stage. Feedback recorded.",
            )

        handler = self._handler_for_capability(proposal["capability"])

        # Stage 1: Execute Sandbox Test
        if req.stage == ApprovalStage.SANDBOX:
            sb_result = handler.run_sandbox(req.incident_id, proposal)
            if sb_result.get("passed"):
                self.store.update_proposal_stage(
                    req.proposal_id,
                    status=IncidentState.AWAITING_PRODUCTION_APPROVAL.value,
                    sandbox_result=sb_result,
                )
                self.store.update_incident_state(
                    req.incident_id,
                    state=IncidentState.AWAITING_PRODUCTION_APPROVAL,
                    active_proposal_id=req.proposal_id,
                )
                msg_out = (
                    f"Sandbox verification PASSED for {req.proposal_id}. "
                    "Awaiting Stage 2 human approval before production execution."
                )
            else:
                attempt = int(proposal["attempt_number"])
                max_attempts = int(incident["max_proposals"])
                next_state = IncidentState.CLOSED if attempt >= max_attempts else IncidentState.SANDBOX_FAILED
                self.store.update_proposal_stage(
                    req.proposal_id,
                    status=next_state.value,
                    sandbox_result=sb_result,
                )
                self.store.update_incident_state(
                    req.incident_id,
                    state=next_state,
                    active_proposal_id=req.proposal_id,
                )
                fail_reason = sb_result.get("error") or "Sandbox verification checks failed."
                fb = FeedbackPayload(
                    incident_id=req.incident_id,
                    proposal_id=req.proposal_id,
                    stage="sandbox",
                    outcome="closed" if next_state == IncidentState.CLOSED else "sandbox_failed",
                    reason=fail_reason,
                    attempt_number=attempt,
                    max_attempts=max_attempts,
                    can_retry=(next_state != IncidentState.CLOSED),
                    details=sb_result,
                )
                self.approval_manager.dispatch_feedback(fb)
                msg_out = f"Sandbox verification FAILED for {req.proposal_id}: {fail_reason}"

            updated = self.store.get_incident(req.incident_id)
            return self._to_incident_response(updated, message=msg_out)  # type: ignore[arg-type]

        # Stage 2: Execute Production Recovery & Independent Verification
        prod_result = handler.execute_production(proposal)
        verification = prod_result.get("verification")
        if prod_result.get("success"):
            self.store.update_proposal_stage(
                req.proposal_id,
                status=IncidentState.RECOVERED.value,
                production_result=prod_result,
                final_verification=verification,
            )
            self.store.update_incident_state(
                req.incident_id,
                state=IncidentState.RECOVERED,
                active_proposal_id=req.proposal_id,
            )

            # Persist newly verified pattern if not already matched
            if not incident["known_pattern_matched"]:
                cp = proposal.get("code_patch") or {}
                self.store.record_learned_pattern(
                    error_signature=proposal["error_signature"],
                    scenario_type=proposal["scenario_type"],
                    capability=proposal["capability"],
                    target_service=proposal.get("target_service"),
                    file_path=cp.get("file_path"),
                    original_snippet=cp.get("original_snippet"),
                    patched_snippet=cp.get("patched_snippet"),
                    root_cause=proposal["diagnosis"],
                )

            fb = FeedbackPayload(
                incident_id=req.incident_id,
                proposal_id=req.proposal_id,
                stage="production",
                outcome="recovered",
                reason="Production recovery executed and independently verified.",
                attempt_number=int(proposal["attempt_number"]),
                max_attempts=int(incident["max_proposals"]),
                can_retry=False,
                details={"verification": verification},
            )
            self.approval_manager.dispatch_feedback(fb)
            msg_out = f"Production execution & independent verification PASSED for {req.proposal_id}."
        else:
            attempt = int(proposal["attempt_number"])
            max_attempts = int(incident["max_proposals"])
            next_state = IncidentState.CLOSED if attempt >= max_attempts else IncidentState.VERIFICATION_FAILED
            self.store.update_proposal_stage(
                req.proposal_id,
                status=next_state.value,
                production_result=prod_result,
                final_verification=verification,
            )
            self.store.update_incident_state(
                req.incident_id,
                state=next_state,
                active_proposal_id=req.proposal_id,
            )
            fail_reason = prod_result.get("error") or (verification or {}).get("summary", "Production verification failed.")
            fb = FeedbackPayload(
                incident_id=req.incident_id,
                proposal_id=req.proposal_id,
                stage="production",
                outcome="closed" if next_state == IncidentState.CLOSED else "verification_failed",
                reason=fail_reason,
                attempt_number=attempt,
                max_attempts=max_attempts,
                can_retry=(next_state != IncidentState.CLOSED),
                details=prod_result,
            )
            self.approval_manager.dispatch_feedback(fb)
            msg_out = f"Production execution/verification FAILED for {req.proposal_id}: {fail_reason}"

        updated = self.store.get_incident(req.incident_id)
        return self._to_incident_response(updated, message=msg_out)  # type: ignore[arg-type]

    def get_incident(self, incident_id: str) -> IncidentResponse:
        """Fetch current incident state and full history."""
        incident = self.store.get_incident(incident_id)
        if not incident:
            raise RecoveryEngineError(f"Incident '{incident_id}' not found.", status_code=404)
        return self._to_incident_response(incident)

    def record_external_feedback(self, feedback: FeedbackPayload) -> Dict[str, Any]:
        """Store feedback event submitted to POST /recovery/feedback."""
        incident = self.store.get_incident(feedback.incident_id)
        if not incident:
            raise RecoveryEngineError(f"Incident '{feedback.incident_id}' not found.", status_code=404)
        event_id = self.store.record_feedback(
            incident_id=feedback.incident_id,
            proposal_id=feedback.proposal_id,
            stage=feedback.stage,
            outcome=feedback.outcome,
            reason=feedback.reason,
            payload=feedback.model_dump(),
            dispatched=True,
        )
        return {"recorded": True, "feedback_event_id": event_id, "incident_id": feedback.incident_id}

    def get_health_status(self) -> Dict[str, Any]:
        """Return service health, Docker availability, preserved volumes, and capability whitelist."""
        docker_ok, docker_msg = self.docker_manager.is_available()
        volumes = self.docker_manager.check_preserved_volumes() if docker_ok else {"docker_reachable": False, "volumes": {}}
        return {
            "status": "ok",
            "service": "autosre-recovery-engine",
            "campus_pms_root": str(self.config.campus_pms_root),
            "campus_pms_root_exists": self.config.campus_pms_root.exists(),
            "docker_available": docker_ok,
            "docker_message": docker_msg,
            "preserved_volumes": volumes,
            "allowed_capabilities": list(self.registry.list_capabilities().keys()),
            "known_patterns_count": len(self.store.list_known_patterns()),
        }

    @staticmethod
    def _to_incident_response(incident: Dict[str, Any], message: str = "") -> IncidentResponse:
        return IncidentResponse(
            incident_id=incident["incident_id"],
            error_signature=incident["error_signature"],
            scenario_type=incident["scenario_type"],
            state=IncidentState(incident["state"]),
            proposal_count=incident["proposal_count"],
            max_proposals=incident["max_proposals"],
            known_pattern_matched=incident["known_pattern_matched"],
            matched_pattern_id=incident.get("matched_pattern_id"),
            active_proposal_id=incident.get("active_proposal_id"),
            proposals=[ProposalRecord(**p) for p in incident["proposals"]],
            feedback_history=incident["feedback_history"],
            created_at=incident["created_at"],
            updated_at=incident["updated_at"],
            message=message,
        )
