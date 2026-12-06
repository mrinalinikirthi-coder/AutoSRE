# AutoSRE — AI-Powered On-Call Engineer

**Detect failures. Investigate intelligently. Test safely. Recover with confidence.**

AutoSRE is an AI-assisted incident investigation and recovery prototype that aims to automate the application incident response lifecycle while keeping humans in control of critical recovery decisions.

The project uses a **Campus Placement Management System (Campus PMS)** built with Spring Boot and MySQL as its target application.

---

## 1. The Problem

When an application fails, engineers often have to perform several tasks manually:

- Identify the failure and determine its scope.
- Collect application logs, metrics, and container evidence.
- Investigate the probable root cause.
- Decide on an appropriate recovery action.
- Test the proposed fix before applying it.
- Execute the recovery and verify that the application is healthy.

These steps can involve fragmented tools, manual hand-offs, and operational risks.

**AutoSRE aims to coordinate these activities through one controlled incident response workflow.**

## 2. Project Overview

AutoSRE consists of four main components:

| Component | Responsibility |
|---|---|
| Monitoring Engine | Observes application and container health, collects logs and metrics, and detects supported failures. |
| AI Investigation Engine | Analyses incident evidence, classifies the issue, and generates a structured recovery proposal. |
| Recovery Engine | Validates proposed actions, manages human approvals, tests fixes in isolation, and executes approved recovery procedures. |
| Dashboard | Provides a centralized view of component availability, incidents, proposals, and approvals. |

The AI Engine recommends actions but does not directly execute Docker commands or modify application files.

## 3. Architecture

```text
                 CAMPUS PMS
             Spring Boot + MySQL
                     |
                     v
             MONITORING ENGINE
          Health checks, logs, metrics
                     |
              Incident Evidence
                     |
                     v
          AI INVESTIGATION ENGINE
          Analysis and classification
                     |
             Recovery Proposal
                     |
                     v
              RECOVERY ENGINE
          Validation and approvals
                     |
                     v
             ISOLATED SANDBOX
           Reproduce and test fix
                     |
              Human Approval
                     |
                     v
           PRODUCTION RECOVERY
                     |
                     v
              VERIFICATION
                     |
                     v
                DASHBOARD
```

## 4. Supported Failure Scenarios

The current demonstration focuses on three predefined failure scenarios.

### 1. `java_npe_package`

- A `NullPointerException` associated with package handling in `StudentJobController.java`.
- Proposed recovery: apply an approved code patch.

### 2. `java_npe_cgpa`

- A `NullPointerException` associated with minimum CGPA handling in `EligibilityService.java`.
- Proposed recovery: apply an approved code patch.

### 3. `mysql_connection_failure`

- MySQL is stopped or unhealthy, or a recognized database connection failure is detected.
- Proposed recovery: inspect and restart the database service when the collected evidence supports an outage.

The prototype is intentionally limited to predefined scenarios. It does not treat every HTTP 500 error as automatically recoverable.

## 5. Incident Response Workflow

1. **Monitoring and Detection:** Observe application/container health and logs to identify a supported failure.
2. **Evidence Collection:** Collect relevant logs, container states, and incident context.
3. **AI Investigation:** Analyse the evidence, classify the incident, and identify a probable cause.
4. **Recovery Proposal:** Generate a structured proposal containing the recommended action, evidence, and risks.
5. **Proposal Validation:** Check the requested action against predefined recovery capabilities.
6. **Sandbox Approval:** Request human approval before testing the proposed recovery in an isolated environment.
7. **Sandbox Testing:** Reproduce the failure and test the proposed fix without changing production resources.
8. **Production Approval:** Request a separate human decision before production execution.
9. **Recovery and Verification:** Execute the approved action and independently verify application health.

## 6. Human-in-the-Loop Safety

Human approval is an essential part of AutoSRE.

- A reviewer must approve a proposal before sandbox testing.
- A separate approval is required before production execution.
- Recovery actions are restricted to predefined, allowlisted capabilities.
- Sandbox resources are isolated from production resources.
- Production database volumes are preserved during sandbox cleanup.
- Recovery results are independently verified.

The system is designed to avoid unrestricted execution of AI-generated commands.

## 7. Technology Stack

| Area | Technologies |
|---|---|
| Target Application | Java 17, Spring Boot, Spring Security, Thymeleaf |
| Database | MySQL 8 |
| Containerization | Docker, Docker Compose |
| Monitoring Engine | Python, FastAPI, Docker SDK |
| AI Investigation Engine | Python, FastAPI, Qwen2.5-Coder, LoRA, Rules Backend |
| Recovery Engine | Python, FastAPI, Docker SDK |
| Dashboard | Python, HTML, CSS, JavaScript |
| Testing | Pytest |
| Version Control | Git, GitHub |

**Hackathon demonstration:** The deterministic rules backend is used for the AI investigation workflow. Qwen2.5-Coder and LoRA support are included as model-related components of the project.

## 8. Repository Structure

```text
AutoSRE/
│
├── target-app/
│   └── Campus PMS Spring Boot application,
│       Dockerfile and Docker Compose configuration
│
├── monitoring/
│   ├── app/
│   │   ├── alerts/
│   │   ├── collectors/
│   │   ├── detection/
│   │   └── monitoring/
│   ├── examples/
│   ├── tests/
│   ├── Dockerfile
│   ├── docker-compose.monitoring.yml
│   └── requirements.txt
│
├── ai_engine/
│   ├── autosre_ai/
│   ├── data/
│   ├── samples/
│   ├── training/
│   ├── tests/
│   ├── demo.py
│   └── requirements.txt
│
├── recovery/
│   └── ai-oncall-engine/
│       ├── handlers/
│       ├── examples/
│       ├── tests/
│       ├── api.py
│       ├── approval_manager.py
│       ├── sandbox_manager.py
│       └── recovery_engine.py
│
├── demo/
│   ├── dashboard.py
│   └── fault.py
│
├── .gitignore
└── README.md
```

## 9. Prerequisites

Install the following before running the project:

- Java Development Kit (JDK) 17
- Python 3.10 or a compatible version for the project dependencies
- Docker Desktop with Docker Compose
- Git
- Maven or the Maven Wrapper included with the target application

Docker must be running for container-based monitoring and recovery operations.

## 10. Setup and Execution

AutoSRE consists of independently runnable services. Configure each component using its own example environment file before starting it.

### Step 1: Clone the repository

```bash
git clone https://github.com/mrinalinikirthi-coder/AutoSRE---1.git
cd AutoSRE---1
```

### Step 2: Configure the target application

Navigate to the target application directory:

```bash
cd target-app
```

Create your local environment file from `.env.example`:

```bash
copy .env.example .env
```

On Linux/macOS:

```bash
cp .env.example .env
```

Update the database and application settings in `.env`. Do not commit credentials or the local `.env` file.

Start Campus PMS:

```bash
docker compose up --build -d
```

Check the containers:

```bash
docker compose ps
```

The application is configured to use port `8080` by default:

```text
http://localhost:8080
```

### Step 3: Start the Monitoring Engine

Open another terminal:

```bash
cd monitoring
```

Create and configure the environment file:

```bash
copy .env.example .env
```

On Linux/macOS, use `cp .env.example .env`.

Check the target application's Docker network and update `CAMPUS_PMS_NETWORK` in `.env` if necessary.

Start the Monitoring Engine:

```bash
docker compose --env-file .env -f docker-compose.monitoring.yml up --build -d
```

Check its health:

```text
http://localhost:8001/health
```

Check monitoring status:

```text
http://localhost:8001/monitoring/status
```

Start monitoring using:

```bash
curl -X POST http://localhost:8001/monitoring/start
```

### Step 4: Start the AI Investigation Engine

Open another terminal:

```bash
cd ai_engine
```

Create a virtual environment:

```bash
python -m venv .venv
```

Activate it on Windows:

```bash
.venv\Scripts\activate
```

On Linux/macOS:

```bash
source .venv/bin/activate
```

Install the runtime dependencies:

```bash
pip install -r requirements.txt
```

Create the environment file:

```bash
copy .env.example .env
```

On Linux/macOS, use `cp .env.example .env`.

Configure the AI-to-Recovery Engine URL and other settings in `.env`.

Run the AI Engine:

```bash
uvicorn autosre_ai.api:app --host 127.0.0.1 --port 8100
```

Health endpoint:

```text
http://localhost:8100/health
```

### Step 5: Start the Recovery Engine

Open another terminal:

```bash
cd recovery/ai-oncall-engine
```

Create and activate a virtual environment:

```bash
python -m venv .venv
```

Windows:

```bash
.venv\Scripts\activate
```

Linux/macOS:

```bash
source .venv/bin/activate
```

Install dependencies:

```bash
pip install -r requirements.txt
```

Create the environment file:

```bash
copy .env.example .env
```

On Linux/macOS, use `cp .env.example .env`.

Check the Compose project name, application path, and service names in `.env` before running recovery operations.

Start the Recovery Engine:

```bash
uvicorn api:app --host 127.0.0.1 --port 8200 --env-file .env
```

Health endpoint:

```text
http://localhost:8200/health
```

Keep the Recovery Engine bound to localhost for the hackathon demonstration.

### Step 6: Start the Dashboard

From the repository root, open another terminal and run:

```bash
python demo/dashboard.py
```

Open the dashboard at:

```text
http://localhost:9000
```

The dashboard provides a centralized view of the AutoSRE workflow. Ensure the relevant services are running and their configured endpoints are reachable.

**Note:** Service URLs, environment variables, Docker network names, and integration endpoints must match your local configuration. Refer to the individual component README files for component-specific details.

## 11. Demonstration Walkthrough

A typical demonstration follows this sequence:

1. Start Campus PMS, MySQL, and the AutoSRE services.
2. Open the dashboard and check component availability.
3. Trigger one of the three supported failure scenarios.
4. Inspect the detected incident and collected evidence.
5. Review the AI investigation and recovery proposal.
6. Approve sandbox testing.
7. Inspect sandbox reproduction and verification results.
8. Review and approve production recovery.
9. Inspect the final production verification result.

Demonstrate one scenario at a time and restore the demo environment afterward.

## 12. Testing

The individual components include their own test suites.

Run the AI Engine tests:

```bash
cd ai_engine
pytest -q
```

Run the Monitoring Engine tests:

```bash
cd monitoring
pytest -q
```

Run the Recovery Engine tests:

```bash
cd recovery/ai-oncall-engine
pytest -q
```

Unit tests use mocks or simulated observations for selected behaviors. Live integration testing additionally requires Docker, the Campus PMS environment, and correctly configured service connections.

## 13. Scope and Limitations

### What the prototype demonstrates

- Detection of three predefined failure scenarios.
- Evidence-based AI incident investigation.
- Structured recovery proposals.
- Human-approved sandbox and production recovery steps.
- Recovery verification.

### What the prototype does not claim

- Universal root-cause analysis.
- Autonomous recovery without human approval.
- Guaranteed permanent resolution.
- Diagnosis of every possible database issue.
- A hardened, multi-tenant production SRE platform.

AutoSRE is a hackathon prototype focused on a controlled Campus PMS environment.

## 14. Future Enhancements

- Expand support to additional failure scenarios.
- Integrate more observability platforms.
- Improve investigation using incident history.
- Strengthen sandbox isolation and resource controls.
- Add audit logs, recovery analytics, and role-based approvals.
- Support multiple applications and environments.

---

## Project Team

Developed by a team of four student developers as a hackathon project.

## License

No license has been specified yet. Add a license file if the project is intended for open-source distribution.

---

**AutoSRE — Detect failures. Investigate intelligently. Test safely. Recover with confidence.**
