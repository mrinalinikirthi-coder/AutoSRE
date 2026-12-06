"""SQLite incident, proposal, approval, and known-pattern store (seeded programmatically)."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from schemas import IncidentState, ScenarioType


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class IncidentStore:
    """Persistent SQLite knowledge base and incident state tracker."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_db()
        self.seed_known_patterns()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def init_db(self) -> None:
        """Create schema tables if they do not exist."""
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS known_patterns (
                    pattern_id TEXT PRIMARY KEY,
                    error_signature TEXT UNIQUE NOT NULL,
                    scenario_type TEXT NOT NULL,
                    capability TEXT NOT NULL,
                    target_service TEXT,
                    file_path TEXT,
                    original_snippet TEXT,
                    patched_snippet TEXT,
                    root_cause TEXT NOT NULL,
                    notes TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS incidents (
                    incident_id TEXT PRIMARY KEY,
                    error_signature TEXT NOT NULL,
                    scenario_type TEXT NOT NULL,
                    state TEXT NOT NULL,
                    proposal_count INTEGER NOT NULL DEFAULT 0,
                    max_proposals INTEGER NOT NULL DEFAULT 3,
                    known_pattern_matched INTEGER NOT NULL DEFAULT 0,
                    matched_pattern_id TEXT,
                    active_proposal_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS proposals (
                    proposal_id TEXT PRIMARY KEY,
                    incident_id TEXT NOT NULL,
                    attempt_number INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    scenario_type TEXT NOT NULL,
                    error_signature TEXT NOT NULL,
                    diagnosis TEXT NOT NULL,
                    confidence REAL NOT NULL,
                    capability TEXT NOT NULL,
                    target_service TEXT,
                    code_patch_json TEXT,
                    parameters_json TEXT NOT NULL,
                    evidence_json TEXT NOT NULL,
                    registry_validation_json TEXT NOT NULL,
                    sandbox_approval_json TEXT,
                    sandbox_result_json TEXT,
                    production_approval_json TEXT,
                    production_result_json TEXT,
                    final_verification_json TEXT,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (incident_id) REFERENCES incidents (incident_id)
                );

                CREATE TABLE IF NOT EXISTS feedback_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    incident_id TEXT NOT NULL,
                    proposal_id TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    dispatched INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                """
            )

    def seed_known_patterns(self) -> None:
        """Seed the known patterns for the 4 core Campus-PMS scenarios programmatically."""
        now = _utc_now()
        patterns = [
            {
                "pattern_id": "PAT-NPE-PACKAGE",
                "error_signature": "StudentJobController.java:100:NullPointerException:getPackageLpa",
                "scenario_type": ScenarioType.JAVA_NPE_PACKAGE.value,
                "capability": "apply_known_code_patch",
                "target_service": "app",
                "file_path": "src/main/java/com/placement/controller/StudentJobController.java",
                "original_snippet": "if (minPackage != null && j.getPackageLpa() < minPackage) {",
                "patched_snippet": "if (minPackage != null && (j.getPackageLpa() == null || j.getPackageLpa() < minPackage)) {",
                "root_cause": "NullPointerException unboxing j.getPackageLpa() when job packageLpa is null during minPackage filter.",
                "notes": "Scenario 1: Null-safe packageLpa check verified with Maven.",
            },
            {
                "pattern_id": "PAT-NPE-CGPA",
                "error_signature": "EligibilityService.java:141:NullPointerException:getMinCgpa",
                "scenario_type": ScenarioType.JAVA_NPE_CGPA.value,
                "capability": "apply_known_code_patch",
                "target_service": "app",
                "file_path": "src/main/java/com/placement/service/EligibilityService.java",
                "original_snippet": "if (student.getCgpa() == null || student.getCgpa() < job.getMinCgpa()) {",
                "patched_snippet": "if (job.getMinCgpa() != null && (student.getCgpa() == null || student.getCgpa() < job.getMinCgpa())) {",
                "root_cause": "NullPointerException unboxing job.getMinCgpa() when minCgpa is null during eligibility check.",
                "notes": "Scenario 2: Null-safe minCgpa check verified with Maven.",
            },
            {
                "pattern_id": "PAT-HIGH-CPU",
                "error_signature": "SUSTAINED_HIGH_CPU:app:>=90pct:120s",
                "scenario_type": ScenarioType.SUSTAINED_HIGH_CPU.value,
                "capability": "restart_app",
                "target_service": "app",
                "file_path": None,
                "original_snippet": None,
                "patched_snippet": None,
                "root_cause": "Sustained CPU utilization above threshold in app container; temporary mitigation via controlled app restart.",
                "notes": "Scenario 3: Restart mitigates symptoms but does not prove root cause is permanently resolved.",
            },
            {
                "pattern_id": "PAT-MYSQL-CONN",
                "error_signature": "MYSQL_CONNECTION_FAILURE:db:3306",
                "scenario_type": ScenarioType.MYSQL_CONNECTION_FAILURE.value,
                "capability": "restart_database",
                "target_service": "db",
                "file_path": None,
                "original_snippet": None,
                "patched_snippet": None,
                "root_cause": "MySQL service unreachable or unhealthy on port 3306; inspect first and restart db container preserving mysql_data.",
                "notes": "Scenario 4: Never remove mysql_data volume.",
            },
        ]

        with self._connect() as conn:
            for item in patterns:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO known_patterns (
                        pattern_id, error_signature, scenario_type, capability,
                        target_service, file_path, original_snippet, patched_snippet,
                        root_cause, notes, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item["pattern_id"],
                        item["error_signature"],
                        item["scenario_type"],
                        item["capability"],
                        item["target_service"],
                        item["file_path"],
                        item["original_snippet"],
                        item["patched_snippet"],
                        item["root_cause"],
                        item["notes"],
                        now,
                    ),
                )

    def match_known_pattern(self, error_signature: str, scenario_type: str = "") -> Optional[Dict[str, Any]]:
        """Match an incoming signature or scenario against known patterns."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM known_patterns WHERE error_signature = ?",
                (error_signature,),
            ).fetchone()
            if row:
                return dict(row)

            if scenario_type:
                row = conn.execute(
                    "SELECT * FROM known_patterns WHERE scenario_type = ? LIMIT 1",
                    (scenario_type,),
                ).fetchone()
                if row:
                    return dict(row)
        return None

    def list_known_patterns(self) -> List[Dict[str, Any]]:
        """Return all known recovery patterns."""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM known_patterns ORDER BY pattern_id ASC").fetchall()
            return [dict(r) for r in rows]

    def record_learned_pattern(
        self,
        error_signature: str,
        scenario_type: str,
        capability: str,
        target_service: Optional[str],
        file_path: Optional[str],
        original_snippet: Optional[str],
        patched_snippet: Optional[str],
        root_cause: str,
    ) -> str:
        """Store a newly verified and approved solution into known_patterns."""
        pattern_id = f"PAT-LEARNED-{uuid.uuid4().hex[:8].upper()}"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO known_patterns (
                    pattern_id, error_signature, scenario_type, capability,
                    target_service, file_path, original_snippet, patched_snippet,
                    root_cause, notes, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pattern_id,
                    error_signature,
                    scenario_type,
                    capability,
                    target_service,
                    file_path,
                    original_snippet,
                    patched_snippet,
                    root_cause,
                    "Learned from approved & verified production recovery.",
                    _utc_now(),
                ),
            )
        return pattern_id

    def create_incident(
        self,
        error_signature: str,
        scenario_type: str,
        max_proposals: int,
        known_pattern_matched: bool,
        matched_pattern_id: Optional[str],
        incident_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create a new incident record."""
        inc_id = incident_id or f"INC-{uuid.uuid4().hex[:8].upper()}"
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO incidents (
                    incident_id, error_signature, scenario_type, state,
                    proposal_count, max_proposals, known_pattern_matched,
                    matched_pattern_id, active_proposal_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 0, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    inc_id,
                    error_signature,
                    scenario_type,
                    IncidentState.PROPOSED.value,
                    max_proposals,
                    1 if known_pattern_matched else 0,
                    matched_pattern_id,
                    now,
                    now,
                ),
            )
        return self.get_incident(inc_id)  # type: ignore[return-value]

    def get_incident(self, incident_id: str) -> Optional[Dict[str, Any]]:
        """Fetch an incident with all its proposals and feedback events."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM incidents WHERE incident_id = ?",
                (incident_id,),
            ).fetchone()
            if not row:
                return None
            incident = dict(row)
            incident["known_pattern_matched"] = bool(incident["known_pattern_matched"])

            prop_rows = conn.execute(
                "SELECT * FROM proposals WHERE incident_id = ? ORDER BY attempt_number ASC",
                (incident_id,),
            ).fetchall()
            incident["proposals"] = [self._deserialize_proposal(dict(p)) for p in prop_rows]

            fb_rows = conn.execute(
                "SELECT * FROM feedback_events WHERE incident_id = ? ORDER BY id ASC",
                (incident_id,),
            ).fetchall()
            incident["feedback_history"] = [
                {
                    "id": r["id"],
                    "proposal_id": r["proposal_id"],
                    "stage": r["stage"],
                    "outcome": r["outcome"],
                    "reason": r["reason"],
                    "payload": json.loads(r["payload_json"]),
                    "dispatched": bool(r["dispatched"]),
                    "created_at": r["created_at"],
                }
                for r in fb_rows
            ]
            return incident

    def list_incidents(self) -> List[Dict[str, Any]]:
        """List all recorded incidents."""
        with self._connect() as conn:
            rows = conn.execute("SELECT incident_id FROM incidents ORDER BY created_at DESC").fetchall()
        return [inc for r in rows if (inc := self.get_incident(r["incident_id"])) is not None]

    def update_incident_state(
        self,
        incident_id: str,
        state: IncidentState,
        active_proposal_id: Optional[str] = None,
        increment_proposals: bool = False,
    ) -> None:
        """Update incident state and optionally active_proposal_id / proposal_count."""
        now = _utc_now()
        with self._connect() as conn:
            if increment_proposals:
                conn.execute(
                    """
                    UPDATE incidents
                    SET state = ?,
                        active_proposal_id = COALESCE(?, active_proposal_id),
                        proposal_count = proposal_count + 1,
                        updated_at = ?
                    WHERE incident_id = ?
                    """,
                    (state.value, active_proposal_id, now, incident_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE incidents
                    SET state = ?,
                        active_proposal_id = COALESCE(?, active_proposal_id),
                        updated_at = ?
                    WHERE incident_id = ?
                    """,
                    (state.value, active_proposal_id, now, incident_id),
                )

    def create_proposal(
        self,
        proposal_id: str,
        incident_id: str,
        attempt_number: int,
        source: str,
        scenario_type: str,
        error_signature: str,
        diagnosis: str,
        confidence: float,
        capability: str,
        target_service: Optional[str],
        code_patch: Optional[Dict[str, Any]],
        parameters: Dict[str, Any],
        evidence: Dict[str, Any],
        registry_validation: Dict[str, Any],
        status: str,
    ) -> Dict[str, Any]:
        """Insert a proposal linked to an incident."""
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO proposals (
                    proposal_id, incident_id, attempt_number, source, scenario_type,
                    error_signature, diagnosis, confidence, capability, target_service,
                    code_patch_json, parameters_json, evidence_json, registry_validation_json,
                    status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    proposal_id,
                    incident_id,
                    attempt_number,
                    source,
                    scenario_type,
                    error_signature,
                    diagnosis,
                    confidence,
                    capability,
                    target_service,
                    json.dumps(code_patch) if code_patch is not None else None,
                    json.dumps(parameters),
                    json.dumps(evidence),
                    json.dumps(registry_validation),
                    status,
                    now,
                ),
            )
        return self.get_proposal(proposal_id)  # type: ignore[return-value]

    def get_proposal(self, proposal_id: str) -> Optional[Dict[str, Any]]:
        """Fetch a single proposal by ID."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM proposals WHERE proposal_id = ?",
                (proposal_id,),
            ).fetchone()
            return self._deserialize_proposal(dict(row)) if row else None

    def update_proposal_stage(
        self,
        proposal_id: str,
        status: str,
        sandbox_approval: Optional[Dict[str, Any]] = None,
        sandbox_result: Optional[Dict[str, Any]] = None,
        production_approval: Optional[Dict[str, Any]] = None,
        production_result: Optional[Dict[str, Any]] = None,
        final_verification: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Update stage outcomes on a proposal."""
        updates: List[str] = ["status = ?"]
        params: List[Any] = [status]

        if sandbox_approval is not None:
            updates.append("sandbox_approval_json = ?")
            params.append(json.dumps(sandbox_approval))
        if sandbox_result is not None:
            updates.append("sandbox_result_json = ?")
            params.append(json.dumps(sandbox_result))
        if production_approval is not None:
            updates.append("production_approval_json = ?")
            params.append(json.dumps(production_approval))
        if production_result is not None:
            updates.append("production_result_json = ?")
            params.append(json.dumps(production_result))
        if final_verification is not None:
            updates.append("final_verification_json = ?")
            params.append(json.dumps(final_verification))

        params.append(proposal_id)
        sql = f"UPDATE proposals SET {', '.join(updates)} WHERE proposal_id = ?"
        with self._connect() as conn:
            conn.execute(sql, tuple(params))

    def record_feedback(
        self,
        incident_id: str,
        proposal_id: str,
        stage: str,
        outcome: str,
        reason: str,
        payload: Dict[str, Any],
        dispatched: bool = False,
    ) -> int:
        """Persist a feedback event for the AI Engine."""
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO feedback_events (
                    incident_id, proposal_id, stage, outcome, reason, payload_json, dispatched, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    incident_id,
                    proposal_id,
                    stage,
                    outcome,
                    reason,
                    json.dumps(payload),
                    1 if dispatched else 0,
                    _utc_now(),
                ),
            )
            return int(cur.lastrowid)

    @staticmethod
    def _deserialize_proposal(row: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "proposal_id": row["proposal_id"],
            "incident_id": row["incident_id"],
            "attempt_number": row["attempt_number"],
            "source": row["source"],
            "scenario_type": row["scenario_type"],
            "error_signature": row["error_signature"],
            "diagnosis": row["diagnosis"],
            "confidence": row["confidence"],
            "capability": row["capability"],
            "target_service": row["target_service"],
            "code_patch": json.loads(row["code_patch_json"]) if row["code_patch_json"] else None,
            "parameters": json.loads(row["parameters_json"]),
            "evidence": json.loads(row["evidence_json"]),
            "registry_validation": json.loads(row["registry_validation_json"]),
            "sandbox_approval": json.loads(row["sandbox_approval_json"]) if row["sandbox_approval_json"] else None,
            "sandbox_result": json.loads(row["sandbox_result_json"]) if row["sandbox_result_json"] else None,
            "production_approval": json.loads(row["production_approval_json"]) if row["production_approval_json"] else None,
            "production_result": json.loads(row["production_result_json"]) if row["production_result_json"] else None,
            "final_verification": json.loads(row["final_verification_json"]) if row["final_verification_json"] else None,
            "status": row["status"],
            "created_at": row["created_at"],
        }
