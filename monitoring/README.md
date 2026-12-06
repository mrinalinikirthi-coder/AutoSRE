# AutoSRE Monitoring Engine (Hackathon Build)

This service observes the **Campus PMS** Docker application and emits incident JSON to the AI Investigation Engine. It does not diagnose root cause, approve actions, or execute recovery. Those responsibilities remain with the AI Engine and Recovery Engine.

The implementation is intentionally scoped to exactly four AutoSRE scenarios:

1. `java_npe_package` — a `NullPointerException` associated with package handling in `StudentJobController.java`.
2. `java_npe_cgpa` — a `NullPointerException` associated with minimum CGPA handling in `EligibilityService.java`.
3. `sustained_high_cpu` — Campus PMS **app-container** CPU at or above the configured threshold for the configured continuous duration.
4. `mysql_connection_failure` — the MySQL container is stopped/unhealthy, or Campus PMS application logs contain a recognized MySQL connection failure.

Generic HTTP 500, generic app-unavailable, host CPU, memory, and disk alerts are deliberately **not emitted as additional incident types**. HTTP health and monitoring-host metrics are supporting observations only.

## Architecture

```text
Campus PMS Docker Compose project
  app container: Spring Boot / Java logs / CPU / memory / status
  db container:  MySQL status / health / logs
              |
              v
AutoSRE Monitoring Engine
  DockerObserver + HTTP health check + bounded recent log tail
  FailureDetector (exactly four scenarios + duplicate suppression)
  AlertGenerator (incident JSON)
              |
              v
AI Engine incident-receiver endpoint
              |
              v
AI Investigation Engine -> Recovery proposal JSON -> Recovery Engine
```

## Project structure

```text
autosre-monitoring/
├── app/
│   ├── alerts/alert_generator.py
│   ├── collectors/
│   │   ├── application_health.py
│   │   ├── docker_observer.py
│   │   └── system_metrics.py
│   ├── detection/failure_detector.py
│   ├── monitoring/monitor.py
│   ├── config.py
│   └── main.py
├── examples/                 # one sample incident JSON per agreed scenario
├── tests/                    # focused tests for the four scenarios and API
├── .env.example
├── docker-compose.monitoring.yml
├── Dockerfile
├── prometheus.yml
└── requirements.txt
```

## How each scenario is detected

### 1. Package NullPointerException

The collector reads the recent logs from the Campus PMS `app` container. The detector requires all of the following evidence in the log window:

- `NullPointerException`
- `StudentJobController.java`
- a package-related marker such as `package`, `getPackage`, or `packageId`

This intentionally avoids treating every NPE in the controller as the agreed package failure. If your application's actual exception message uses a different identifier, add that exact marker to the narrow classifier in `app/detection/failure_detector.py` after observing a real stack trace.

### 2. Minimum-CGPA NullPointerException

The detector requires:

- `NullPointerException`
- `EligibilityService.java`
- a CGPA-related marker such as `cgpa`, `minimumCgpa`, or `min_cgpa`

As above, verify the real stack trace and adjust the marker list if the Campus PMS source uses a different name. Do not broaden this to every exception in `EligibilityService.java`.

### 3. Sustained high CPU

CPU is obtained from Docker container statistics for the Campus PMS **app container**, not from `psutil` inside the monitoring container. The default prototype threshold is `90%` continuously for `120 seconds`; both are configurable. The timer resets when CPU drops below threshold or a sample is unavailable. The detector only reports the incident after the full duration is observed.

### 4. MySQL connection failure

The detector reports this scenario when either:

- the `db` container is stopped/dead/created or has Docker health status `unhealthy`; or
- Campus PMS app logs contain a recognized JDBC/MySQL connectivity marker (for example `Communications link failure`, `JDBCConnectionException`, or `Connection refused`).

A healthy MySQL container does not by itself prove that the application can connect. The app-log connection evidence is therefore also checked. This is a prototype-level diagnosis, not a complete diagnosis of every possible credentials/DNS/network misconfiguration.

## Monitoring -> AI JSON contract

The Monitoring Engine sends a JSON `POST` to `AI_ENGINE_INCIDENT_URL`. The AI Engine endpoint path is configurable because the final route must be agreed with the AI teammate. The sample default is illustrative, not a claim that your AI service already exposes that route.

```json
{
  "incident_id": "unique-id",
  "application": "Campus PMS",
  "incident_type": "sustained_high_cpu",
  "severity": "critical",
  "timestamp": "2026-12-04T12:00:00+00:00",
  "evidence": {
    "container": "app",
    "cpu_usage_percent": 96.5,
    "threshold_percent": 90.0,
    "sustained_duration_seconds": 120.0,
    "container_status": "running"
  },
  "logs": [],
  "source": "monitoring_engine"
}
```

See `examples/` for one example for each of the four scenarios. Monitoring sends observations and evidence only. It must not send a recovery action or execute one.

## Hackathon setup

### 1. Install locally (optional)

```bash
python -m venv .venv
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
# Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

### 2. Start Campus PMS first

Start your existing Campus PMS Compose project and confirm its `app` and `db` services are running. From the Campus PMS folder, run:

```bash
docker compose ps
```

Find the Docker network used by that Compose project:

```bash
docker network ls
```

The expected default in `.env.example` is `campus-pms-java-project_default`, based on the current Campus PMS Compose project name. If Docker shows a different network name, set `CAMPUS_PMS_NETWORK` in `.env` to the exact network name.

### 3. Configure `.env`

At minimum, check these values:

```dotenv
TARGET_APP_NAME=Campus PMS
TARGET_HEALTH_URL=http://app:8080/
DOCKER_ENABLED=true
DOCKER_APP_CONTAINER=app
DOCKER_DB_CONTAINER=db
CPU_CRITICAL_THRESHOLD=90
CPU_SUSTAINED_SECONDS=120
MONITORING_INTERVAL_SECONDS=10
AI_ENGINE_INCIDENT_URL=http://host.docker.internal:8100/ai/incidents
```

`DOCKER_APP_CONTAINER` and `DOCKER_DB_CONTAINER` are used as Compose service labels first (and as direct container names as a fallback). If the services in your Compose file are named differently, use those actual service names.

Set `AI_ENGINE_INCIDENT_URL` to the actual incident-receiver URL agreed with the AI Engine teammate. Do not point it directly at the Recovery Engine proposal endpoint: Monitoring sends an incident, while AI creates the recovery proposal.

### 4. Run the monitoring container

From this folder, with Docker Desktop/Engine running:

```bash
docker compose --env-file .env -f docker-compose.monitoring.yml up --build -d
```

Then check:

```bash
docker compose -f docker-compose.monitoring.yml logs -f autosre-monitoring
curl http://localhost:8001/health
curl http://localhost:8001/monitoring/status
curl http://localhost:8001/metrics/prometheus
```

Start monitoring using:

```bash
curl -X POST http://localhost:8001/monitoring/start
```

Or set `AUTO_START_MONITORING=true` in `.env` and recreate the service.

### 5. Run tests

```bash
pip install -r requirements.txt
pytest -q
```

Tests use fake observations and do not require a running Campus PMS or Docker Engine. A separate live integration check against your actual Compose containers is still required.

## Docker socket note — hackathon trade-off

The monitoring service mounts `/var/run/docker.sock` so the Docker SDK can inspect containers, read logs, and collect stats. **Access to the Docker socket is highly privileged and can effectively grant control over the Docker host.** The mount is not made safe merely by adding `:ro`; a read-only filesystem mount does not restrict Docker API operations. For this hackathon, run the monitoring service only on your own development machine and do not expose its API publicly. Never pass Docker socket access or Docker credentials to the AI model. The Monitoring Engine code only uses Docker reads; the Recovery Engine remains a separate component with its own allowlisted operations and approvals.

## Known prototype limitations

- The two Java detectors rely on the actual log containing the expected source filename and a package/CGPA marker. Verify the real Campus PMS stack traces and tune only those marker lists.
- CPU duration is measured from consecutive polling observations. With a 10-second interval, detection occurs on the first sample at or after the 120-second mark.
- MySQL detection covers container stopped/unhealthy and common app-side JDBC connection errors; it does not conclusively diagnose every credentials, DNS, or network issue.
- Recent logs are read from a bounded Docker log tail. This is adequate for a hackathon demo, not a durable log aggregation system.
- If Docker is unavailable, the service stays up but cannot detect container CPU, container state, or container logs. Check `/monitoring/status` and container logs for the Docker observation error.
- Prometheus is optional and only exposes measurements; it is not required for detection or incident delivery.
- No recovery is performed by this service.
