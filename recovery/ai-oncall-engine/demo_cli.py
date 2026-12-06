"""Interactive CLI demonstrating all 4 AutoSRE Recovery Engine scenarios."""

from __future__ import annotations

import json
from pathlib import Path

from recovery_engine import RecoveryEngine, RecoveryEngineError
from schemas import ApprovalDecision, ApprovalRequest, ApprovalStage, RecoveryProposalRequest


EXAMPLES_DIR = Path(__file__).resolve().parent / "examples"


def _load_example(filename: str) -> RecoveryProposalRequest:
    data = json.loads((EXAMPLES_DIR / filename).read_text(encoding="utf-8"))
    return RecoveryProposalRequest(**data)


def _run_interactive_flow(engine: RecoveryEngine, proposal: RecoveryProposalRequest) -> None:
    print("\n--- Submitting Proposal from AI Engine ---")
    print(json.dumps(proposal.model_dump(), indent=2))
    try:
        inc = engine.submit_proposal(proposal)
    except RecoveryEngineError as exc:
        print(f"\n[BLOCKED] {exc.message}")
        return

    print(f"\nIncident: {inc.incident_id} | State: {inc.state.value} | Known Pattern: {inc.known_pattern_matched}")
    prop_id = inc.active_proposal_id or inc.proposals[-1].proposal_id

    # Stage 1: Sandbox Approval
    ans1 = input("\n[Stage 1] Approve running SANDBOX test? (y/n): ").strip().lower()
    dec1 = ApprovalDecision.APPROVED if ans1 in ("y", "yes") else ApprovalDecision.REJECTED
    reason1 = "" if dec1 == ApprovalDecision.APPROVED else (input("Rejection reason: ").strip() or "Rejected by operator")

    inc = engine.process_approval(
        ApprovalRequest(
            incident_id=inc.incident_id,
            proposal_id=prop_id,
            stage=ApprovalStage.SANDBOX,
            decision=dec1,
            reviewer="demo-operator",
            reason=reason1,
        )
    )
    print(f"\nPost-Sandbox State: {inc.state.value} | {inc.message}")
    if inc.proposals[-1].sandbox_result:
        diff = inc.proposals[-1].sandbox_result.get("diff")
        if diff:
            print(f"\nSandbox Diff:\n{diff}")

    if inc.state.value != "AWAITING_PRODUCTION_APPROVAL":
        return

    # Stage 2: Production Approval
    ans2 = input("\n[Stage 2] Approve executing on PRODUCTION? (y/n): ").strip().lower()
    dec2 = ApprovalDecision.APPROVED if ans2 in ("y", "yes") else ApprovalDecision.REJECTED
    reason2 = "" if dec2 == ApprovalDecision.APPROVED else (input("Rejection reason: ").strip() or "Rejected by operator")

    inc = engine.process_approval(
        ApprovalRequest(
            incident_id=inc.incident_id,
            proposal_id=prop_id,
            stage=ApprovalStage.PRODUCTION,
            decision=dec2,
            reviewer="demo-operator",
            reason=reason2,
        )
    )
    print(f"\nFinal Incident State: {inc.state.value} | {inc.message}")
    if inc.proposals[-1].final_verification:
        print("\nIndependent Verification Report:")
        print(json.dumps(inc.proposals[-1].final_verification, indent=2))


def main() -> None:
    engine = RecoveryEngine()
    menu = {
        "1": ("Scenario 1: Java NPE in StudentJobController (null packageLpa)", "scenario1_npe_package.json"),
        "2": ("Scenario 2: Java NPE in EligibilityService (null minCgpa)", "scenario2_npe_cgpa.json"),
        "3": ("Scenario 3: Sustained High CPU (>=90% for 120s -> restart app only)", "scenario3_high_cpu.json"),
        "4": ("Scenario 4: MySQL Connection Failure (inspect db -> safe restart)", "scenario4_mysql_failure.json"),
    }

    while True:
        print("\n=== AutoSRE Recovery Engine Demo CLI ===")
        for key, (label, _) in menu.items():
            print(f" [{key}] {label}")
        print(" [5] View Health & Allowed Capabilities")
        print(" [0] Exit")

        choice = input("\nSelect option: ").strip()
        if choice == "0":
            break
        if choice == "5":
            print(json.dumps(engine.get_health_status(), indent=2))
            continue
        if choice in menu:
            _, fname = menu[choice]
            _run_interactive_flow(engine, _load_example(fname))
        else:
            print("Invalid option.")


if __name__ == "__main__":
    main()
