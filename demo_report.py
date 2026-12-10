#!/usr/bin/env python3
"""A second no-model story, about work passing between three workers until a PDF comes out:

    python3 demo_report.py            # run it and print what happened
    python3 demo_report.py --serve    # keep the desk up at http://127.0.0.1:8806/demo/canvas

A lead agent opens one main task and hands out three pieces. Ada counts, Ben charts, and Ben's chart is
sent back for a cropped y-axis. `redo` passes the chart to Cy with that reason, and Cy gets it right.
The report then goes to Ben, whose brief is only "put the numbers and the chart on one page" — the desk
adds, from the Relate graph, why the earlier chart was sent back. The result is a real report.pdf, a
chart.png and a counts.csv you can open on the canvas.

The workers are examples/report_worker.py: stand-ins that draw with Pillow (pip install pillow), no model."""
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable
DESK = os.path.join(ROOT, "demo-desk")
SERVE = "--serve" in sys.argv
try:
    import relate  # noqa: F401
except Exception:
    sys.exit("This demo needs Relate:  pip install -r requirements.txt")
WPY = PY
try:
    import PIL  # noqa: F401  — the stand-in workers draw the chart and the PDF with it
except Exception:
    sys.exit("This demo's stand-in workers draw with Pillow:  pip install -r requirements.txt")

shutil.rmtree(DESK, ignore_errors=True)
os.makedirs(DESK)
def free_port():
    sk = socket.socket()
    sk.bind(("127.0.0.1", 0))
    p = sk.getsockname()[1]
    sk.close()
    return p


def port_taken(p):
    with socket.socket() as sk:
        return sk.connect_ex(("127.0.0.1", p)) == 0


if SERVE and port_taken(8806):
    sys.exit("Port 8806 is in use (an earlier `demo_report.py --serve`?). Stop it, or run without --serve.")
port, SECRET = (8806 if SERVE else free_port()), "demo"
URL = f"http://127.0.0.1:{port}/{SECRET}"
WORK = os.path.join(DESK, "work")
workers = {n: {"cmd": [WPY, os.path.join(ROOT, "examples", "report_worker.py")], "timeout": 90} for n in ("ada", "ben", "cy")}
json.dump(workers, open(os.path.join(DESK, "workers.json"), "w"))
env = dict(os.environ, MAILBOX_SECRET=SECRET, MAILBOX_PORT=str(port), MAILBOX_HOST="127.0.0.1", MAILBOX_NO_OPEN="1",
           MAILBOX_DB=os.path.join(DESK, "desk.sqlite3"), MAILBOX_AGENTS="lead", MAILBOX_WORKERS="ada,ben,cy",
           MAILBOX_OPERATOR="you", MAILBOX_URL=URL, MAILBOX_WORKERS_FILE=os.path.join(DESK, "workers.json"),
           MAILBOX_WORK_DIR=WORK, MAILBOX_POLL="0.4", MAILBOX_BEAT="0.3", ECHO_STEP=os.environ.get("ECHO_STEP", "0.6"))
procs = []
signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))


def spawn(*args):
    procs.append(subprocess.Popen([PY, *args], cwd=ROOT, env=env, stdout=open(os.path.join(DESK, "log.txt"), "a"), stderr=subprocess.STDOUT))


def mb(*args):
    r = subprocess.run([PY, os.path.join(ROOT, "mailbox"), *args], cwd=ROOT, env=dict(env, MAILBOX_ME="lead"), capture_output=True, text=True, timeout=60)
    return (r.stdout + r.stderr).strip()


def api(path, data=None):
    req = urllib.request.Request(URL + path, data=json.dumps(data).encode() if data is not None else None,
                                 headers={"Content-Type": "application/json"}, method="POST" if data is not None else "GET")
    return json.loads(urllib.request.urlopen(req, timeout=15).read())


def wait(jid, stages=("review", "failed"), seconds=60):
    end = time.time() + seconds
    while time.time() < end:
        t = api(f"/api/job?id={jid}").get("ticket") or {}
        if t.get("stage") in stages:
            return t["id"]
        time.sleep(0.3)
    sys.exit(f"job {jid} did not reach {stages} — see demo-desk/log.txt")


def dispatch(worker, task, title, goal):
    out = mb("dispatch", worker, task, "--title", title, "--goal", str(goal))
    jid = int(re.search(r"queued job (\d+)", out).group(1))
    print(f"  lead → {worker}: {title}  (job-{jid})")
    return jid


def made(ticket, name):
    p = os.path.join(WORK, ticket, name)
    return p if os.path.isfile(p) else sys.exit(f"{name} is missing from {ticket}")


try:
    spawn(os.path.join(ROOT, "server.py"))
    for _ in range(80):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1).read()
            break
        except Exception:
            time.sleep(0.25)
    else:
        sys.exit("the desk did not start — see demo-desk/log.txt")
    for w in workers:
        spawn(os.path.join(ROOT, "worker.py"), w)
    pause = float(os.environ.get("DEMO_PAUSE", "0"))

    print("\n1. One main task, three pieces")
    goal = api("/api/goal", {"me": "lead", "title": "One-page report on the 429 storm"})["goal"]
    t_counts = wait(dispatch("ada", "Count the 429 responses per hour in logs/payments.log. Deliver: counts.csv.", "Count the 429s per hour", goal))
    print("  " + mb("accept", t_counts)); time.sleep(pause)
    csv_path = made(t_counts, "counts.csv")

    print("\n2. The chart goes to Ben, comes back wrong, and is passed on to Cy with the reason")
    t_chart = wait(dispatch("ben", f"Draw a bar chart of the hourly 429 counts. Input: {csv_path}. Deliver: chart.png.", "Chart the hourly 429s", goal))
    why = "The y-axis starts at 300, so the quiet hours vanish and the spike looks bigger than it is. Start the y-axis at 0 and mark the 14:00 deploy."
    time.sleep(pause)
    out = mb("redo", t_chart, why, "--worker", "cy")
    print("  " + out.splitlines()[0] + f"\n    reason: {why}")
    j2 = int(re.search(r"job[ -]?(\d+)", out).group(1))
    t_chart2 = wait(j2)
    print("  " + mb("accept", t_chart2)); time.sleep(pause)
    png_path = made(t_chart2, "chart.png")

    print("\n3. The report: the brief only names the inputs; the desk adds what it knows")
    j3 = dispatch("ben", f"Put the numbers and the chart on one page. Inputs: {csv_path} and {png_path}. Deliver: report.pdf.", "Write the one-page report", goal)
    task = api(f"/api/job?id={j3}")["job"]["task"]
    block = task.split("协作台已经知道的")[1].split("---\n", 1)[1] if "协作台已经知道的" in task else "(nothing attached)"
    print("  what the desk added to Ben's brief, from the graph:\n" + "\n".join("    " + l for l in block.strip().splitlines()))
    t_report = wait(j3)
    time.sleep(pause)
    print("  " + mb("accept", t_report))
    print(f"\n  report: {os.path.relpath(made(t_report, 'report.pdf'), ROOT)}\n  chart:  {os.path.relpath(png_path, ROOT)}\n  data:   {os.path.relpath(csv_path, ROOT)}")
    if SERVE:
        print(f"\nThe desk is up. Open the canvas:\n  {URL}/canvas\nCtrl-C here stops everything.")
        while True:
            time.sleep(3600)
except KeyboardInterrupt:
    pass
finally:
    for p in procs:
        p.terminate()
    for p in procs:
        try:
            p.wait(timeout=5)
        except Exception:
            p.kill()
