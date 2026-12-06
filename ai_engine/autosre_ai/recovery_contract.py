"""Our RecoveryProposal -> the Recovery Engine's RecoveryProposalRequest.

The Recovery Engine (recovery/ai-oncall-engine/schemas.py) accepts exactly four
scenarios, each with one capability, and validates every field itself
(capability registry, snippet present in the file, CPU duration, DB inspection).
Anything else stays in our outbox for a human.

The proposal_id we send is "<our incident_id>--attempt-<n>", so the feedback the
Recovery Engine posts back (which carries its own incident_id) can be matched to
our incident and attempt. See PROPOSAL_ID_SEP in schemas.py.
"""

from __future__ import annotations

from typing import Any, Optional

from .config import Settings
from .evidence import extract_facts
from .schemas import PROPOSAL_ID_SEP, Decision, IncidentReport, RecoveryProposal

# Our incident_type -> (Recovery Engine scenario_type, its error_signature).
# The signatures are the Recovery Engine's seeded known patterns (incident_store.py).
SCENARIOS: dict[str, tuple[str, str]] = {
    "NPE_PACKAGE_JOB_FILTER": ("java_npe_package", "StudentJobController.java:100:NullPointerException:getPackageLpa"),
    "NPE_MIN_CGPA_ELIGIBILITY": ("java_npe_cgpa", "EligibilityService.java:141:NullPointerException:getMinCgpa"),
    "HIGH_CPU_SUSTAINED": ("sustained_high_cpu", "SUSTAINED_HIGH_CPU:app:>=90pct:120s"),
    "DB_CONNECTION_FAILURE": ("mysql_connection_failure", "MYSQL_CONNECTION_FAILURE:db:3306"),
}

# The request that reproduces each Java NPE in the Recovery Engine's sandbox
# (StudentJobController.browseJobs: GET /student/jobs, minPackage filter at line 100,
# eligibility check at line 121 -> EligibilityService.java:141).
SANDBOX_TESTS: dict[str, dict[str, Any]] = {
    "NPE_PACKAGE_JOB_FILTER": {"method": "GET", "path": "/student/jobs", "query_params": {"minPackage": 5},
                               "failure_status_codes": [500], "expected_status_codes": [200]},
    "NPE_MIN_CGPA_ELIGIBILITY": {"method": "GET", "path": "/student/jobs", "query_params": {},
                                 "failure_status_codes": [500], "expected_status_codes": [200]},
}

_CONFIDENCE = {"high": 0.9, "medium": 0.7, "low": 0.5}


def proposal_id(p: RecoveryProposal) -> str:
    return f"{p.incident_id}{PROPOSAL_ID_SEP}{p.proposal_attempt}"


def to_recovery_request(p: RecoveryProposal, report: Optional[IncidentReport], settings: Settings,
                        recovery_incident_id: Optional[str] = None) -> tuple[Optional[dict], str]:
    """Return (request, "") or (None, why it is not sent)."""
    if p.decision != Decision.PROPOSE_RECOVERY or p.proposed_action is None:
        return None, f"{p.decision.value}: no executable action for the Recovery Engine."
    if p.incident_type not in SCENARIOS:
        return None, (f"{p.incident_type} is not one of the Recovery Engine's scenarios "
                      f"({', '.join(SCENARIOS)}); kept in the outbox for a human.")
    scenario, signature = SCENARIOS[p.incident_type]
    evidence_text = "\n".join(p.evidence)
    req: dict[str, Any] = {
        "proposal_id": proposal_id(p),
        "source": "ai-engine",
        "scenario_type": scenario,
        "error_signature": signature,
        "diagnosis": p.probable_cause,
        "confidence": _CONFIDENCE.get(p.confidence, 0.5),
        "capability": p.proposed_action.action.value,
        "target_service": p.proposed_action.target,
        "evidence": {"log_excerpt": evidence_text[:4000] or None},
    }
    if recovery_incident_id:
        req["incident_id"] = recovery_incident_id

    if scenario in ("java_npe_package", "java_npe_cgpa"):
        cc = p.suggested_fix.code_change
        if cc is None:
            return None, f"{p.incident_type} has no code change to send."
        req["code_patch"] = {"file_path": cc.file_path, "original_snippet": cc.before,
                             "patched_snippet": cc.after, "line_hint": cc.line}
        req["sandbox_test"] = SANDBOX_TESTS[p.incident_type]
        req["verify_with_maven"] = True
        fd = p.failure_details
        req["evidence"]["stack_trace"] = "\n".join(x for x in (fd.exception, fd.location and f"\tat {fd.location}") if x) or None
    elif scenario == "sustained_high_cpu":
        cpu = extract_facts(report, settings).cpu if report is not None else None
        if cpu is None or cpu.current is None:
            return None, "No CPU measurement in the incident; the Recovery Engine requires one."
        req["evidence"]["cpu_percent"] = float(cpu.max if cpu.max is not None else cpu.current)
        req["evidence"]["cpu_duration_seconds"] = int(cpu.longest_run_above_threshold_seconds)
    elif scenario == "mysql_connection_failure":
        req["evidence"]["db_error"] = p.failure_details.exception
    return req, ""
