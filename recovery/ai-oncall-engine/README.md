# AutoSRE Recovery Engine (Hackathon Prototype)

This service accepts JSON recovery proposals from the AI Engine and handles **exactly four** Campus PMS scenarios:

1. `java_npe_package` — null package value in `StudentJobController.java`.
2. `java_npe_cgpa` — null minimum CGPA in `EligibilityService.java`.
3. `sustained_high_cpu` — sustained high CPU in the application container.
4. `mysql_connection_failure` — MySQL database container unavailable/unhealthy.

No custom or fifth scenario is supported.

## Folder layout

Expected monorepo layout:

```text
AutoSRE/
├── target-app/                 # Campus PMS Spring Boot project
│   ├── Dockerfile
│   ├── docker-compose.yml
│   └── src/
└── recovery/
    └── ai-oncall-engine/       # This directory
```

## Setup (Windows PowerShell)

Run commands from `AutoSRE/recovery/ai-oncall-engine`:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env   # loaded by uvicorn --env-file below
```

The example `.env` uses `CAMPUS_PMS_ROOT=../../target-app` (relative to this folder). Edit it only if your folder layout differs. Do not commit `.env` or real credentials.

Important settings:

- `COMPOSE_PROJECT_NAME=campus-pms-java-project` must match the existing Campus PMS Compose project name. Verify with `docker compose ls` or `docker compose ps` before production demo.
- `APP_SERVICE=app` and `DB_SERVICE=db` must match `target-app/docker-compose.yml`.
- `CPU_THRESHOLD=90.0` and `CPU_DURATION_SECONDS=120` are prototype defaults. CPU proposals must include both a measured `cpu_percent` and `cpu_duration_seconds`; missing duration is rejected.

## Run

Ensure Docker Desktop is running and Campus PMS is already started. From this directory:

```powershell
uvicorn api:app --host 127.0.0.1 --port 8200 --env-file .env
```

Keep the API bound to localhost for the hackathon demo. The approval endpoints are not authenticated; do not expose this prototype to an untrusted network.

Port 8200 because the Monitoring Engine uses 8001; the AI Engine sends proposals to `http://localhost:8200/recovery/proposals` and receives feedback at `AI_FEEDBACK_URL` (`http://localhost:8100/ai/feedback`).

Health check: `GET http://127.0.0.1:8200/health`

## JSON workflow

- `POST /recovery/proposals` — AI submits a proposal.
- `POST /recovery/approvals` — human approves/rejects sandbox or production stage.
- `GET /recovery/incidents/{incident_id}` — inspect state and evidence.
- `POST /recovery/feedback` — external feedback record.

The engine enforces exactly these scenario/capability mappings:

| Scenario | Capability |
|---|---|
| `java_npe_package` | `apply_known_code_patch` |
| `java_npe_cgpa` | `apply_known_code_patch` |
| `sustained_high_cpu` | `restart_app` |
| `mysql_connection_failure` | `restart_database` |

Each incident requires human approval before sandbox testing and a second approval before production execution. A new proposal is blocked while an earlier proposal is awaiting approval or execution. Maximum proposals per incident defaults to three.

## What the sandbox proves

- Java patch scenarios: the AI proposal must include `sandbox_test` with the real Campus PMS request method, relative route, synthetic request data, the expected pre-patch failure status (normally 500), and the expected post-patch success status (normally 200). The sandbox sends the same request before and after patching; it refuses to pass if the original failure was not reproduced or the patched request does not recover. The example JSON files deliberately contain `REPLACE_WITH_...` placeholders: replace these with the actual controller routes and valid sandbox test data before running the demo. Maven tests/build and isolated Docker Compose startup are also checked.
- CPU scenario: starts a disposable CPU loop inside the isolated sandbox app, restarts that sandbox app, then checks HTTP startup. This tests the restart path; it does not prove the workload's root cause is permanently fixed.
- MySQL scenario: starts isolated app+MySQL, stops the sandbox DB to reproduce an outage, restarts it, then checks MySQL ping and app HTTP startup.

Sandbox resources use a generated project prefix and separate volumes. Cleanup removes volumes only for that generated sandbox project. Production volumes `mysql_data` and `campus_uploads` are never passed to sandbox cleanup.

## Production behavior

- Java patch: backup original source bytes, apply the approved patch, run Maven verification, build the app image, and recreate **only** the app service using `up -d --no-deps app`. MySQL and named volumes are not recreated. If deployment or HTTP health verification fails, restore the original source and attempt to rebuild/redeploy it.
- CPU: restart only the approved `app` container after checking measured CPU and sustained duration.
- MySQL: restart only the approved `db` container after inspection. A healthy/reachable DB is not blindly restarted.

This is a hackathon prototype, not a hardened production SRE platform. Keep it on localhost, use test data, and have a human watch every operation. Never run `docker compose down -v` against the Campus PMS project.

## Tests

```powershell
pytest -q
```

Unit tests use fakes/mocks for Docker behavior. Real sandbox integration additionally requires Docker Desktop, Maven, Java 17, the Campus PMS Dockerfile, and the target-app Compose file.
