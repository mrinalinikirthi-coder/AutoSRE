"""Cause, and undo, the Campus PMS failures that AutoSRE recovers from, for a live demo.

    python demo/fault.py package     # a job loses its package  -> Browse Jobs with Min Package crashes
    python demo/fault.py cgpa        # a job loses its min CGPA -> Browse Jobs crashes
    python demo/fault.py restore     # put the job's values back
    python demo/fault.py reset-code  # undo AutoSRE's source patches and redeploy the original app
                                     # (the dashboard's "Reset demo" button runs restore + reset-code)

The Java crashes need a job with an empty value, which the app's own forms never
allow; this sets one directly in the demo database (one job, 'Systems Engineer').
The MySQL scenario needs no helper: stop the db container in Docker Desktop.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE = Path(__file__).resolve().parent / ".fault_state.json"
DB = "campus-pms-java-project-db-1"
PROJECT = "campus-pms-java-project"
JOB_TITLE = "Systems Engineer"
COLUMNS = {"package": "package_lpa", "cgpa": "min_cgpa"}
PATCHED_FILES = [
    "target-app/src/main/java/com/placement/controller/StudentJobController.java",
    "target-app/src/main/java/com/placement/service/EligibilityService.java",
]


def sql(statement: str) -> str:
    cmd = ["docker", "exec", DB, "sh", "-c",
           'mysql -N -u"$MYSQL_USER" -p"$MYSQL_PASSWORD" "$MYSQL_DATABASE" -e "$0"', statement]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        sys.exit(f"MySQL error: {proc.stderr.strip()}")
    return proc.stdout.strip()


def break_column(kind: str) -> None:
    column = COLUMNS[kind]
    row = sql(f"SELECT id, {column} FROM jobs WHERE title = '{JOB_TITLE}' LIMIT 1")
    if not row:
        sys.exit(f"No job titled '{JOB_TITLE}' found.")
    job_id, value = row.split("\t")
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    if value != "NULL":
        state[column] = {"job_id": job_id, "value": value}
        STATE.write_text(json.dumps(state, indent=2))
    sql(f"ALTER TABLE jobs MODIFY {column} DOUBLE NULL")
    sql(f"UPDATE jobs SET {column} = NULL WHERE id = {job_id}")
    page = "Browse Jobs with Min Package = 5" if kind == "package" else "Browse Jobs"
    print(f"Job '{JOB_TITLE}' (id {job_id}) now has no {column}. Open {page} as a student to see the crash.")


def restore() -> None:
    if not STATE.exists():
        print("Nothing to restore.")
        return
    for column, saved in json.loads(STATE.read_text()).items():
        sql(f"UPDATE jobs SET {column} = {float(saved['value'])} WHERE id = {int(saved['job_id'])}")
        print(f"Restored {column} = {saved['value']} for job id {saved['job_id']}.")
    STATE.unlink()


def reset_code() -> None:
    """Original (unpatched) source, MySQL running, and a freshly created app container.

    The new container also starts with empty logs, so Monitoring stops reporting
    the errors of the previous run.
    """
    subprocess.run(["git", "-C", str(ROOT), "checkout", "--", *PATCHED_FILES], check=True)
    subprocess.run(["docker", "start", DB], check=True, capture_output=True)
    print("Source restored. Rebuilding and redeploying the app (takes a few minutes)...")
    cmd = ["docker", "compose", "-p", PROJECT, "up", "-d", "--build", "--force-recreate", "--no-deps", "app"]
    for attempt in (1, 2):  # a redeploy that is still running elsewhere can make the first try fail
        proc = subprocess.run(cmd, cwd=ROOT / "target-app", capture_output=True, text=True)
        if proc.returncode == 0:
            print("Done.")
            return
        if attempt == 1:
            time.sleep(10)
    output = (proc.stderr or proc.stdout).strip().splitlines()
    sys.exit("Rebuilding the app failed: " + " | ".join(output[-3:]))


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else ""
    if action in COLUMNS:
        break_column(action)
    elif action == "restore":
        restore()
    elif action == "reset-code":
        reset_code()
    else:
        sys.exit(__doc__)
