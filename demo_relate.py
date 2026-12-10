#!/usr/bin/env python3
"""The Relate story, end to end, with no model and no API key.

    python3 demo_relate.py            # play the story, print what the graph did, exit
    python3 demo_relate.py --serve    # the same, then keep the desk up so you can open the canvas

It starts a real desk (server.py) on a fresh database in ./demo-desk/, three stand-in workers
(examples/echo_worker.py — they "work" for a second and write a file), and drives everything through the
`mailbox` command line, the way agents do. Nothing is seeded into the graph: every node and relationship
you see at the end was mirrored from what actually happened on the desk.

What to look for:
  1. a task on billing/retry.py is sent back with a reason;
  2. a later task that names the same file goes out with that reason attached — nobody told the second
     worker, the desk found it by walking File <- TOUCHED - Task <- ABOUT - Lesson in Relate;
  3. the desk notices a third worker is editing that file right now;
  4. the same graph answers plain Cypher, read-only.

The store is left at ./demo-desk/context.rl (single file), with a read-only copy for outside readers at
./demo-desk/context.snapshot.rl. Query it with the relate-db you installed (see the README), or, if you have
the Relate command-line tool:
    relate query --database demo-desk/context.snapshot.rl --read-only --mode table \
      "MATCH (f:File)<-[:TOUCHED]-(t:Task)-[:ASSIGNED_TO]->(a:Agent) RETURN f.name, a.name, t.outcome"
"""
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
B, D, G, Y, X = ("\033[1m", "\033[2m", "\033[32m", "\033[33m", "\033[0m") if sys.stdout.isatty() else ("", "", "", "", "")


def say(title):
    print(f"\n{B}{title}{X}")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


try:
    import relate  # noqa: F401
except Exception:
    sys.exit("This demo needs Relate:  pip install -r requirements.txt   (relate-db, the embedded engine — no server, no signup)")

shutil.rmtree(DESK, ignore_errors=True)
os.makedirs(DESK)
port = 8805 if SERVE else free_port()
SECRET = "demo"
URL = f"http://127.0.0.1:{port}/{SECRET}"
workers = {n: {"cmd": [PY, os.path.join(ROOT, "examples", "echo_worker.py")], "timeout": 90} for n in ("ada", "ben", "cy")}
json.dump(workers, open(os.path.join(DESK, "workers.json"), "w"))
env = dict(os.environ, MAILBOX_SECRET=SECRET, MAILBOX_PORT=str(port), MAILBOX_HOST="127.0.0.1", MAILBOX_NO_OPEN="1",
           MAILBOX_DB=os.path.join(DESK, "desk.sqlite3"), MAILBOX_AGENTS="lead,scout", MAILBOX_WORKERS="ada,ben,cy",
           MAILBOX_OPERATOR="you", MAILBOX_URL=URL, MAILBOX_WORKERS_FILE=os.path.join(DESK, "workers.json"),
           MAILBOX_WORK_DIR=os.path.join(DESK, "work"), MAILBOX_POLL="0.4", MAILBOX_BEAT="0.3", ECHO_STEP="0.5")
procs = []
signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))   # a plain `kill` also takes the workers down


def spawn(*args):
    p = subprocess.Popen([PY, *args], cwd=ROOT, env=env, stdout=open(os.path.join(DESK, "log.txt"), "a"), stderr=subprocess.STDOUT)
    procs.append(p)
    return p


def mb(me, *args):
    r = subprocess.run([PY, os.path.join(ROOT, "mailbox"), *args], cwd=ROOT, env=dict(env, MAILBOX_ME=me), capture_output=True, text=True, timeout=60)
    return (r.stdout + r.stderr).strip()


def api(path, data=None):
    req = urllib.request.Request(URL + path, data=json.dumps(data).encode() if data is not None else None,
                                 headers={"Content-Type": "application/json"}, method="POST" if data is not None else "GET")
    return json.loads(urllib.request.urlopen(req, timeout=15).read())


def dispatch(me, worker, task, title, goal=0):
    out = mb(me, "dispatch", worker, task, "--title", title, *(["--goal", str(goal)] if goal else []))
    jid = int(re.search(r"queued job (\d+)", out).group(1))
    print(f"  {me} → {worker}: {title}  {D}(job-{jid}){X}")
    for line in out.splitlines()[1:]:
        print(f"    {Y}{line.strip()}{X}")
    return jid


def wait_stage(jid, stages=("review", "failed"), seconds=40):
    end = time.time() + seconds
    while time.time() < end:
        t = api(f"/api/job?id={jid}").get("ticket") or {}
        if t.get("stage") in stages:
            return t["id"]
        time.sleep(0.3)
    sys.exit(f"job {jid} did not reach {stages} — see demo-desk/log.txt")


def cypher(title, q):
    print(f"\n  {B}{title}{X}\n{D}" + "\n".join("    " + l for l in q.strip().splitlines()) + X)
    r = api("/api/graph", {"cypher": q})
    if not r.get("ok"):
        print("    error: " + r.get("error", ""))
        return
    for row in r["rows"]:
        print("    " + "  ·  ".join(f"{k}: {json.dumps(v, ensure_ascii=False) if not isinstance(v, str) else v}" for k, v in row.items()))
    if not r["rows"]:
        print("    (no rows)")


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

    say("1. A main task, split between two workers")
    goal = api("/api/goal", {"me": "lead", "title": "Survive 429s from the payments provider"})["goal"]
    j_retry = dispatch("lead", "ben", "Background: the payments provider started returning 429. Do: make the retry loop in billing/retry.py "
                       "back off on 429 instead of hammering. Deliver: the change, in place. Done when: billing/test_retry.py passes.",
                       "Back off on 429 in the retry loop", goal)
    j_tests = dispatch("lead", "ada", "Background: same incident. Do: add a 429 case to billing/test_retry.py that fails on the current code. "
                       "Deliver: the test. Done when: it fails for the right reason.", "A failing test for the 429 case", goal)
    t_retry, t_tests = wait_stage(j_retry), wait_stage(j_tests)

    say("2. Review: one is accepted, one is sent back with a reason")
    print("  " + mb("lead", "accept", t_tests))
    why = "Kept the fixed 2s sleep: on 429 it must honour Retry-After, and billing/test_retry.py still fails on the 429 case."
    print("  " + mb("lead", "reject", t_retry, why))
    print(f"    {D}reason: {why}{X}")
    print("  " + mb("ada", "remember", "retry() in billing/retry.py is imported by the nightly export job — keep its signature.",
                    "--file", "billing/retry.py", "--task", t_tests))

    say("3. Days later, a different agent hands a related job to a different worker")
    print(f"  {D}scout knows nothing about the incident. It only names the file.{X}")
    j_jitter = dispatch("scout", "cy", "Add jitter to the backoff in billing/retry.py so clients do not retry in lockstep.", "Add jitter to the backoff")
    task = api(f"/api/job?id={j_jitter}")["job"]["task"]
    block = task.split("--- 协作台已经知道的")[1].split("---\n", 1)[1] if "协作台已经知道的" in task else "(nothing attached)"
    print(f"\n  {B}What cy's brief ends with — written by the desk, from the graph:{X}")
    print(G + "\n".join("    " + l for l in block.strip().splitlines()) + X)
    wait_stage(j_jitter)

    say("4. Someone is on that file right now")
    j_slow = dispatch("lead", "ben", "SLOW Rewrite billing/retry.py around a token bucket.", "Token-bucket rewrite")
    wait_stage(j_slow, ("working",))
    print(f"  {D}scout asks before dispatching (mailbox recall):{X}")
    out = mb("scout", "recall", "Sort the imports in billing/retry.py", "--worker", "ben")
    print(G + "\n".join("    " + l for l in out.splitlines() if l.strip() and not l.startswith("This came from")) + X)

    say("5. The same graph, asked in Cypher (read-only; a write would be rolled back)")
    cypher("Who touched retry.py, and why was it sent back?", """
MATCH (f:File {name: 'retry.py'})<-[:TOUCHED]-(t:Task)-[:ASSIGNED_TO]->(a:Agent)
OPTIONAL MATCH (l:Lesson)-[:ABOUT]->(t) WHERE l.kind <> 'note'
RETURN a.name AS worker, t.title AS task, t.outcome AS outcome, l.text AS why
ORDER BY t.ts""")
    cypher("Which task left knowing what — the hand-over is in the graph too", """
MATCH (t:Task)-[g:GIVEN]->(x)
MATCH (t)-[:ASSIGNED_TO]->(a:Agent)
RETURN a.name AS worker, t.title AS task, coalesce(x.title, x.text) AS knew, g.why AS via""")
    cypher("Two workers, one file", """
MATCH (a:Agent)<-[:ASSIGNED_TO]-(:Task)-[:TOUCHED]->(f:File)<-[:TOUCHED]-(:Task)-[:ASSIGNED_TO]->(b:Agent)
WHERE a.name < b.name
RETURN a.name AS one, b.name AS other, collect(DISTINCT f.name) AS files""")

    st = api("/api/context")
    say("6. The store")
    print("  nodes:         " + "  ".join(f"{k} {v}" for k, v in sorted(st["nodes"].items())))
    print("  relationships: " + "  ".join(f"{k} {v}" for k, v in sorted(st["relationships"].items())))
    print(f"  one file:      {os.path.relpath(st['store'], ROOT)}   (Relate {st['relate']}, embedded in the desk's process)")
    print(f"  for outside agents (MCP):  relate serve --mcp stdio --database {os.path.relpath(st['snapshot'], ROOT)} --read-only")

    if SERVE:
        api("/api/stop", {"me": "lead", "ticket": (api(f"/api/job?id={j_slow}").get("ticket") or {}).get("id")})
        print(f"\n{B}The desk is up.{X} Open the canvas and click “Relations” (top right):\n  {URL}/canvas\n"
              f"Settings (the gear) switches the interface to English. Ctrl-C here stops everything.")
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
