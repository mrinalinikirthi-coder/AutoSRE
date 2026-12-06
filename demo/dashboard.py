"""AutoSRE live dashboard: one page showing Campus PMS and all three engines.

It reads the engines' GET endpoints and `docker ps`. Its actions are the demo
buttons that cause a failure (see demo/fault.py) and the Approve / Reject buttons,
which send the clicked decision to the Recovery Engine's POST /recovery/approvals
as DASHBOARD_REVIEWER (default "on-call engineer"). Nothing is approved without that click.

Run:   python demo/dashboard.py        then open http://localhost:9000
Only the Python standard library is needed. The page refreshes in place every 3 seconds.
"""

from __future__ import annotations

import html
import http.cookiejar
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import fault

APP_URL = os.environ.get("APP_URL", "http://localhost:8080/")
MONITORING_URL = os.environ.get("MONITORING_URL", "http://127.0.0.1:8001")
AI_URL = os.environ.get("AI_URL", "http://127.0.0.1:8100")
RECOVERY_URL = os.environ.get("RECOVERY_URL", "http://127.0.0.1:8200")
COMPOSE_PROJECT = os.environ.get("COMPOSE_PROJECT_NAME", "campus-pms-java-project")
PORT = int(os.environ.get("DASHBOARD_PORT", "9000"))
REVIEWER = os.environ.get("DASHBOARD_REVIEWER", "on-call engineer")
SEP = "--attempt-"  # proposal_id the AI Engine gives the Recovery Engine: "<ai incident id>--attempt-<n>"


def get_json(url: str, timeout: float = 4.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8")), None
    except urllib.error.HTTPError as e:
        return None, f"HTTP {e.code}"
    except Exception as e:  # noqa: BLE001 - shown on the page
        return None, f"not reachable ({type(e).__name__})"


def app_status() -> str:
    try:
        with urllib.request.urlopen(APP_URL, timeout=4) as r:
            return f"HTTP {r.status}"
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code}"
    except Exception:  # noqa: BLE001
        return "not responding"


def containers() -> list[tuple[str, str]]:
    try:
        out = subprocess.run(
            ["docker", "ps", "-a", "--filter", f"label=com.docker.compose.project={COMPOSE_PROJECT}",
             "--format", "{{.Names}}\t{{.Status}}"], capture_output=True, text=True, timeout=10).stdout
        rows = [tuple(line.split("\t", 1)) for line in out.splitlines() if "\t" in line]
        sandbox = subprocess.run(["docker", "ps", "--filter", "name=autosre_sandbox", "--format", "{{.Names}}\t{{.Status}}"],
                                 capture_output=True, text=True, timeout=10).stdout
        rows += [tuple(line.split("\t", 1)) for line in sandbox.splitlines() if "\t" in line]
        return rows  # type: ignore[return-value]
    except Exception:  # noqa: BLE001
        return [("docker", "not reachable")]


def e(x) -> str:
    return html.escape("" if x is None else str(x))


def tone(text) -> str:
    """good / bad / wait: the colour a status is shown in."""
    t = ("" if text is None else str(text)).upper()
    good = ("RECOVERED", "RESOLVED", "HTTP 200", "UP", "HEALTHY", "RUNNING", "OK", "PASSED", "TRUE")
    bad = ("FAILED", "EXITED", "NOT ", "REJECTED", "CLOSED", "ESCALATE", "UNHEALTHY", "FALSE", "DEAD", "STOPPED")
    return "bad" if any(b in t for b in bad) else "good" if any(g in t for g in good) else "wait"


def badge(text) -> str:
    return f'<span class="b {tone(text)}">{e(text)}</span>'


LAST_REC: list = [None]
RESET_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".last_reset")
RESET = {"running": False, "status": ""}


def reset_since() -> str:
    """UTC ISO time of the last demo reset; incidents older than that are not shown."""
    try:
        return open(RESET_FILE, encoding="utf-8").read().strip()
    except OSError:
        return ""


def run_reset() -> None:
    try:
        RESET["status"] = "Restoring job data and the original source, rebuilding the website..."
        fault.restore()
        fault.reset_code()
        RESET["status"] = "Waiting for the website to start..."
        for _ in range(100):
            if app_status() == "HTTP 200":
                break
            time.sleep(3)
        since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
        with open(RESET_FILE, "w", encoding="utf-8") as f:
            f.write(since)
        RESET["status"] = f"Reset done ({app_status()}). Campus PMS is back to normal; pick a failure to trigger."
    except SystemExit as exc:
        RESET["status"] = f"Reset failed: {exc}"
    except Exception as exc:
        RESET["status"] = f"Reset failed: {exc}"
    finally:
        RESET["running"] = False


def collect() -> dict:
    mon, mon_err = get_json(f"{MONITORING_URL}/monitoring/status")
    # The Recovery Engine answers nothing else while it runs a sandbox or production
    # step (minutes), so ask briefly and fall back to its last answer meanwhile.
    rec, rec_err = get_json(f"{RECOVERY_URL}/recovery/incidents", timeout=3)
    if rec_err is None:
        LAST_REC[0] = rec
    elif LAST_REC[0] is not None:
        rec, rec_err = LAST_REC[0], ("busy running a step" if RUNNING else rec_err)
    ai_health, ai_err = get_json(f"{AI_URL}/health")

    since = reset_since()
    incidents: dict[str, dict] = {}
    for inc in (mon or {}).get("active_incidents", []):
        if inc.get("timestamp", "") >= since:
            incidents.setdefault(inc["incident_id"], {})["monitoring"] = inc
    for r in rec or []:
        if r.get("created_at", "") < since:
            continue
        for p in r.get("proposals", []):
            pid = p.get("proposal_id", "")
            if SEP in pid:
                incidents.setdefault(pid.rsplit(SEP, 1)[0], {})["recovery"] = r
    for iid, d in incidents.items():
        d["ai"], d["ai_err"] = get_json(f"{AI_URL}/ai/incidents/{iid}")
    return {"mon": mon, "mon_err": mon_err, "rec_err": rec_err, "ai_health": ai_health, "ai_err": ai_err,
            "incidents": incidents, "app": app_status(), "containers": containers()}


def latest_proposal(ai: dict) -> dict:
    p = (ai or {}).get("proposals") or []
    if not p:
        return {}
    p = p[-1]
    p = p.get("proposal", p)
    return json.loads(p) if isinstance(p, str) else p


RUNNING: dict[str, tuple] = {}   # incident_id -> (stage, start epoch) while an approval is being executed
SNAPSHOT_SANDBOX: list = [[]]    # sandbox containers seen by the background poller
RESULTS: dict[str, str] = {}   # incident_id -> outcome of the last decision sent from this page


def send_decision(form: dict) -> None:
    """POST the reviewer's decision; the Recovery Engine answers when the stage has finished (minutes)."""
    iid = form["incident_id"]
    body = json.dumps({k: form[k] for k in ("incident_id", "proposal_id", "stage", "decision", "reviewer", "reason")}).encode()
    req = urllib.request.Request(f"{RECOVERY_URL}/recovery/approvals", data=body,
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=1800) as r:
            res = json.loads(r.read().decode())
        RESULTS[iid] = f"{form['stage']} {form['decision']} by {form['reviewer']}: {res.get('state')}. {res.get('message', '')}"
    except urllib.error.HTTPError as exc:
        RESULTS[iid] = f"Recovery Engine refused the decision (HTTP {exc.code}): {exc.read().decode()[:300]}"
    except Exception as exc:
        RESULTS[iid] = f"Could not reach the Recovery Engine: {exc}"
    finally:
        RUNNING.pop(iid, None)


def approval_hint(rec: dict) -> str:
    iid = rec["incident_id"]
    out = f'<div class=note>{e(RESULTS[iid])}</div>' if iid in RESULTS else ""
    if iid in RUNNING:
        stage, started = RUNNING[iid]
        sandbox = [c for c in SNAPSHOT_SANDBOX[0]]
        boxes = "".join(f"<li><span class='dot {tone(st)}'></span>{e(n)} <small>{e(st)}</small></li>" for n, st in sandbox) \
            or "<li><span class='dot wait'></span>preparing an isolated copy of Campus PMS...</li>"
        steps = ("Builds an isolated copy of Campus PMS, reproduces the failure, applies the fix, runs the tests and "
                 "checks the failing request again" if stage == "sandbox" else
                 "Applies the fix to the real Campus PMS, rebuilds and restarts it, and checks the failing request again")
        return out + (f'<div class="hitl run"><div class=hitl-head><span class=spin></span>'
                      f'<b>Running the {e(stage)} step</b><span class="elapsed mono" data-start="{started}">0:00</span></div>'
                      f'<p>{steps}. This takes a few minutes.</p>'
                      + (f'<div class=sbx-title>Sandbox containers right now</div><ul class=sbx>{boxes}</ul>'
                         if stage == "sandbox" else "")
                      + '</div>')
    state = rec.get("state", "")
    stage = {"AWAITING_SANDBOX_APPROVAL": "sandbox", "AWAITING_PRODUCTION_APPROVAL": "production"}.get(state)
    if not stage:
        return out
    what = ("test this fix in an isolated sandbox copy" if stage == "sandbox"
            else "apply this fix to the real Campus PMS and verify it")
    hidden = "".join(f'<input type=hidden name={k} value="{e(v)}">' for k, v in
                     (("incident_id", iid), ("proposal_id", rec.get("active_proposal_id")), ("stage", stage)))
    # Buttons are type=button and fill the hidden fields themselves: a disabled submit
    # button is not sent, and the click must show feedback before the page reloads.
    approve_js = ("var f=this.form;f.elements['decision'].value='approved';"
                  f"this.innerHTML='&#9203; Starting the {stage} step...';this.disabled=true;this.classList.add('busy');"
                  "f.querySelector('.plain').disabled=true;f.submit();")
    reject_js = ("var r=prompt('Why reject?');if(!r)return;var f=this.form;"
                 "f.elements['reason'].value=r;f.elements['decision'].value='rejected';"
                 "this.innerHTML='Rejecting...';this.disabled=true;this.classList.add('busy');f.submit();")
    return out + (f'<form class=hitl method=post action="/decide">{hidden}'
                  '<input type=hidden name=reason value=""><input type=hidden name=decision value="">'
                  f'<div class=hitl-head><span class=hand>!</span><b>Human approval required &middot; {stage}</b></div>'
                  f'<p>AutoSRE wants to {what}. Nothing runs until you approve.</p><div class=actions>'
                  f'<button type=button class="btn ok" onclick="{approve_js}">&#10003; Approve {stage}</button>'
                  f'<button type=button class="btn plain" onclick="{reject_js}">Reject</button></div></form>')


DEMO_STUDENT = ("aarav.sharma@college.edu", "Student@123")  # seeded by Campus PMS
TRIGGERS = {
    "package": ("Java crash: package filter", "/student/jobs?minPackage=5"),
    "cgpa": ("Java crash: CGPA eligibility", "/student/jobs"),
    "db": ("Database down", None),
}
TRIGGER_INFO = {
    "package": "A job loses its package value, so Browse Jobs with a minimum package throws a NullPointerException.",
    "cgpa": "A job loses its minimum CGPA, so the student eligibility check throws a NullPointerException.",
    "db": "The MySQL container stops, so every page that needs data fails to connect.",
}


def visit_as_student(path: str) -> int:
    """Sign in as the demo student and open `path`, the way a user would hit the bug."""
    base = APP_URL.rstrip("/")
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    page = opener.open(base + "/login", timeout=10).read().decode("utf-8", "replace")
    token = re.search(r'name="_csrf"\s+value="([^"]+)"', page)
    form = {"email": DEMO_STUDENT[0], "password": DEMO_STUDENT[1], **({"_csrf": token.group(1)} if token else {})}
    opener.open(base + "/login", data=urllib.parse.urlencode(form).encode(), timeout=10).read()
    try:
        return opener.open(base + path, timeout=40).status
    except urllib.error.HTTPError as exc:
        return exc.code


PATCHED_FILE = {"package": fault.PATCHED_FILES[0], "cgpa": fault.PATCHED_FILES[1]}


def already_fixed(kind: str) -> str:
    """Name of the source file AutoSRE patched for this bug, if the patch is still in place."""
    path = PATCHED_FILE.get(kind)
    if not path:
        return ""
    diff = subprocess.run(["git", "-C", str(fault.ROOT), "diff", "--quiet", "--", path], capture_output=True)
    return path.rsplit("/", 1)[-1] if diff.returncode == 1 else ""


def trigger(kind: str) -> str:
    if RESET["running"]:
        return "A reset is still running; wait until it says done."
    if kind == "reset":
        RESET["running"] = True
        RESET["status"] = "Starting the reset..."
        threading.Thread(target=run_reset, daemon=True).start()
        return "Resetting the demo. This rebuilds the website and takes a few minutes."
    try:
        if kind == "db":
            subprocess.run(["docker", "stop", fault.DB], capture_output=True, text=True, check=True, timeout=60)
            return "MySQL stopped. Watch the incident appear below."
        if kind == "restore":
            fault.restore()
            return "Job data restored."
        fixed = already_fixed(kind)
        if fixed:
            return (f"AutoSRE already fixed this bug in the last run ({fixed} is patched), so it cannot crash. "
                    "Click Reset demo, wait until it says done, then click this button again.")
        fault.break_column(kind)
        status = visit_as_student(TRIGGERS[kind][1])
        return (f"Broke job '{fault.JOB_TITLE}' and opened {TRIGGERS[kind][1]} as a student: "
                f"HTTP {status}. Watch the incident appear below.")
    except SystemExit as exc:  # fault.py reports problems with sys.exit
        return f"Could not trigger: {exc}"
    except Exception as exc:
        return f"Could not trigger: {exc}"


ICONS = {
    "logo": ('<svg viewBox="0 0 32 32" width="38" height="38" aria-hidden="true">'
             '<path d="M16 2 4 7v8c0 7.5 5.1 13.6 12 15 6.9-1.4 12-7.5 12-15V7z" fill="#0c4a5e" stroke="#22d3ee" stroke-width="1.5"/>'
             '<path d="M8 17h4l2-5 3 9 2-6 1 2h4" fill="none" stroke="#e6fbff" stroke-width="2" '
             'stroke-linecap="round" stroke-linejoin="round"/></svg>'),
    "app": '<rect x="3" y="5" width="26" height="22" rx="3"/><path d="M3 11h26M7 8h.01M10 8h.01"/>',
    "monitor": '<path d="M3 17h6l3-8 5 15 3-10 2 3h7"/>',
    "ai": '<rect x="8" y="8" width="16" height="16" rx="3"/><path d="M12 3v5M20 3v5M12 24v5M20 24v5M3 12h5M3 20h5M24 12h5M24 20h5M13 16h6"/>',
    "recovery": '<path d="M26 16a10 10 0 1 1-3-7.1"/><path d="M26 4v6h-6"/><path d="m12 16 3 3 6-6"/>',
    "bug": '<path d="M12 9a4 4 0 0 1 8 0v2h-8zM10 13h12v6a6 6 0 0 1-12 0zM16 13v12M4 15h6M22 15h6M5 23l5-2M27 23l-5-2M6 7l4 4M26 7l-4 4"/>',
    "db": '<ellipse cx="16" cy="7" rx="10" ry="4"/><path d="M6 7v18c0 2.2 4.5 4 10 4s10-1.8 10-4V7M6 16c0 2.2 4.5 4 10 4s10-1.8 10-4"/>',
    "reset": '<path d="M5 16a11 11 0 1 0 3.2-7.8"/><path d="M5 4v6h6"/>',
    "server": '<rect x="4" y="4" width="24" height="10" rx="2"/><rect x="4" y="18" width="24" height="10" rx="2"/><path d="M9 9h.01M9 23h.01"/>',
}


def icon(name: str, size: int = 22) -> str:
    return (f'<svg viewBox="0 0 32 32" width="{size}" height="{size}" fill="none" stroke="currentColor" '
            f'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{ICONS[name]}</svg>')


def trigger_panel(msg: str) -> str:
    resetting = RESET["running"]
    lock = " disabled" if resetting else ""
    cards = "".join(
        f'<form method=post action="/trigger/{k}"><button class="chaos"{lock} onclick="this.classList.add(\'busy\');'
        f'this.querySelector(\'.ct\').textContent=\'Injecting failure...\';">'
        f'<span class=ci>{icon("db" if k == "db" else "bug")}</span>'
        f'<span class=ct>{e(label)}</span><span class=cd>{e(TRIGGER_INFO[k])}</span></button></form>'
        for k, (label, _) in TRIGGERS.items())
    cards += ('<form method=post action="/trigger/reset"><button class="chaos reset"' + lock +
              ' onclick="this.classList.add(\'busy\');this.querySelector(\'.ct\').textContent=\'Starting reset...\';">'
              f'<span class=ci>{icon("reset")}</span><span class=ct>Reset demo</span>'
              '<span class=cd>Restores the data and the original buggy code, then redeploys Campus PMS. '
              'Do this before each failure.</span></button></form>')
    note = f'<div class=toast>{e(msg)}</div>' if msg else ""
    if resetting or RESET["status"]:
        spin = "<span class=spin></span>" if resetting else ""
        note += f'<div class="toast{" run" if resetting else ""}">{spin}<b>Reset:</b> {e(RESET["status"])}</div>'
    return ('<section class=panel><div class=ph><div><h2>Failure injection</h2>'
            '<p>Break Campus PMS the way a real production bug would. AutoSRE takes it from there.</p></div></div>'
            f'<div class=chaos-grid>{cards}</div>{note}</section>')


def overall(d: dict) -> tuple[str, str]:
    states = [(x.get("recovery") or {}).get("state", "") for x in d["incidents"].values()]
    if RUNNING:
        return "run", "Automated recovery in progress"
    if any(s.startswith("AWAITING") for s in states):
        return "wait", "Waiting for human approval"
    if any(s != "RECOVERED" for s in states):
        return "bad", "Incident detected"
    if d["app"] != "HTTP 200":
        return "bad", "Campus PMS is not responding"
    return "good", "All systems operational"


def pipeline(d: dict) -> str:
    mon = d["mon"] or {}
    active = bool(d["incidents"]) and overall(d)[0] != "good"
    rec_status = "busy running a step" if RUNNING else (d["rec_err"] or "ok")
    nodes = [
        ("app", "Campus PMS", "The live placement portal", d["app"], APP_URL),
        ("monitor", "Monitoring", f"Health, logs and containers every {mon.get('monitoring_interval_seconds', '?')}s",
         ("running" if mon.get("is_running") else "stopped") if mon else d["mon_err"], f"{MONITORING_URL}/docs"),
        ("ai", "AI engine", f"Finds the root cause and proposes a fix",
         "ok" if d["ai_health"] else d["ai_err"], f"{AI_URL}/docs"),
        ("recovery", "Recovery engine", "Proves the fix in a sandbox, then repairs production",
         rec_status, f"{RECOVERY_URL}/docs"),
    ]
    parts = []
    for i, (ic, name, role, status, link) in enumerate(nodes):
        t = "run" if ic == "recovery" and RUNNING else tone(status)
        if i:
            parts.append(f'<div class="wire{" live" if active else ""}"><span></span></div>')
        parts.append(f'<a class="node {t}" href="{e(link)}" target=_blank><span class=ni>{icon(ic, 26)}</span>'
                     f'<span class=nt>{e(name)}</span><span class=nr>{e(role)}</span>'
                     f'<span class=ns><span class="dot {t}"></span>{e(status)}</span></a>')
    return ('<section class=panel><div class=ph><div><h2>Self-healing pipeline</h2>'
            '<p>Every failure flows left to right. A human approves before anything changes.</p></div></div>'
            f'<div class=pipe>{"".join(parts)}</div></section>')


def kpis(d: dict) -> str:
    states = [(x.get("recovery") or {}).get("state", "") for x in d["incidents"].values()]
    open_n = sum(s != "RECOVERED" for s in states)
    tiles = [
        ("Campus PMS", d["app"], tone(d["app"])),
        ("Open incidents", open_n, "bad" if open_n else "good"),
        ("Awaiting approval", sum(s.startswith("AWAITING") for s in states),
         "wait" if any(s.startswith("AWAITING") for s in states) else "mute"),
        ("Recovered", sum(s == "RECOVERED" for s in states), "good" if "RECOVERED" in states else "mute"),
        ("Health checks run", (d["mon"] or {}).get("cycles_completed", "-"), "cyan"),
    ]
    return "<section class=kpis>" + "".join(
        f'<div class="kpi {t}"><div class=kl>{e(label)}</div><div class=kv>{e(value)}</div></div>'
        for label, value, t in tiles) + "</section>"


def infra(d: dict) -> str:
    rows = "".join(
        f'<li><span class="dot {tone(s)}"></span><span class=cn>{e(n)}'
        + (' <span class=tag>sandbox</span>' if n.startswith("autosre_sandbox") else "")
        + f'</span><span class=cs>{e(s)}</span></li>'
        for n, s in d["containers"]) or "<li>no containers</li>"
    return ('<section class=panel><div class=ph><div><h2>Infrastructure</h2>'
            f'<p>Docker containers of Campus PMS and any AutoSRE sandbox</p></div>{icon("server")}</div>'
            f'<ul class=infra>{rows}</ul></section>')


def stepper(m, ai, rec) -> str:
    p = latest_proposal(ai)
    state = (rec or {}).get("state", "")
    rp = ((rec or {}).get("proposals") or [{}])[-1]
    sb, pr = rp.get("sandbox_result") or {}, rp.get("production_result") or {}
    run = RUNNING.get(rec["incident_id"], (None,))[0] if rec else None

    def st(done, active=False, fail=False):
        return "fail" if fail else "done" if done else "active" if active else "todo"

    steps = [
        ("Detected", "Monitoring", "done"),
        ("Diagnosed", "AI engine", st(bool(p), active=not p)),
        ("Sandbox test", "Recovery", st(sb.get("passed"), state == "AWAITING_SANDBOX_APPROVAL" or run == "sandbox",
                                        bool(sb) and not sb.get("passed"))),
        ("Production fix", "Recovery", st(pr.get("success"), state == "AWAITING_PRODUCTION_APPROVAL" or run == "production",
                                          bool(pr) and not pr.get("success"))),
        ("Recovered", "Verified", st(state == "RECOVERED", fail=bool(state) and tone(state) == "bad")),
    ]
    return "<ol class=stepper>" + "".join(
        f'<li class={c}><span class=sd>{"&#10003;" if c == "done" else "&#10005;" if c == "fail" else i + 1}</span>'
        f'<span class=sl>{e(label)}</span><span class=ss>{e(sub)}</span></li>'
        for i, (label, sub, c) in enumerate(steps)) + "</ol>"


def incident_card(iid: str, x: dict) -> str:
    m, ai, rec = x.get("monitoring"), x.get("ai"), x.get("recovery")
    p = latest_proposal(ai)
    state = (rec or {}).get("state") or ("DIAGNOSING" if not ai else "NO RECOVERY PROPOSAL")
    kind = (m or {}).get("incident_type") or p.get("incident_type") or "incident"
    running = rec and rec["incident_id"] in RUNNING
    t = "run" if running else "wait" if state.startswith("AWAITING") else tone(state) if state != "DIAGNOSING" else "bad"

    cols = []
    cols.append(f"<div class=pane><h3>{icon('monitor', 16)} Monitoring detected</h3>" +
                (f"{badge(m['incident_type'])}<div class=meta>{e(m['timestamp'])}</div><p>{e(m.get('summary'))}</p>"
                 if m else "<p class=muted>No longer active in Monitoring: the symptom is gone.</p>") + "</div>")
    if ai:
        act = (p.get("proposed_action") or {}).get("action") or "none"
        cols.append(f"<div class=pane><h3>{icon('ai', 16)} AI engine diagnosed</h3>"
                    f"<div class=chips>{badge(p.get('incident_type'))}<span class=arrow>&rarr;</span>{badge(act)}</div>"
                    f"<p><b>Root cause:</b> {e(p.get('probable_cause'))}</p>"
                    f"<div class=kvs><span>Confidence</span><b>{e(p.get('confidence'))}</b>"
                    f"<span>AI status</span>{badge(ai.get('status'))}</div>"
                    + "".join(f"<div class=meta>feedback: {e(f['stage'])} / {e(f['outcome'])}: {e(f['reason'])}</div>"
                              for f in ai.get("feedback", [])) + "</div>")
    else:
        cols.append(f"<div class=pane><h3>{icon('ai', 16)} AI engine</h3>{badge(x.get('ai_err') or 'no record')}</div>")
    if rec:
        rp = rec["proposals"][-1]
        sb, pr, fv = rp.get("sandbox_result") or {}, rp.get("production_result") or {}, rp.get("final_verification") or {}
        cols.append(f"<div class=pane><h3>{icon('recovery', 16)} Recovery engine</h3>"
                    f"{badge(rec['state'])}<div class=meta>{e(rec['incident_id'])} &middot; pattern "
                    f"{e(rec.get('matched_pattern_id'))} &middot; {e(rp['capability'])} &rarr; {e(rp['target_service'])}</div>"
                    + (f"<div class=result><b>Sandbox test</b> {badge('passed' if sb.get('passed') else 'failed')}"
                       f"<p>{e(sb.get('error') or sb.get('test_scope') or '')}</p></div>" if sb else "")
                    + (f"<div class=result><b>Production</b> {badge('passed' if pr.get('success') else 'failed')}"
                       f"<p>{e(pr.get('error') or fv.get('summary') or '')}</p></div>" if pr else "")
                    + approval_hint(rec) + "</div>")
    else:
        note = ("not sent: " + (p.get("decision") or "")) if ai else ""
        cols.append(f"<div class=pane><h3>{icon('recovery', 16)} Recovery engine</h3>"
                    f"<p class=muted>{e(note) or 'Waiting for a proposal from the AI engine.'}</p></div>")
    when = (m or {}).get("timestamp") or (rec or {}).get("created_at") or ""
    return (f'<article class="incident {t}"><header><div><div class=itype>{e(kind)}</div>'
            f'<div class="iid mono">{e(iid)}{" &middot; " + e(when[:19].replace("T", " ")) + " UTC" if when else ""}</div></div>'
            f'{"<span class='b run'>RECOVERY RUNNING</span>" if running else badge(state)}</header>'
            f'{stepper(m, ai, rec)}<div class=panes>{"".join(cols)}</div></article>')


def render(d: dict, msg: str = "") -> str:
    t, headline = overall(d)
    incidents = "".join(incident_card(iid, x) for iid, x in
                        sorted(d["incidents"].items(), key=lambda kv: kv[0], reverse=True))
    empty = ('<div class="panel empty"><div class=big>&#10003;</div><h3>No open incidents</h3>'
             '<p>Campus PMS is healthy. Inject a failure above and watch AutoSRE detect, diagnose and recover it.</p></div>')
    return f"""<!DOCTYPE html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>AutoSRE &middot; Control room</title>
<style>{CSS}</style><script>{JS}</script></head><body>
<header class=top><div class=brand>{ICONS['logo']}<div><div class=name>AutoSRE</div>
<div class=tag-line>Autonomous detection, diagnosis &amp; recovery for Campus PMS</div></div></div>
<div class="status {t}"><span class="pulse"></span>{e(headline)}</div>
<div class=clock><span class=live>LIVE</span><span id=clock class=mono></span></div></header>
<main>{kpis(d)}{pipeline(d)}
<div class=two>{trigger_panel(msg)}{infra(d)}</div>
<div class=sec-title><h2>Incidents</h2><span>{len(d['incidents'])} since the last reset &middot; refreshes every 3 s</span></div>
{incidents or empty}
<footer>Recovery steps run only after a human approves them here &middot; reviewer: {e(REVIEWER)}</footer></main>
</body></html>"""


JS = """
// Keep the scroll position when a button click reloads the page.
window.addEventListener('beforeunload',function(){sessionStorage.setItem('y',window.scrollY);});
window.addEventListener('load',function(){var y=sessionStorage.getItem('y');if(y)window.scrollTo(0,+y);tick();});
// Refresh the content in place every 3 s, so the page keeps its scroll position.
setInterval(function(){var a=document.activeElement;if(a&&a.tagName==='INPUT')return;if(document.querySelector('.busy'))return;
fetch(location.href,{cache:'no-store'}).then(function(r){return r.text();}).then(function(h){var d=new DOMParser().parseFromString(h,'text/html');var x=window.scrollX,y=window.scrollY;document.body.innerHTML=d.body.innerHTML;window.scrollTo(x,y);tick();}).catch(function(){});},3000);
function tick(){document.querySelectorAll('.elapsed').forEach(function(x){var t=Math.floor(Date.now()/1000)-x.dataset.start;x.textContent=Math.floor(t/60)+':'+String(t%60).padStart(2,'0');});
var c=document.getElementById('clock');if(c)c.textContent=new Date().toLocaleTimeString();}
setInterval(tick,500);
"""

CSS = """
:root{--bg:#070d1a;--bg2:#0b1426;--panel:#0f1a30;--panel2:#132241;--line:#1f2f52;--text:#e5edf9;--muted:#8a9bbb;
--cyan:#22d3ee;--green:#22c55e;--amber:#f5a524;--red:#f05252;--blue:#3b82f6;}
*{box-sizing:border-box}
body{margin:0;font:14px/1.5 "Segoe UI",system-ui,-apple-system,sans-serif;color:var(--text);
background:radial-gradient(1200px 600px at 80% -10%,#0f2a4a 0%,transparent 60%),radial-gradient(900px 500px at -10% 10%,#0c2235 0%,transparent 55%),var(--bg);min-height:100vh}
a{color:inherit;text-decoration:none}
.mono{font-family:"Cascadia Code",Consolas,ui-monospace,monospace}
h2{margin:0;font-size:16px;letter-spacing:.2px} h3{margin:0} p{margin:6px 0}
.top{position:sticky;top:0;z-index:5;display:flex;align-items:center;gap:20px;padding:14px 32px;
background:rgba(7,13,26,.85);backdrop-filter:blur(10px);border-bottom:1px solid var(--line)}
.brand{display:flex;align-items:center;gap:12px} .name{font-size:22px;font-weight:700;letter-spacing:.5px}
.tag-line{color:var(--muted);font-size:12.5px}
.status{margin-left:auto;display:flex;align-items:center;gap:10px;padding:8px 16px;border-radius:999px;font-weight:600;border:1px solid}
.status.good{color:#86efac;border-color:#1d5a35;background:#0c2a1a} .status.bad{color:#fca5a5;border-color:#6b2222;background:#2a1012}
.status.wait{color:#fcd38a;border-color:#6b4a12;background:#2a1f0a} .status.run{color:#a5f3fc;border-color:#155e75;background:#0a2530}
.pulse{width:10px;height:10px;border-radius:50%;background:currentColor;box-shadow:0 0 0 0 currentColor;animation:pulse 1.8s infinite}
@keyframes pulse{0%{box-shadow:0 0 0 0 rgba(255,255,255,.35)}70%{box-shadow:0 0 0 10px rgba(255,255,255,0)}100%{box-shadow:0 0 0 0 rgba(255,255,255,0)}}
.clock{display:flex;align-items:center;gap:8px;color:var(--muted)}
.live{font-size:11px;font-weight:700;color:var(--red);border:1px solid #6b2222;border-radius:4px;padding:1px 6px;letter-spacing:1px}
main{max-width:1440px;margin:0 auto;padding:24px 32px 40px}
.panel{background:linear-gradient(180deg,var(--panel) 0%,var(--bg2) 100%);border:1px solid var(--line);border-radius:14px;padding:18px 20px;margin-bottom:20px}
.ph{display:flex;justify-content:space-between;align-items:flex-start;margin-bottom:14px;color:var(--muted)} .ph p{color:var(--muted);font-size:13px;margin:2px 0 0}
.kpis{display:grid;grid-template-columns:repeat(5,1fr);gap:14px;margin-bottom:20px}
.kpi{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px 16px;border-top:3px solid var(--line)}
.kl{color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.8px} .kv{font-size:26px;font-weight:700;margin-top:4px}
.kpi.good{border-top-color:var(--green)} .kpi.good .kv{color:#86efac} .kpi.bad{border-top-color:var(--red)} .kpi.bad .kv{color:#fca5a5}
.kpi.wait{border-top-color:var(--amber)} .kpi.wait .kv{color:#fcd38a} .kpi.cyan{border-top-color:var(--cyan)} .kpi.cyan .kv{color:#a5f3fc}
.pipe{display:flex;align-items:stretch}
.node{flex:1;display:flex;flex-direction:column;gap:4px;padding:14px;border-radius:12px;background:var(--panel2);border:1px solid var(--line);transition:.2s}
.node:hover{border-color:var(--cyan);transform:translateY(-2px)}
.ni{width:44px;height:44px;border-radius:10px;display:grid;place-items:center;background:#0b2a3a;color:var(--cyan);margin-bottom:6px}
.node.bad .ni{background:#2e1214;color:var(--red)} .node.wait .ni{background:#2e2410;color:var(--amber)}
.node.run .ni{background:#0b2a3a;color:var(--cyan);box-shadow:0 0 18px rgba(34,211,238,.45)}
.nt{font-weight:700;font-size:15px} .nr{color:var(--muted);font-size:12.5px;min-height:36px} .ns{display:flex;align-items:center;gap:7px;font-size:12.5px;font-weight:600}
.wire{width:46px;align-self:center;height:2px;background:var(--line);position:relative;overflow:hidden}
.wire.live span{position:absolute;inset:0;background:linear-gradient(90deg,transparent,var(--cyan),transparent);animation:flow 1.2s linear infinite}
@keyframes flow{from{transform:translateX(-100%)}to{transform:translateX(100%)}}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;background:var(--muted);flex:none}
.dot.good{background:var(--green);box-shadow:0 0 8px var(--green)} .dot.bad{background:var(--red);box-shadow:0 0 8px var(--red)}
.dot.wait{background:var(--amber);box-shadow:0 0 8px var(--amber)} .dot.run{background:var(--cyan);box-shadow:0 0 8px var(--cyan);animation:pulse 1.4s infinite}
.two{display:grid;grid-template-columns:1.5fr 1fr;gap:20px} .two>.panel{margin-bottom:20px}
.chaos-grid{display:grid;grid-template-columns:1fr 1fr;gap:12px} .chaos-grid form{margin:0}
.chaos{width:100%;height:100%;text-align:left;display:grid;grid-template-columns:40px 1fr;grid-template-rows:auto 1fr;column-gap:12px;row-gap:2px;
padding:14px;border-radius:12px;border:1px solid #5a2026;background:linear-gradient(180deg,#22111a,#180d15);color:var(--text);cursor:pointer;font:inherit;transition:.2s}
.chaos:hover{border-color:var(--red);box-shadow:0 0 0 1px var(--red),0 8px 24px rgba(240,82,82,.18);transform:translateY(-2px)}
.ci{grid-row:span 2;width:40px;height:40px;border-radius:10px;display:grid;place-items:center;background:#3a141b;color:#fca5a5}
.ct{font-weight:700;font-size:14.5px} .cd{color:var(--muted);font-size:12.5px}
.chaos.reset{border-color:#155e75;background:linear-gradient(180deg,#0c2230,#0a1a26)} .chaos.reset .ci{background:#0b2f3d;color:var(--cyan)}
.chaos.reset:hover{border-color:var(--cyan);box-shadow:0 0 0 1px var(--cyan),0 8px 24px rgba(34,211,238,.18)}
.chaos:disabled{opacity:.45;cursor:not-allowed;transform:none;box-shadow:none} .chaos.busy{opacity:.7;cursor:wait}
.toast{margin-top:14px;padding:10px 14px;border-radius:10px;background:#0d2238;border:1px solid #1e3a5f;color:#cfe3ff;display:flex;gap:8px;align-items:center}
.toast.run{background:#0a2530;border-color:#155e75}
.infra{list-style:none;margin:0;padding:0} .infra li{display:flex;align-items:center;gap:10px;padding:9px 0;border-top:1px solid var(--line)}
.infra li:first-child{border-top:0} .cn{flex:1;font-weight:600;word-break:break-all} .cs{color:var(--muted);font-size:12.5px;text-align:right}
.tag{font-size:10.5px;font-weight:700;color:var(--cyan);border:1px solid #155e75;border-radius:4px;padding:0 5px;margin-left:4px}
.sec-title{display:flex;align-items:baseline;gap:14px;margin:8px 0 14px} .sec-title h2{font-size:20px} .sec-title span{color:var(--muted);font-size:13px}
.incident{background:var(--panel);border:1px solid var(--line);border-left:4px solid var(--muted);border-radius:14px;padding:18px 20px;margin-bottom:18px}
.incident.good{border-left-color:var(--green)} .incident.bad{border-left-color:var(--red)} .incident.wait{border-left-color:var(--amber)}
.incident.run{border-left-color:var(--cyan);box-shadow:0 0 28px rgba(34,211,238,.12)}
.incident>header{display:flex;justify-content:space-between;align-items:flex-start;gap:12px}
.itype{font-size:17px;font-weight:700;text-transform:uppercase;letter-spacing:.4px} .iid{color:var(--muted);font-size:12.5px;margin-top:2px}
.stepper{display:flex;list-style:none;margin:18px 0;padding:0;counter-reset:s}
.stepper li{flex:1;position:relative;text-align:center;display:flex;flex-direction:column;align-items:center;gap:2px}
.stepper li:not(:first-child)::before{content:"";position:absolute;top:15px;right:50%;width:100%;height:2px;background:var(--line);z-index:0}
.stepper li.done:not(:first-child)::before,.stepper li.active:not(:first-child)::before{background:var(--green)}
.sd{position:relative;z-index:1;width:32px;height:32px;border-radius:50%;display:grid;place-items:center;font-weight:700;font-size:13px;
background:var(--panel2);border:2px solid var(--line);color:var(--muted)}
.done .sd{background:#0f3d24;border-color:var(--green);color:#86efac} .fail .sd{background:#3d1214;border-color:var(--red);color:#fca5a5}
.active .sd{background:#3a2a08;border-color:var(--amber);color:#fcd38a;animation:pulse 1.6s infinite}
.sl{font-weight:600;font-size:13px} .ss{color:var(--muted);font-size:11.5px} .todo .sl{color:var(--muted)}
.panes{display:grid;grid-template-columns:1fr 1.3fr 1.4fr;gap:14px}
.pane{background:var(--bg2);border:1px solid var(--line);border-radius:10px;padding:14px}
.pane h3{display:flex;align-items:center;gap:8px;font-size:12px;text-transform:uppercase;letter-spacing:.8px;color:var(--muted);margin-bottom:10px}
.pane h3 svg{color:var(--cyan)}
.meta{color:var(--muted);font-size:12px;margin-top:6px} .muted{color:var(--muted)}
.chips{display:flex;flex-wrap:wrap;align-items:center;gap:6px} .arrow{color:var(--muted)}
.kvs{display:grid;grid-template-columns:auto 1fr;gap:4px 12px;align-items:center;margin-top:8px} .kvs span{color:var(--muted);font-size:12.5px} .kvs .b{justify-self:start}
.result{margin-top:10px;padding-top:10px;border-top:1px dashed var(--line)} .result p{color:var(--muted);font-size:12.5px}
.b{display:inline-block;padding:2px 9px;border-radius:999px;font-size:11.5px;font-weight:700;letter-spacing:.3px;border:1px solid}
.b.good{background:#0c2a1a;color:#86efac;border-color:#1d5a35} .b.bad{background:#2a1012;color:#fca5a5;border-color:#6b2222}
.b.wait{background:#2a1f0a;color:#fcd38a;border-color:#6b4a12} .b.run{background:#0a2530;color:#a5f3fc;border-color:#155e75}
.hitl{margin-top:12px;padding:14px;border-radius:10px;background:linear-gradient(180deg,#2a1f0a,#1d1609);border:1px solid #8a6215}
.hitl.run{background:linear-gradient(180deg,#0a2530,#081c25);border-color:#155e75}
.hitl-head{display:flex;align-items:center;gap:10px} .hitl p{color:#d9c9a5;font-size:13px}
.hitl.run p{color:#b6dbe6} .elapsed{margin-left:auto;color:var(--cyan);font-weight:700}
.hand{width:22px;height:22px;border-radius:50%;display:grid;place-items:center;background:var(--amber);color:#1a1205;font-weight:800}
.actions{display:flex;gap:10px;margin-top:10px}
.btn{border:0;border-radius:8px;padding:9px 16px;font:inherit;font-weight:700;cursor:pointer}
.btn.ok{background:var(--green);color:#04210f} .btn.ok:hover{filter:brightness(1.1);box-shadow:0 0 16px rgba(34,197,94,.45)}
.btn.plain{background:#1e2a44;color:var(--text)} .btn:disabled{opacity:.7;cursor:wait}
.sbx-title{font-size:12px;color:var(--muted);text-transform:uppercase;letter-spacing:.6px;margin-top:8px}
.sbx{list-style:none;padding:0;margin:6px 0 0} .sbx li{display:flex;align-items:center;gap:8px;padding:3px 0}
.note{margin-top:10px;padding:10px;border-radius:8px;background:#0d2238;border:1px solid #1e3a5f;font-size:13px}
.spin{display:inline-block;width:16px;height:16px;border:3px solid #155e75;border-top-color:var(--cyan);border-radius:50%;animation:sp .9s linear infinite;flex:none}
@keyframes sp{to{transform:rotate(360deg)}}
.empty{text-align:center;padding:40px} .big{width:56px;height:56px;margin:0 auto 10px;border-radius:50%;display:grid;place-items:center;font-size:28px;
background:#0c2a1a;color:#86efac;border:1px solid #1d5a35} .empty p{color:var(--muted)}
footer{color:var(--muted);font-size:12px;text-align:center;margin-top:24px}
@media (max-width:1100px){.kpis{grid-template-columns:repeat(2,1fr)}.two,.panes{grid-template-columns:1fr}.pipe{flex-direction:column}.wire{width:2px;height:20px}.chaos-grid{grid-template-columns:1fr}.top{flex-wrap:wrap}}
"""


SNAPSHOT: list = [None]


def poll_forever() -> None:
    while True:
        try:
            d = collect()
            SNAPSHOT[0] = d
            SNAPSHOT_SANDBOX[0] = [c for c in d["containers"] if c[0].startswith("autosre_sandbox")]
        except Exception:  # noqa: BLE001 - keep polling
            pass
        time.sleep(2)


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        if self.path == "/decide":
            length = int(self.headers.get("Content-Length", 0))
            form = {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(length).decode()).items()}
            form.setdefault("reason", "")
            form["reviewer"] = REVIEWER
            ok = form.get("decision") in ("approved", "rejected")                 and form.get("incident_id") and form.get("proposal_id") and form.get("stage") in ("sandbox", "production")                 and (form["decision"] == "approved" or form["reason"].strip())
            if not ok:
                msg = "A rejection needs a reason."
            elif form["incident_id"] in RUNNING:
                msg = "That incident is already running."
            else:
                form["reason"] = form["reason"].strip() or f"Approved the {form['stage']} step"
                RESULTS.pop(form["incident_id"], None)
                RUNNING[form["incident_id"]] = (form["stage"], int(time.time()))
                threading.Thread(target=send_decision, args=(form,), daemon=True).start()
                msg = f"{form['stage'].capitalize()} {form['decision']} by {form['reviewer']}."
            self.send_response(303)
            self.send_header("Location", "/?msg=" + urllib.parse.quote(msg))
            self.end_headers()
            return
        kind = self.path.removeprefix("/trigger/")
        if kind not in (*TRIGGERS, "restore", "reset"):
            self.send_error(404)
            return
        msg = trigger(kind)
        self.send_response(303)
        self.send_header("Location", "/?msg=" + urllib.parse.quote(msg))
        self.end_headers()

    def do_GET(self):  # noqa: N802
        url = urllib.parse.urlsplit(self.path)
        if url.path not in ("/", "/index.html"):
            self.send_error(404)
            return
        msg = urllib.parse.parse_qs(url.query).get("msg", [""])[0]
        body = render(SNAPSHOT[0] or collect(), msg).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # keep the console quiet
        pass


if __name__ == "__main__":
    print(f"AutoSRE dashboard: http://localhost:{PORT}")
    threading.Thread(target=poll_forever, daemon=True).start()
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
