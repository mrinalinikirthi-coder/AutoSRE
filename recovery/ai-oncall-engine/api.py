"""FastAPI HTTP service exposing the AutoSRE Recovery Engine contract."""

from __future__ import annotations

from typing import Any, Dict, List

from fastapi import Depends, FastAPI, HTTPException

from recovery_engine import RecoveryEngine, RecoveryEngineError
from schemas import (
    ApprovalRequest,
    FeedbackPayload,
    IncidentResponse,
    RecoveryProposalRequest,
)


def create_app(engine: RecoveryEngine | None = None) -> FastAPI:
    """Create FastAPI application wired to a RecoveryEngine instance."""
    app = FastAPI(
        title="AutoSRE Recovery Engine",
        description="Safe, human-gated recovery execution & verification service for Campus-PMS.",
        version="1.0.0",
    )
    app.state.engine = engine

    async def get_engine() -> RecoveryEngine:
        if app.state.engine is None:
            app.state.engine = RecoveryEngine()
        return app.state.engine

    @app.get("/health")
    async def health(eng: RecoveryEngine = Depends(get_engine)) -> Dict[str, Any]:
        return eng.get_health_status()

    @app.post("/recovery/proposals", response_model=IncidentResponse)
    async def submit_proposal(
        proposal: RecoveryProposalRequest,
        eng: RecoveryEngine = Depends(get_engine),
    ) -> IncidentResponse:
        try:
            return eng.submit_proposal(proposal)
        except RecoveryEngineError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    @app.get("/recovery/incidents/{incident_id}", response_model=IncidentResponse)
    async def get_incident(
        incident_id: str,
        eng: RecoveryEngine = Depends(get_engine),
    ) -> IncidentResponse:
        try:
            return eng.get_incident(incident_id)
        except RecoveryEngineError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    @app.get("/recovery/incidents", response_model=List[IncidentResponse])
    async def list_incidents(eng: RecoveryEngine = Depends(get_engine)) -> List[IncidentResponse]:
        return [eng._to_incident_response(item) for item in eng.store.list_incidents()]

    @app.post("/recovery/approvals", response_model=IncidentResponse)
    async def submit_approval(
        approval: ApprovalRequest,
        eng: RecoveryEngine = Depends(get_engine),
    ) -> IncidentResponse:
        try:
            return eng.process_approval(approval)
        except RecoveryEngineError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    @app.post("/recovery/feedback")
    async def post_feedback(
        feedback: FeedbackPayload,
        eng: RecoveryEngine = Depends(get_engine),
    ) -> Dict[str, Any]:
        try:
            return eng.record_external_feedback(feedback)
        except RecoveryEngineError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    return app


app = create_app()
