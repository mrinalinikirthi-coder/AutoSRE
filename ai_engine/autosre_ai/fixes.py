"""Suggested fix for every incident type, sent to the Recovery Engine with each proposal.

`proposed_action` is what the Recovery Engine may execute (after human approval).
`suggested_fix` is the human-readable remedy: what to change and how, including the
exact code change for the known Java errors, and the manual steps for incidents
that have no safe automatic recovery (escalations).

Like the catalog, this text is fixed per incident type and never written by the
model, so a weak or untrained model cannot suggest an unsafe change.
"""

from __future__ import annotations

from typing import Optional

from .schemas import CodeChange, SuggestedFix

_SRC = "src/main/java/com/placement"

_FIXES: dict[str, SuggestedFix] = {
    "NPE_PACKAGE_JOB_FILTER": SuggestedFix(
        fix_type="code_patch",
        summary="Skip jobs that have no package value in the minimum-package filter instead of unboxing null.",
        steps=[
            "Apply the known patch to StudentJobController.browseJobs (line 100): check getPackageLpa() for null "
            "before comparing it with minPackage.",
            "Rebuild and redeploy the app.",
            "Fix the data: set package_lpa for the job(s) where it is NULL.",
        ],
        code_change=CodeChange(
            file_path=f"{_SRC}/controller/StudentJobController.java",
            line=100,
            before="if (minPackage != null && j.getPackageLpa() < minPackage) {",
            after="if (minPackage != null && (j.getPackageLpa() == null || j.getPackageLpa() < minPackage)) {",
        ),
        verification=["GET /student/jobs?minPackage=5 returns HTTP 200.",
                      "No NullPointerException in the app logs."],
    ),
    "NPE_PACKAGE_OFFICER_DASHBOARD": SuggestedFix(
        fix_type="code_patch",
        summary="Ignore jobs with no package value when building the salary-distribution chart.",
        steps=[
            "Apply the known patch to OfficerDashboardController.dashboard (line 119): filter out jobs whose "
            "getPackageLpa() is null before bucketing them.",
            "Rebuild and redeploy the app.",
            "Fix the data: set package_lpa for the approved job(s) where it is NULL.",
        ],
        code_change=CodeChange(
            file_path=f"{_SRC}/controller/OfficerDashboardController.java",
            line=118,
            before="java.util.List<Job> allApprovedJobs = jobRepository.findByStatus(JobStatus.APPROVED);",
            after="java.util.List<Job> allApprovedJobs = jobRepository.findByStatus(JobStatus.APPROVED).stream()\n"
                  "        .filter(j -> j.getPackageLpa() != null).toList();",
        ),
        verification=["GET /officer/dashboard returns HTTP 200.",
                      "Salary chart renders; no NullPointerException in the app logs."],
    ),
    "NPE_LOCATION_KEYWORD_SEARCH": SuggestedFix(
        fix_type="code_patch",
        summary="Make the keyword search null-safe for title, company name, location and required skills.",
        steps=[
            "Apply the known patch to StudentJobController.browseJobs (lines 85-88): treat a null field as "
            "'no match' instead of calling toLowerCase() on it.",
            "Also guard the location filter (line 94) the same way.",
            "Rebuild and redeploy the app.",
            "Fix the data: fill in the missing location / required_skills for the job.",
        ],
        code_change=CodeChange(
            file_path=f"{_SRC}/controller/StudentJobController.java",
            line=85,
            before="boolean matchesKeyword = j.getTitle().toLowerCase().contains(kw)\n"
                   "        || j.getCompany().getName().toLowerCase().contains(kw)\n"
                   "        || j.getLocation().toLowerCase().contains(kw)\n"
                   "        || j.getRequiredSkills().toLowerCase().contains(kw);",
            after="boolean matchesKeyword = containsIgnoreCase(j.getTitle(), kw)\n"
                  "        || (j.getCompany() != null && containsIgnoreCase(j.getCompany().getName(), kw))\n"
                  "        || containsIgnoreCase(j.getLocation(), kw)\n"
                  "        || containsIgnoreCase(j.getRequiredSkills(), kw);\n"
                  "// helper in the same class:\n"
                  "// private static boolean containsIgnoreCase(String s, String kw) {\n"
                  "//     return s != null && s.toLowerCase().contains(kw);\n"
                  "// }",
        ),
        verification=["GET /student/jobs?keyword=java returns HTTP 200.",
                      "No NullPointerException in the app logs."],
    ),
    "NPE_MIN_CGPA_ELIGIBILITY": SuggestedFix(
        fix_type="code_patch",
        summary="Treat a missing minimum CGPA as 'no CGPA requirement' in the eligibility check.",
        steps=[
            "Apply the known patch to EligibilityService.evaluate (line 141): only apply the CGPA rule when "
            "job.getMinCgpa() is not null.",
            "Rebuild and redeploy the app.",
            "Ask the recruiter/officer whether the job should have a CGPA cut-off and set min_cgpa if so.",
        ],
        code_change=CodeChange(
            file_path=f"{_SRC}/service/EligibilityService.java",
            line=141,
            before="if (student.getCgpa() == null || student.getCgpa() < job.getMinCgpa()) {",
            after="if (job.getMinCgpa() != null\n"
                  "        && (student.getCgpa() == null || student.getCgpa() < job.getMinCgpa())) {",
        ),
        verification=["GET /student/jobs/{id} returns HTTP 200 for the job without a minimum CGPA.",
                      "No NullPointerException in the app logs."],
    ),
    "INVALID_RESUME_FILENAME": SuggestedFix(
        fix_type="code_patch",
        summary="Reject blank file names explicitly and return a clearer message to the student.",
        steps=[
            "Apply the known patch to FileStorageService.storeResume (line 43): handle a blank file name "
            "separately from a non-.pdf name.",
            "Rebuild and redeploy the app.",
            "Tell the student to upload a file whose name ends in .pdf.",
        ],
        code_change=CodeChange(
            file_path=f"{_SRC}/service/FileStorageService.java",
            line=43,
            before="if (originalFilename == null || !originalFilename.toLowerCase().endsWith(\".pdf\")) {\n"
                   "    throw new IllegalArgumentException(\"Only PDF files are allowed (.pdf).\");\n"
                   "}",
            after="if (originalFilename == null || originalFilename.isBlank()) {\n"
                  "    throw new IllegalArgumentException(\"The uploaded file has no name. Please choose a PDF file.\");\n"
                  "}\n"
                  "if (!originalFilename.toLowerCase().endsWith(\".pdf\")) {\n"
                  "    throw new IllegalArgumentException(\"Only PDF files are allowed (.pdf).\");\n"
                  "}",
        ),
        verification=["Uploading a valid .pdf resume succeeds.",
                      "Uploading a blank-name file shows the new message instead of a server error."],
    ),
    "HIGH_CPU_SUSTAINED": SuggestedFix(
        fix_type="restart",
        summary="Restart the application container to stop the runaway workload, then find what was using the CPU.",
        steps=[
            "Before restarting (if possible), capture a thread dump: docker exec <app> jcmd 1 Thread.print",
            "Restart the app service: docker compose restart app",
            "Watch CPU for 5 minutes after the restart.",
            "If CPU climbs again, do not keep restarting: escalate to a developer with the thread dump.",
        ],
        verification=["App container is running and healthy.",
                      "CPU stays below the threshold for at least 5 minutes.",
                      "Home page and /student/jobs return HTTP 200."],
    ),
    "DB_CONNECTION_FAILURE": SuggestedFix(
        fix_type="restart",
        summary="Restart the existing MySQL service, keeping its data volume.",
        steps=[
            "Save the MySQL logs first: docker compose logs db --tail 200",
            "Restart only the database service: docker compose restart db (never 'down -v'; the volume must be kept).",
            "Wait until the db health check reports healthy (about 30 s); HikariCP reconnects automatically.",
            "If MySQL does not stay up, check disk space and memory on the host and escalate.",
        ],
        verification=["db container is running and healthy.",
                      "App logs show no new 'Communications link failure'.",
                      "Login and /student/jobs return HTTP 200."],
    ),
    "HIGH_CPU_TRANSIENT": SuggestedFix(
        fix_type="monitor",
        summary="No change needed: the CPU spike was short. Keep monitoring.",
        steps=[
            "Do not restart the application.",
            "Keep monitoring CPU; raise a new incident if it stays above the threshold for the sustained limit.",
        ],
        verification=["CPU returns below the threshold."],
    ),
    "DB_AUTH_FAILURE": SuggestedFix(
        fix_type="manual",
        summary="Fix the database credentials; restarting will not help.",
        steps=[
            "Compare SPRING_DATASOURCE_USERNAME / SPRING_DATASOURCE_PASSWORD in the app environment (.env / compose) "
            "with the MySQL user.",
            "Check the user and its grants in MySQL: SELECT user, host FROM mysql.user; SHOW GRANTS FOR '<user>'@'%';",
            "Correct the credentials (or the grant), then recreate the app container so it picks them up.",
        ],
        verification=["App logs show no 'Access denied for user'.",
                      "Login and /student/jobs return HTTP 200."],
    ),
    "DB_NETWORK_ISSUE": SuggestedFix(
        fix_type="manual",
        summary="The database is healthy: fix the connection path between the app and MySQL. Do not restart the DB.",
        steps=[
            "Check both containers are on the same network: docker network inspect <project>_default",
            "Check the host name in SPRING_DATASOURCE_URL matches the db service name (db) and port 3306.",
            "From the app container, test the connection: docker exec <app> sh -c 'nc -zv db 3306'",
            "Fix the network or the datasource URL, then restart the app (not the database).",
        ],
        verification=["App logs show no new connection errors.",
                      "Login and /student/jobs return HTTP 200."],
    ),
    "DB_CONNECTIVITY_UNVERIFIED": SuggestedFix(
        fix_type="manual",
        summary="Check the database container state first; the right fix depends on it.",
        steps=[
            "Run docker compose ps db (or docker inspect) and check status and health.",
            "If db is exited or unhealthy: follow the DB_CONNECTION_FAILURE fix (restart db, keep the volume).",
            "If db is running and healthy: check credentials (Access denied?) and the network / datasource URL.",
            "Update Monitoring so it always sends db_container in the incident report.",
        ],
        verification=["The database state is known and the matching fix is applied."],
    ),
    "UNKNOWN_ERROR": SuggestedFix(
        fix_type="manual",
        summary="No known fix: a developer must investigate the failing code path.",
        steps=[
            "Open the failing frame shown in failure_details.location and read the exception.",
            "Reproduce the request in the test copy (campus-test, port 8081), not in production.",
            "Write and test a fix; if it is a recurring error, add it as a new known patch in the Recovery Engine.",
        ],
        verification=["The failing request returns HTTP 200 in the test copy before deploying."],
    ),
}


def suggested_fix(incident_type: str, location: Optional[str] = None) -> SuggestedFix:
    fix = _FIXES.get(incident_type, _FIXES["UNKNOWN_ERROR"])
    if incident_type == "UNKNOWN_ERROR" and location:
        fix = fix.model_copy(update={"steps": [f"Start at {location}."] + fix.steps})
    return fix
