"""The data conditions behind the registered Java NPE scenarios, recreated in a sandbox only.

Campus PMS's NPEs need a job row with a NULL column that the app's own schema
declares NOT NULL, so a freshly seeded sandbox database cannot reproduce them.
These fixed statements (never text supplied by a proposal) recreate the
condition in the sandbox database before the failing request is replayed.
"""

from __future__ import annotations

from typing import Dict, List

SANDBOX_FAULTS: Dict[str, Dict[str, object]] = {
    "java_npe_package": {
        "description": "Approved jobs with a NULL package (packageLpa), as seen in production.",
        "sql": [
            "ALTER TABLE jobs MODIFY package_lpa DOUBLE NULL",
            "UPDATE jobs SET package_lpa = NULL WHERE status = 'APPROVED'",
        ],
    },
    "java_npe_cgpa": {
        "description": "Approved jobs with a NULL minimum CGPA (minCgpa), as seen in production.",
        "sql": [
            "ALTER TABLE jobs MODIFY min_cgpa DOUBLE NULL",
            "UPDATE jobs SET min_cgpa = NULL WHERE status = 'APPROVED'",
        ],
    },
}


def sandbox_fault_sql(scenario_type: str) -> List[str]:
    fault = SANDBOX_FAULTS.get(scenario_type)
    return list(fault["sql"]) if fault else []
