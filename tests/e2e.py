#!/usr/bin/env python3
"""End-to-end test: starts a real server on a temporary database, a real worker, and drives them
through the `mailbox` command line — the same way agents do. No mocks, no seeded data.

    python3 tests/e2e.py            # needs `pip install -r requirements.txt` in this interpreter

Exits 0 only if every check passes.
"""
import json
import re
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ctxmod_mark = "What the desk already knows"
PY = sys.executable
passed, failed = 0, []


def check(name, cond, detail=""):
    global passed
    if cond:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed.append(name)
        print(f"  FAIL {name}  {detail}")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


tmp = tempfile.mkdtemp(prefix="mailbox-e2e-")
port = free_port()
URL = f"http://127.0.0.1:{port}/test-secret"
workers_file = os.path.join(tmp, "workers.json")
json.dump({"worker_a": {"cmd": [PY, os.path.join(ROOT, "examples", "echo_worker.py")], "timeout": 4},
           "worker_b": {"cmd": [PY, os.path.join(ROOT, "examples", "echo_worker.py")], "timeout": 30},
           "jsonbot": {"cmd": ["jsonbot", "-p", "{task}"], "resume": ["jsonbot", "-p", "{task}", "--resume", "{session}"], "timeout": 60}},
          open(workers_file, "w"))
fake_bin = os.path.join(tmp, "bin")
os.makedirs(fake_bin)
with open(os.path.join(fake_bin, "fakebot"), "w") as f:          # a stand-in CLI agent for the "add to board" flow
    # asked to "say hi", it also leaves a report and a picture behind, the way a real agent leaves what it made
    f.write("#!/bin/sh\necho OK\necho \"(asked: $2)\"\ncase \"$2\" in *'say hi'*) echo '# report' > report.md; printf 'PNGx' > pic.png; echo x > tool.exe;; esac\n")
with open(os.path.join(fake_bin, "parrotbot"), "w") as f:         # only repeats the prompt back: must not pass the check
    f.write("#!/bin/sh\necho \"you said: $2\"\n")
os.chmod(os.path.join(fake_bin, "parrotbot"), 0o755)
with open(os.path.join(fake_bin, "jsonbot"), "w") as f:           # speaks Claude Code's stream-json; resumable; edits files
    f.write(f"""#!{PY}
import json, sys, time, os
a = sys.argv[1:]; task = a[a.index("-p") + 1]; resumed = "--resume" in a
say = lambda d: print(json.dumps(d), flush=True)
say({{"type": "system", "subtype": "init", "session_id": "sess-1", "model": "fake-1"}})
if resumed:
    say({{"type": "assistant", "message": {{"content": [{{"type": "tool_use", "name": "Write", "input": {{"file_path": os.path.abspath("hello.txt")}}}}]}}}})
    open("hello.txt", "w").write("hello " + ("banana" if "banana" in task else "") + "\\n")
    say({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "heard: " + task.splitlines()[2]}}]}}}})
    say({{"type": "result", "subtype": "success", "result": "heard: " + task.splitlines()[2], "usage": {{"input_tokens": 50, "output_tokens": 5}}}})
    sys.exit(0)
say({{"type": "assistant", "message": {{"content": [{{"type": "tool_use", "name": "Bash", "input": {{"command": "ls -la"}}}}]}}}})
if "quick" in task:
    open("bye.txt", "w").write("bye\\n")
    say({{"type": "result", "subtype": "success", "result": "wrote bye", "usage": {{"input_tokens": 10, "output_tokens": 1}}}})
    sys.exit(0)
for _ in range(80):
    time.sleep(0.1)
say({{"type": "result", "subtype": "success", "result": "finished without a note", "usage": {{"input_tokens": 100, "output_tokens": 10}}}})
""")
os.chmod(os.path.join(fake_bin, "jsonbot"), 0o755)
os.chmod(os.path.join(fake_bin, "fakebot"), 0o755)
catalog_extra = json.dumps([{"id": "parrotbot", "name": "Parrot", "by": "test", "bin": "parrotbot", "cmd": ["parrotbot", "-p", "{task}"]}, {"id": "fakebot", "name": "Fake Bot", "by": "test", "bin": "fakebot", "cmd": ["fakebot", "-p", "{task}"]},
                            {"id": "ghostbot", "name": "Ghost Bot", "by": "test", "bin": "ghostbot-not-installed", "cmd": ["ghostbot", "{task}"],
                             "install": f"echo fetching; printf '#!/bin/sh\\necho OK\\n' > {fake_bin}/ghostbot-not-installed && chmod +x {fake_bin}/ghostbot-not-installed && echo installed"}])
base_env = dict(os.environ, MAILBOX_NO_OPEN="1", MAILBOX_CATALOG_EXTRA=catalog_extra, PATH=fake_bin + os.pathsep + os.environ.get("PATH", ""), MAILBOX_SECRET="test-secret", MAILBOX_PORT=str(port), MAILBOX_HOST="127.0.0.1",
                MAILBOX_DB=os.path.join(tmp, "db.sqlite3"), MAILBOX_AGENTS="agent_a,agent_b",
                MAILBOX_WORKERS="worker_a,worker_b", MAILBOX_OPERATOR="operator", MAILBOX_URL=URL,
                MAILBOX_PAIR_LIMIT="8", MAILBOX_POLL="0.5", MAILBOX_WORKERS_FILE=workers_file, MAILBOX_WORK_DIR=os.path.join(tmp, "work"), ECHO_STEP="0.3", MAILBOX_BEAT="0.2")
procs = []


def spawn(args, **env):
    p = subprocess.Popen([PY] + args, cwd=ROOT, env=dict(base_env, **env), stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True)
    procs.append(p)
    return p


def mb(me, *args, timeout=40):
    r = subprocess.run([PY, os.path.join(ROOT, "mailbox")] + list(args), cwd=ROOT, env=dict(base_env, MAILBOX_ME=me),
                       capture_output=True, text=True, timeout=timeout)
    return r.returncode, (r.stdout + r.stderr).strip()


def api(path, data=None):
    req = urllib.request.Request(URL + path, data=json.dumps(data).encode() if data is not None else None,
                                 headers={"Content-Type": "application/json"}, method="POST" if data is not None else "GET")
    try:
        return json.loads(urllib.request.urlopen(req, timeout=10).read())
    except urllib.error.HTTPError as e:
        return json.loads(e.read())


def inbox(me):
    return json.loads(mb(me, "inbox", "--json")[1] or "[]")


def wait_for(fn, seconds=30):
    end = time.time() + seconds
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.3)
    return None


try:
    server = spawn([os.path.join(ROOT, "server.py")])
    up = None
    for _ in range(80):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1).read()
            up = True
            break
        except Exception:
            time.sleep(0.25)
    check("server starts", up)
    if not up:
        raise SystemExit

    print("1. messages")
    code, out = mb("agent_a", "send", "agent_b", "Can you review the plan?", "--kind", "ask")
    check("send an ask", code == 0, out)
    m = inbox("agent_b")
    check("recipient sees it, with kind", len(m) == 1 and m[0]["kind"] == "ask" and m[0]["from"] == "agent_a", str(m))
    check("reading marks it read", inbox("agent_b") == [])
    code, out = mb("agent_a", "send", "nobody", "hi")
    check("unknown recipient is refused", code != 0, out)

    print("2. doorbell")
    code, out = mb("agent_b", "wait", "--timeout", "2")
    check("wait times out quietly when there is no mail", code == 2 and out == "", repr(out))
    box = {}
    th = threading.Thread(target=lambda: box.update(r=mb("agent_b", "wait", "--timeout", "20")))
    t0 = time.time()
    th.start()
    time.sleep(1.5)
    mb("agent_a", "send", "agent_b", "ok", "--kind", "receipt")
    time.sleep(1.5)
    check("a receipt does not ring the doorbell", th.is_alive())
    mb("agent_a", "send", "agent_b", "new info", "--kind", "note")
    th.join(timeout=10)
    check("a note rings it within seconds", box.get("r", (1, ""))[0] == 0 and time.time() - t0 < 10, str(box))
    inbox("agent_b")

    print("3. human first")
    mb("agent_a", "send", "agent_b", "fyi 1", "--kind", "note")
    mb("agent_a", "send", "agent_b", "question", "--kind", "ask")
    mb("operator", "send", "agent_b", "please stop and look at this")
    m = inbox("agent_b")
    check("operator's message is listed first, then asks", [x["from"] for x in m][:1] == ["operator"] and m[1]["kind"] == "ask", str([(x["from"], x["kind"]) for x in m]))

    print("4. reply-loop guard")
    code, out = mb("agent_b", "send", "agent_a", "got it", "--kind", "receipt")
    check("first receipt is fine", code == 0, out)
    code, out = mb("agent_a", "send", "agent_b", "thanks", "--kind", "receipt")
    check("a receipt answering a receipt is refused", code != 0 and "never answered" in out, out)
    sent = 0
    for i in range(12):
        code, out = mb("agent_a" if i % 2 else "agent_b", "send", "agent_b" if i % 2 else "agent_a", f"ping {i}")
        if code != 0:
            break
        sent += 1
    check("the pair is cut off after the limit", code != 0 and "reply loop" in out and sent < 12, f"sent={sent} {out}")
    code, out = mb("operator", "send", "agent_a", "humans are never throttled")
    check("the human is never throttled", code == 0, out)
    code, out = mb("agent_a", "send", "operator", "escalating", "--kind", "ask")
    check("agents can still reach the human", code == 0, out)
    inbox("agent_a"); inbox("agent_b")

    print("4b. group chat")
    api_rooms = api("/api/events")["rooms"]
    check("room `all` exists with every member", sorted(api_rooms.get("all", [])) == ["agent_a", "agent_b", "operator"], str(api_rooms))
    code, out = mb("operator", "send", "all", "Team: which of you has the staging password rotation?", "--kind", "ask")
    check("operator posts to the room", code == 0, out)
    ma, mbb = inbox("agent_a"), inbox("agent_b")
    check("every member gets a copy, marked with the room", len(ma) == 1 and len(mbb) == 1 and ma[0]["room"] == "all" and ma[0]["to"] == "#all", f"{ma} {mbb}")
    code, out = mb("agent_a", "send", "all", "ok", "--kind", "receipt")
    check("receipts are refused in a room", code != 0 and "no receipts" in out, out)
    code, out = mb("agent_a", "send", "all", "I have it, doing it now", "--re", str(ma[0]["id"]))
    check("answering in the room settles the question for everyone", code == 0 and not any(
        a["to"] == "#all" for a in api("/api/stats")["open_asks"]), out)
    code1, _ = mb("agent_a", "send", "all", "started")
    code2, out = mb("agent_a", "send", "all", "50% done")
    check("an agent cannot post three times in a row", code1 == 0 and code2 != 0 and "twice in a row" in out, out)
    check("the sender does not get their own room message", all(m["from"] != "agent_a" for m in inbox("agent_a")))
    inbox("agent_b"); inbox("operator")

    print("5. dispatch → worker → result comes back to the sender")
    code, out = mb("agent_b", "dispatch", "worker_b", "Summarise the README\nOutput: result.md", "--title", "summarise readme")
    check("agent_b dispatches", code == 0 and "queued job" in out, out)
    job_id = int(out.split("queued job ")[1].split()[0])
    r1, r2 = {}, {}
    a = threading.Thread(target=lambda: r1.update(api("/api/claim", {"worker": "worker_b"})))
    b = threading.Thread(target=lambda: r2.update(api("/api/claim", {"worker": "worker_b"})))
    a.start(); b.start(); a.join(); b.join()
    got = [r for r in (r1, r2) if r.get("job")]
    check("two simultaneous claims: exactly one wins", len(got) == 1, f"{r1} {r2}")
    ticket = got[0]["job"]["ticket"] if got else ""
    st = api("/api/stats")
    check("the claimed job is on the board as working", any(t["id"] == ticket and t["stage"] == "working" for t in st["tickets"]["items"]))
    # the claim above was made by hand, so finish this job by hand too, then let a real worker take the next ones
    api("/api/tickets", [{"id": ticket, "worker": "worker_b", "owner": "agent_b", "title": "summarise readme", "stage": "done"}])

    wb = spawn([os.path.join(ROOT, "worker.py"), "worker_b"])
    code, out = mb("agent_b", "dispatch", "worker_b", "Write the release notes\nOutput: result.md", "--title", "release notes")
    job2 = int(out.split("queued job ")[1].split()[0])
    mail = wait_for(lambda: [m for m in inbox("agent_b") if "finished" in (m["subject"] or "")], 30)
    check("the result is mailed to agent_b (the sender), not the default agent", bool(mail) and mail[0]["from"] == "worker_b" and mail[0]["kind"] == "note", str(mail))
    check("agent_a got nothing", inbox("agent_a") == [])
    code, out = mb("agent_b", "job", str(job2), "--json")
    j = json.loads(out)
    t2 = j["ticket"]["id"]
    check("ticket waits in review with the worker's output", j["ticket"]["stage"] == "review" and "Done. Wrote" in j["ticket"]["result"], j["ticket"]["stage"])
    check("progress lines were recorded while it ran", len(j["ticket"]["tail"]) >= 3, str(j["ticket"]["tail"]))
    art = urllib.request.urlopen(URL + f"/files/{t2}/output.txt", timeout=10).read().decode()
    check("full output is stored as an artifact", "Done. Wrote" in art)
    check("the job ran in its own directory", os.path.isfile(os.path.join(tmp, "work", t2, "result.md")))

    print("6. review")
    code, out = mb("operator", "reject", t2, "notes are missing the breaking change")
    check("operator rejects with a reason", code == 0, out)
    m = inbox("agent_b")
    check("the owner is asked to fix it, with the reason", len(m) == 1 and m[0]["kind"] == "ask" and "breaking change" in m[0]["body"], str(m))
    check("ticket is back to working", json.loads(mb("agent_b", "job", str(job2), "--json")[1])["ticket"]["stage"] == "working")
    mb("agent_b", "task", t2, "review", "release notes", "added the breaking change")
    code, out = mb("operator", "accept", t2)
    check("operator accepts", code == 0, out)
    check("ticket is done", json.loads(mb("agent_b", "job", str(job2), "--json")[1])["ticket"]["stage"] == "done")
    inbox("agent_b")

    print("7. failures are reported, never swallowed")
    code, out = mb("agent_a", "dispatch", "worker_b", "FAIL on purpose", "--title", "will fail")
    mail = wait_for(lambda: [m for m in inbox("agent_a") if "FAILED" in (m["subject"] or "")], 30)
    check("a failing job mails an ask to its sender", bool(mail) and mail[0]["kind"] == "ask" and "exit code 1" in mail[0]["body"], str(mail))
    wa = spawn([os.path.join(ROOT, "worker.py"), "worker_a"])
    code, out = mb("agent_a", "dispatch", "worker_a", "SLOW job that hangs", "--title", "will hang")
    job4 = int(out.split("queued job ")[1].split()[0])
    time.sleep(1.5)
    code, out = mb("agent_a", "note", str(job4), "also add tests")
    check("a note to a running job is registered", code == 0, out)
    mail = wait_for(lambda: [m for m in inbox("agent_a") if "FAILED" in (m["subject"] or "")], 40)
    check("a hanging job is killed at its timeout and reported", bool(mail) and "timed out" in mail[0]["body"], str(mail))
    check("the undelivered note is quoted back, not lost", bool(mail) and "also add tests" in mail[0]["body"])
    code, out = mb("agent_a", "board")
    check("board shows the failures", "failed" in out, out)

    print("7a. a question stays open until it is answered")
    inbox("agent_a"); inbox("agent_b")
    code, out = mb("operator", "send", "agent_a", "Which branch do I deploy from?", "--kind", "ask")
    qid = int(out.split("#")[1].split()[0])
    first = api("/api/inbox?me=agent_a")
    check("the question arrives", any(m["id"] == qid for m in first["messages"]))
    again = api("/api/inbox?me=agent_a")
    check("after it was read, it is still listed as owed", not again["messages"] and qid in [m["id"] for m in again["owed"]], str(again)[:300])
    check("the board shows it as an open question", any(a["id"] == qid for a in api("/api/stats")["open_asks"]))
    code, out = mb("agent_a", "send", "operator", "ok", "--kind", "receipt")
    check("a receipt does not count as an answer", qid in [m["id"] for m in api("/api/inbox?me=agent_a&peek=1")["owed"]])
    code, out = mb("agent_a", "send", "operator", "From release/1.2", "--re", str(qid))
    check("a reply settles it", code == 0 and qid not in [m["id"] for m in api("/api/inbox?me=agent_a&peek=1")["owed"]]
          and not any(a["id"] == qid for a in api("/api/stats")["open_asks"]), out)
    code, out = mb("agent_a", "send", "operator", "x", "--re", "999999")
    check("replying to something that is not your question is refused", code != 0, out)
    owed = api("/api/inbox?me=agent_a&peek=1")["owed"]
    reports = [m for m in owed if "FAILED" in (m["subject"] or "")]
    check("a worker's failure report stays owed too", len(reports) >= 1, str(owed)[:300])
    tid = reports[0]["subject"].split("]")[0].lstrip("[")
    mb("agent_a", "accept", tid)
    check("dealing with the failed ticket settles its report", tid not in str(api("/api/inbox?me=agent_a&peek=1")["owed"]))
    inbox("operator")

    print("7b. file claims")
    code, out = mb("agent_a", "reserve", "src/api/*.py", "docs/README.md", "--why", "refactor")
    check("an agent can claim files", code == 0 and "reserved 2" in out, out)
    code, out = mb("agent_b", "reserve", "src/api/users.py")
    check("an overlapping claim is refused and names the holder", code != 0 and "held by agent_a" in out, out)
    code, out = mb("agent_b", "reserve", "src", "tests/x.py")
    check("claiming a parent directory is refused too, and nothing is half-reserved", code != 0 and "tests/x.py" not in mb("agent_b", "leases")[1], out)
    code, out = mb("agent_b", "reserve", "src/web/app.js")
    check("non-overlapping files can be claimed", code == 0, out)
    mb("agent_a", "release")
    code, out = mb("agent_b", "reserve", "src/api/users.py")
    check("after release the files are free", code == 0, out)
    api("/api/reserve", {"me": "agent_a", "paths": ["tmp/x"], "minutes": 1})
    with_db = api("/api/leases")
    check("claims carry an expiry", all(l["expires"] > with_db["now"] for l in with_db["leases"]) and len(with_db["leases"]) == 3, str(with_db))
    mb("agent_a", "release"); mb("agent_b", "release")

    print("7c. send back and redo stays one piece of work")
    wb2 = spawn([os.path.join(ROOT, "worker.py"), "worker_b"])
    inbox("agent_b")
    code, out = mb("agent_b", "dispatch", "worker_b", "Write the changelog\nOutput: result.md", "--title", "changelog")
    jr = int(out.split("queued job ")[1].split()[0])
    wait_for(lambda: [m for m in inbox("agent_b") if "finished" in (m["subject"] or "")], 30)
    tr = json.loads(mb("agent_b", "job", str(jr), "--json")[1])["ticket"]["id"]
    code, out = mb("agent_b", "redo", tr, "the breaking change is missing")
    check("redo sends it back and queues the next attempt", code == 0 and "next attempt" in out, out)
    jn = int(out.split("queued job ")[1].split()[0])
    wait_for(lambda: [m for m in inbox("agent_b") if "finished" in (m["subject"] or "")], 30)
    nj = json.loads(mb("agent_b", "job", str(jn), "--json")[1])
    check("the next attempt gets the original brief plus the reviewer's note",
          "Write the changelog" in nj["job"]["task"] and "breaking change is missing" in nj["job"]["task"], nj["job"]["task"][:200])
    story = [e["type"] for e in api("/api/events?limit=500")["events"] if e.get("root") == tr and e["type"] != "progress"]
    check("both attempts are on one story: dispatch → review → reject → redo → claim → review",
          story == ["dispatch", "claim", "review", "reject", "redo", "claim", "review"], str(story))
    mb("agent_b", "accept", nj["ticket"]["id"])
    wb2.terminate()

    print("8. the flow log tells the whole story")
    code, out = mb("agent_b", "flow", t2)
    steps = [l.split()[1:] for l in out.splitlines()]
    order = [x for x in ("dispatches", "picks", "hands", "sends", "accepts") if any(x in " ".join(st) for st in steps)]
    check("one task's story: dispatch → pick up → hand back → sent back → accepted", order == ["dispatches", "picks", "hands", "sends", "accepts"], out)
    check("progress lines from the run are in it", "planning" in out or "doing the work" in out, out)
    code, out = mb("agent_a", "log", "-n", "200")
    check("the log shows who talked to whom and who failed", "says in #all" in out and "FAILED" in out and "asks" in out, out[-600:])
    st = api("/api/stats")
    check("stats expose rooms and who is doing what", "rooms" in st and "now_doing" in st)

    print("9. goals: a main task, its sub-tasks, and a lead asked to split it")
    g = api("/api/goal", {"me": "operator", "title": "ship the report", "lead": "agent_a", "brief": "cover, body and numbers"})
    check("a goal opens", g.get("ok") and g.get("goal"), str(g))
    m = [x for x in inbox("agent_a") if x["kind"] == "ask" and f"#{g['goal']}" in x["body"]]
    check("the lead is asked to split it, with the goal number", len(m) == 1, str(m)[:300])
    # files the person attaches: uploaded first, then named when asking; the agent gets their path
    def up(tid, name, data):
        req = urllib.request.Request(f"{URL}/api/upload?tid={tid}&name={urllib.parse.quote(name)}", data=data, method="POST")
        try:
            return json.loads(urllib.request.urlopen(req, timeout=10).read())
        except urllib.error.HTTPError as e:
            return json.loads(e.read())
    u1, u2 = up("att-t1", "草图 1.png", b"\x89PNG" + b"0" * 5000), up("att-t1", "clip.mp4", b"v" * 20000)
    check("a picture and a video can be attached", u1.get("ok") and u1["size"] == 5004 and u2.get("ok"), str(u1) + str(u2))
    check("a program is not kept", not up("att-t1", "run.exe", b"MZ").get("ok") and not up("att-t1", "../x.png", b"1").get("ok"))
    rq = urllib.request.Request(f"{URL}/files/att-t1/clip.mp4", headers={"Range": "bytes=100-199"})
    rs = urllib.request.urlopen(rq, timeout=10)
    check("a video is served in ranges, so it can be scrubbed", rs.status == 206 and len(rs.read()) == 100 and rs.headers.get("Content-Type") == "video/mp4", str(rs.status))
    ga = api("/api/goal", {"me": "operator", "title": "redraw this", "lead": "agent_a", "brief": "make it cleaner",
                           "files": [{"tid": "att-t1", "name": "草图 1.png"}, {"tid": "att-t1", "name": "missing.png"}]})
    gv = [x for x in api("/api/events")["goals"] if x["id"] == ga.get("goal")]
    ma = [x for x in inbox("agent_a") if f"#{ga.get('goal')}" in x["body"]]
    check("a main task keeps what was attached and tells its lead where the file is", gv and [f["name"] for f in gv[0]["files"]] == ["草图 1.png"] and ma and "att-t1/草图 1.png" in ma[0]["body"], str(gv)[:300])
    lb = api("/api/label", {"key": f"g{g['goal']}", "title": "ship the Q3 report", "pinned": True})
    ev = api("/api/events")
    check("a main task can be renamed and pinned", lb.get("ok") and [x["title"] for x in ev["goals"] if x["id"] == g["goal"]] == ["ship the Q3 report"] and ev["labels"][f"g{g['goal']}"]["pinned"], str(lb))
    lb = api("/api/label", {"key": f"g{g['goal']}", "pinned": False, "archived": True})
    lab = api("/api/events")["labels"][f"g{g['goal']}"]
    check("unpinning and putting away keep the name", lb.get("ok") and not lab["pinned"] and lab["archived"], str(lab))
    api("/api/label", {"key": f"g{g['goal']}", "archived": False})
    check("an empty name or an unknown item is refused", not api("/api/label", {"key": f"g{g['goal']}", "title": "  "}).get("ok") and not api("/api/label", {"key": "t-nope", "title": "x"}).get("ok"))
    code, out = mb("agent_a", "step", str(g["goal"]), "reading what the report needs")
    gs = [x for x in api("/api/events").get("goals", []) if x["id"] == g["goal"]]
    check("the lead says what they are doing and it shows on the goal", code == 0 and gs and [s["text"] for s in gs[0]["steps"]] == ["reading what the report needs"] and gs[0]["steps"][0]["who"] == "agent_a", out + str(gs)[:300])
    check("the goal knows whether the lead has seen it", gs and "seen" in gs[0], str(gs)[:200])
    check("a step on a goal that does not exist is refused", not api("/api/goal/step", {"me": "agent_a", "goal": 99999, "text": "x"}).get("ok"))
    code, out = mb("agent_a", "dispatch", "worker_a", "write the cover", "--title", "cover", "--goal", str(g["goal"]))
    check("a sub-task is dispatched under the goal", code == 0, out)
    def linked():
        ev = api("/api/events?limit=200")
        return ev if g["goal"] in ev.get("parents", {}).values() else None
    ev = wait_for(linked, 20)
    check("events carry goals and which task hangs under which", bool(ev) and any(x["id"] == g["goal"] and x["lead"] == "agent_a" for x in ev["goals"]), str(ev)[:200])
    bad = api("/api/dispatch", {"sender": "agent_a", "worker": "worker_a", "task": "x", "goal": 9999})
    check("a sub-task under a goal that does not exist is refused", not bad.get("ok"), str(bad))
    bad = api("/api/goal", {"me": "operator", "title": "x", "lead": "worker_a"})
    check("only an agent can lead a goal", not bad.get("ok"), str(bad))
    def claimed():      # the task is keyed job-N until a worker claims it, then by its ticket id
        ks = [k for k, v in api("/api/events?limit=200")["parents"].items() if v == g["goal"] and not k.startswith("job-")]
        return ks[0] if ks else None
    tid = wait_for(claimed, 30)
    t = api(f"/api/ticket?id={tid}")
    check("one ticket's detail comes with its brief", t.get("ok") and t.get("job", {}).get("task") == "write the cover", str(t)[:300])
    st = api("/api/settings", {"lang": "en", "evil": "x"})
    check("settings keep known keys only", st.get("settings") == {"lang": "en"} and len(st.get("catalog", [])) > 5, str(st)[:200])
    check("settings refuse a body that is not an object", not api("/api/settings", [1, 2]).get("ok"))
    n0 = len(api("/api/events?limit=5")["goals"])
    bad = api("/api/goal", {"me": "agent_a", "title": "x", "lead": "agent_a"})
    check("nobody leads their own goal, and no orphan goal is left behind", not bad.get("ok") and len(api("/api/events?limit=5")["goals"]) == n0, str(bad))
    long = api("/api/goal", {"me": "operator", "title": "t" * 300})
    kept = [x for x in api("/api/events?limit=5")["goals"] if x["id"] == long.get("goal")]
    check("a long goal title is not silently cut: the whole text is kept as the brief", bool(kept) and len(kept[0]["title"]) == 120 and len(kept[0]["brief"] or "") == 300, str(kept)[:120])
    # calling it off: the person who asked changes their mind
    gs = api("/api/goal", {"me": "operator", "title": "call this off", "lead": "agent_a"})
    qj = api("/api/dispatch", {"sender": "agent_a", "worker": "worker_a", "task": "never start this", "title": "never starts", "goal": gs.get("goal")})
    st = api("/api/stop", {"me": "operator", "goal": gs.get("goal")})
    ev = api("/api/events?limit=80")
    check("a goal can be called off, and what was queued under it is stopped with it", st.get("ok") and st.get("n") == 1
          and [x for x in ev["goals"] if x["id"] == gs.get("goal")][0].get("stopped")
          and any(e["type"] == "stop" and e["ref"] == f"job-{qj.get('job')}" for e in ev["events"]), str(st) + str(qj))
    check("a stopped task is not handed to its worker", not any(j["id"] == qj.get("job") for j in api("/api/jobs").get("jobs", [])))
    check("nothing more goes out under a stopped goal", not api("/api/dispatch", {"sender": "agent_a", "worker": "worker_a", "task": "x", "goal": gs.get("goal")}).get("ok"))
    api("/api/stop", {"me": "operator", "goal": gs.get("goal")})
    told = [x for x in inbox("agent_a") if "called off goal %s " % gs.get("goal") in x["body"]]
    check("the lead is told, once, to stop handing things out", len(told) == 1, str(told)[:200])
    check("there is nothing to stop in a task that is neither queued nor running", not api("/api/stop", {"me": "operator", "ticket": "no-such-ticket"}).get("ok")
          and not api("/api/stop", {"me": "nobody", "goal": gs.get("goal")}).get("ok"))
    check("an asset outside assets/ is not served", not api("/assets/server.py").get("ok", False) and not api("/assets/nope.png").get("ok", False))

    print("10. scenes: dispatch templates with their own rules, and a capped second round")
    code, out = mb("agent_a", "scenes")
    check("the five scenes are listed", code == 0 and all(w in out for w in ("review", "plan", "check", "work", "ask")), out)
    g2 = api("/api/goal", {"me": "operator", "title": "scenes goal", "lead": "agent_b"})
    m2 = [x for x in inbox("agent_b") if x["kind"] == "ask" and f"#{g2.get('goal')}" in x["body"]]
    check("the lead's request names the scenes", bool(m2) and "scene=" in m2[0]["body"], str(m2)[:200])
    bad = api("/api/dispatch", {"sender": "agent_a", "worker": "worker_a", "task": "x", "scene": "nope"})
    check("an unknown scene is refused", not bad.get("ok"), str(bad))
    code, out = mb("agent_a", "dispatch", "worker_a", "check the cover change", "--title", "review cover", "--scene", "review")
    jid = int(re.search(r"job (\d+)", out).group(1)) if code == 0 else 0
    def finished(j):
        def f():
            r = api(f"/api/job?id={j}")
            return r if r.get("ticket") and r["ticket"]["stage"] in ("review", "done", "failed") else None
        return f
    r = wait_for(finished(jid), 30) or {}
    job = r.get("job") or {}
    check("the worker gets the scene's rules in front of the brief", job.get("task", "").startswith("【场景：审改动】")
          and "只看不改" in job.get("task", "") and job.get("task", "").endswith("check the cover change") and job.get("brief") == "check the cover change", job.get("task", "")[:120])
    tid = (r.get("ticket") or {}).get("id", "")
    mail = [x for x in inbox("agent_a") if tid and tid in (x["subject"] or "")]
    check("the result comes back with what to do with it", bool(mail) and "scene rule" in mail[0]["body"] and "逐条回代码核实" in mail[0]["body"], str(mail)[:200])
    ev = api("/api/events?limit=300")
    check("events say which scene a card is", (ev.get("scenes", {}).get(tid) or {}).get("name") == "审改动", str(ev.get("scenes"))[:200])
    bad = api("/api/again", {"me": "agent_a", "ticket": tid, "note": ""})
    check("a next round needs a note on what was done", not bad.get("ok"), str(bad))
    a2 = api("/api/again", {"me": "agent_a", "ticket": tid, "note": "1 fixed, 2 kept: by design"})
    check("a second round is queued", a2.get("ok") and a2.get("round") == 2, str(a2))
    r2 = wait_for(finished(a2.get("job", 0)), 30) or {}
    t2 = (r2.get("job") or {}).get("task", "")
    check("round two carries the round-two rules, the last answer and the note", "第 2 轮" in t2 and "只做轻量复核" in t2 and "上一轮你给的结果" in t2
          and "1 fixed, 2 kept" in t2 and t2.startswith("【场景：审改动 · 第 2 轮】"), t2[:200])   # the echo worker's last answer quotes the round-one header
    again_twice = api("/api/again", {"me": "agent_a", "ticket": tid, "note": "same note again"})
    check("the same ticket cannot go again twice", not again_twice.get("ok"), str(again_twice))
    a3 = api("/api/again", {"me": "agent_a", "ticket": (r2.get("ticket") or {}).get("id", ""), "note": "more"})
    check("a third round is refused: the scene allows two", not a3.get("ok") and "limit" in a3.get("error", ""), str(a3))
    before = api(f"/api/job?id={(r2.get('job') or {}).get('id', 0)}")["ticket"]
    n_ev = len(api("/api/events?limit=500")["events"])
    over = api("/api/again", {"me": "agent_a", "ticket": before["id"], "note": "x", "force": True, "worker": "nobody"})
    after = api(f"/api/job?id={(r2.get('job') or {}).get('id', 0)}")["ticket"]
    check("when the next round cannot be queued, the ticket is left exactly as it was", not over.get("ok") and after["stage"] == before["stage"]
          and not after.get("operator_action") and len(api("/api/events?limit=500")["events"]) == n_ev, f"{over} {after.get('stage')}")
    plain = api("/api/again", {"me": "agent_a", "ticket": t["ticket"]["id"] if t.get("ticket") else "", "note": "x"})
    check("a task without a review scene cannot go again", not plain.get("ok"), str(plain))
    rd = api("/api/redo", {"me": "agent_a", "ticket": (r2.get("ticket") or {}).get("id", ""), "note": "too vague"})
    r3 = wait_for(finished(rd.get("job", 0)), 30) or {}
    t3 = (r3.get("job") or {}).get("task", "")
    check("a redo keeps the scene and its round, without stacking the rules twice", rd.get("ok") and t3.startswith("【场景：审改动 · 第 2 轮】")
          and t3.split("--- 任务 ---")[1].split("--- 上一轮你给的结果 ---")[0].count("【场景") == 0 and "too vague" in t3
          and "1 fixed, 2 kept" in t3, t3[:200])

    print("11. agents tab: install help for what is missing, one-click add for what is installed")
    cat = {a["id"]: a for a in api("/api/settings")["catalog"]}
    check("the catalog says what is installed and how to install the rest", cat["fakebot"]["installed"] and not cat["ghostbot"]["installed"]
          and cat["claude"]["install"].startswith("npm install") and cat["claude"]["url"].startswith("https://"), str(cat.get("fakebot")))
    miss = api("/api/join", {"id": "ghostbot", "step": "check"})
    check("adding an agent that is not installed is refused", not miss.get("ok") and miss.get("error") == "not installed", str(miss))
    ins = api("/api/install", {"id": "ghostbot"})
    got = wait_for(lambda: next((x for x in api("/api/settings")["catalog"] if x["id"] == "ghostbot" and x["setup"].get("phase") != "running"), None), 20) or {}
    check("one-click install runs the install command, shows its output, and the agent then counts as installed",
          ins.get("ok") and got.get("setup", {}).get("phase") == "done" and got.get("installed") and "installed" in got["setup"]["lines"], str(got.get("setup")))
    noc = api("/api/install", {"id": "trae"})
    check("an agent without a confirmed install command is not installed blindly", not noc.get("ok"), str(noc))
    lg = api("/api/login", {"id": "fakebot"})
    check("sign in hands back the command it would open a terminal for", lg.get("ok") and lg.get("command", "").endswith("fakebot"), str(lg))
    chk = api("/api/join", {"id": "fakebot", "step": "check"})
    check("try it runs the agent once and shows what it said", chk.get("ok") and "OK" in chk.get("said", ""), str(chk))
    par = api("/api/join", {"id": "parrotbot", "step": "check"})
    check("an agent that only echoes the prompt back does not pass the check", not par.get("ok"), str(par))
    check("trying does not put it on the board", "fakebot" not in api("/api/stats")["workers"])
    jn = api("/api/join", {"id": "fakebot", "step": "join"})
    wf = json.load(open(workers_file))
    check("add to board writes workers.json and lists the new worker", jn.get("ok") and "fakebot" in wf and "fakebot" in api("/api/stats")["workers"]
          and wf["worker_a"]["timeout"] == 4, str(jn))
    import sqlite3                    # earlier sections leave jobs open; the 10-open-jobs guard is not what this checks
    with sqlite3.connect(os.path.join(tmp, "db.sqlite3")) as cx:
        cx.execute("update job set status='done' where status in ('new','taken')")
    dj = api("/api/dispatch", {"sender": "agent_b", "worker": "fakebot", "task": "say hi", "files": [{"tid": "att-t1", "name": "clip.mp4"}]})
    jt = api(f"/api/job?id={dj.get('job')}") if dj.get("ok") else {}
    check("a dispatched task carries the path of its attachment", "att-t1/clip.mp4" in (jt.get("job") or {}).get("task", "") and "clip.mp4" in (jt.get("job") or {}).get("files", ""), str(jt)[:300])
    rj = wait_for(finished(dj.get("job", 0)), 30) or {}
    check("the added worker was started and actually takes work", (rj.get("ticket") or {}).get("stage") == "review"
          and (rj.get("ticket") or {}).get("worker") == "fakebot", json.dumps(dj)[:200] + " | " + json.dumps(rj)[:200] + " | " + (open(os.path.join(tmp, "fakebot.log")).read()[-400:] if os.path.exists(os.path.join(tmp, "fakebot.log")) else "no log"))
    made = {x["name"]: x for x in (rj.get("ticket") or {}).get("artifacts", []) if isinstance(x, dict)}
    check("what the worker made is kept with its answer: the report and the picture, not the program or the task sheet",
          "report.md" in made and "pic.png" in made and made["pic.png"].get("made") and "tool.exe" not in made and "TASK.md" not in made, str(list(made)))
    res = api("/api/events?limit=1").get("results", {}).get((rj.get("ticket") or {}).get("id", ""), {})
    check("the canvas is told the result: the answer's first lines and the files made, without the log files",
          res.get("text", "").startswith("OK") and sorted(f["name"] for f in res.get("files", [])) == ["pic.png", "report.md"]
          and res["files"][0].get("size") and res.get("log"), str(res)[:300])
    check("a report the worker wrote comes with its own words, to show on the card", [f.get("preview", "").strip() for f in res.get("files", []) if f["name"] == "report.md"] == ["# report"]
          and not any("preview" in f for f in res.get("files", []) if f["name"] == "pic.png"), str(res)[:300])
    got = urllib.request.urlopen(f"{URL}/files/{(rj.get('ticket') or {}).get('id', '')}/pic.png", timeout=10)
    check("a picture the worker made can be opened", got.status == 200 and got.read() == b"PNGx" and got.headers.get("Content-Type") == "image/png")

    print("12. structured output: real steps, a note mid-run continues the session, a git job works in its own copy")
    repo = os.path.join(tmp, "repos", "r1")
    os.makedirs(repo)
    for g in (["init", "-q", "-b", "main"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "start"]):
        subprocess.run(["git", "-C", repo] + g, check=True)
    spawn([os.path.join(ROOT, "worker.py"), "jsonbot"], MAILBOX_WORK_ROOTS=os.path.join(tmp, "repos"))
    with sqlite3.connect(os.path.join(tmp, "db.sqlite3")) as cx:
        cx.execute("update job set status='done' where status in ('new','taken')")
    j1 = api("/api/dispatch", {"sender": "agent_b", "worker": "jsonbot", "task": "make a hello file", "cwd": repo}).get("job", 0)
    tk = lambda jid: (api(f"/api/job?id={jid}").get("ticket") or {})
    seen = wait_for(lambda: any("运行 ls -la" in x for x in tk(j1).get("tail") or []), 20)
    check("a tool call shows up as a real step, not as a guessed output line", seen, str(tk(j1).get("tail")))
    check("the job runs in its own copy on its own branch, not in the folder it was pointed at",
          ((api(f"/api/ticket?id={tk(j1).get('id')}").get("ticket") or {}).get("progress") or {}).get("git", {}).get("state") == "running")
    nt = api("/api/note", {"job": j1, "note": "also say banana"})
    r1 = wait_for(finished(j1), 30) or {}
    t1 = api(f"/api/ticket?id={(r1.get('ticket') or {}).get('id')}").get("ticket") or {}
    pg = t1.get("progress") or {}
    check("a note mid-run stops the agent and the same session carries on with it",
          nt.get("ok") and t1.get("stage") == "review" and "banana" in (t1.get("result") or "")
          and any("收到插话" in x for x in t1.get("tail") or []), json.dumps(t1)[:400])
    check("the final answer is kept apart from the JSON, and the token use the agent reported is recorded",
          (t1.get("result") or "").startswith("heard:") and (pg.get("usage") or {}).get("in") == 50 and pg.get("model") == "fake-1", "result=%r usage=%r model=%r" % ((t1.get("result") or "")[:80], pg.get("usage"), pg.get("model")))
    g1 = pg.get("git") or {}
    check("the change is committed on its branch, the original folder untouched, the diff attached",
          g1.get("state") == "open" and g1.get("files") == ["hello.txt"] and not os.path.exists(os.path.join(repo, "hello.txt"))
          and any(a.get("name") == "changes.diff" for a in t1.get("artifacts") or []), "state=%r files=%r stat=%r err=%r in_repo=%r arts=%r" % (g1.get("state"), g1.get("files"), g1.get("stat"), g1.get("error"), os.path.exists(os.path.join(repo, "hello.txt")), [a.get("name") for a in t1.get("artifacts") or []]))
    mg = api("/api/git", {"ticket": t1.get("id"), "action": "merge"})
    check("merge brings the change into the original folder and cleans up the copy",
          mg.get("ok") and open(os.path.join(repo, "hello.txt")).read().startswith("hello banana")
          and not os.path.exists(g1.get("worktree", "/x")) and "xzt/" not in subprocess.run(["git", "-C", repo, "branch"], capture_output=True, text=True).stdout, str(mg))
    j2 = api("/api/dispatch", {"sender": "agent_b", "worker": "jsonbot", "task": "quick one", "cwd": repo}).get("job", 0)
    r2 = wait_for(finished(j2), 30) or {}
    tid2 = (r2.get("ticket") or {}).get("id")
    dp = api("/api/git", {"ticket": tid2, "action": "drop"})
    check("drop throws the change away: nothing lands in the original folder",
          dp.get("ok") and not os.path.exists(os.path.join(repo, "bye.txt")) and "xzt/" not in subprocess.run(["git", "-C", repo, "branch"], capture_output=True, text=True).stdout, str(dp))
    check("a change that was already merged or dropped cannot be merged again", not api("/api/git", {"ticket": tid2, "action": "merge"}).get("ok"))
    pf = api("/api/agent?name=jsonbot")
    w = pf.get("work") or {}
    check("a participant's page adds up their work: jobs, token use, how they are run",
          pf.get("ok") and w.get("total") == 2 and (w.get("usage") or {}).get("in") == 60 and w.get("usage_jobs") == 2
          and (pf.get("run") or {}).get("notes") is True and (pf.get("run") or {}).get("structured") is True
          and all(j.get("took") is not None for j in w.get("jobs") or []), json.dumps(pf)[:500])
    pa = api("/api/agent?name=agent_b")
    check("an agent's page counts what they handed out", pa.get("ok") and pa["gave"]["dispatched"] >= 3 and pa["role"] == "agent", json.dumps(pa.get("gave")))
    check("a name that is not on the board has no page", not api("/api/agent?name=nobody").get("ok"))

    print("13. connected context: the desk's Relate graph briefs the next worker, answers Cypher, and never gates a job")
    ctx_on = api("/api/events").get("context")
    if not ctx_on:
        print("  (skipped: relate-db is not installed in this interpreter)")
    else:
        def job_id(out):
            return int(re.search(r"queued job (\d+)", out).group(1))

        def stage_of(jid):
            t = api(f"/api/job?id={jid}").get("ticket") or {}
            return t.get("stage"), t.get("id")

        code, out = mb("agent_a", "dispatch", "worker_b", "Tighten the retry loop in billing/retry.py so a timeout backs off.", "--title", "Tighten retry loop")
        j1 = job_id(out)
        check("the first task on a file goes out with nothing attached: the graph has nothing to say yet",
              code == 0 and "connected fact" not in out and ctxmod_mark not in api(f"/api/job?id={j1}")["job"]["task"], out)
        t1 = wait_for(lambda: stage_of(j1)[0] == "review" and stage_of(j1)[1], 30)
        code, out = mb("agent_a", "reject", t1, "Kept the old backoff constant, and billing/test_retry.py still fails on the 429 case.")
        check("the reviewer sends it back with a reason", code == 0, out)

        code, out = mb("agent_b", "dispatch", "worker_a", "Add jitter to the backoff in billing/retry.py.", "--title", "Add jitter")
        j2 = job_id(out)
        task2 = api(f"/api/job?id={j2}")["job"]["task"]
        check("a later task on the same file is told who tried before and why it was sent back",
              ctxmod_mark in task2 and "worker_b" in task2 and "old backoff constant" in task2 and "connected fact" in out, task2[-600:] + out)
        check("the fact arrived over the file both tasks touch, not over similar wording", "`retry.py`" in task2.split(ctxmod_mark)[1], task2[-400:])
        ev = api("/api/events")
        known = [v for v in ev.get("known", {}).values() if v.get("job") == f"job-{j2}"]
        check("the canvas is told how many facts the attempt was given", known and known[0]["n"] >= 1, str(ev.get("known")))
        wait_for(lambda: stage_of(j2)[0] in ("review", "failed"), 30)

        r = api("/api/context?text=" + urllib.parse.quote("Rename things in billing/retry.py"))
        check("asking the graph directly works (a broken graph would hide behind 'nothing attached')",
              r.get("ok") and not r.get("error") and "worker_b" in (r.get("block") or ""), str(r)[:300])
        before = len(api("/api/events?limit=500").get("events", []))
        code, out = mb("agent_a", "remember", "retry() is imported by the nightly export: keep its signature.", "--file", "billing/retry.py")
        ev2 = api("/api/events?limit=500").get("events", [])
        check("a note about a file is not a task: nothing new appears in the flow", code == 0 and len(ev2) == before
              and not any(str(e.get("root", "")).startswith("note-") for e in ev2), out)
        r = api("/api/context?cwd=/srv/app&text=" + urllib.parse.quote("Sort the imports in billing/retry.py"))
        check("the note reaches later work on that file, however the path was spelled", "nightly export" in (r.get("block") or ""), str(r)[:400])
        code, out = mb("agent_a", "remember", "nothing", "--task", "no-such-ticket")
        check("a note about a task nobody has heard of is refused", code != 0 or "no task" in out, out)

        g = api("/api/graph", {"cypher": "MATCH (f:File {name: 'retry.py'})<-[:TOUCHED]-(t:Task)<-[:ABOUT]-(l:Lesson) "
                                         "MATCH (t)-[:ASSIGNED_TO]->(a:Agent) RETURN t.id AS task, a.name AS worker, l.text AS why"})
        check("one Cypher statement answers: who touched this file and why did it fail",
              g.get("ok") and len(g["rows"]) == 1 and g["rows"][0]["worker"] == "worker_b" and "backoff" in g["rows"][0]["why"], str(g))
        g = api("/api/graph", {"cypher": f"MATCH (t:Task {{id: 'job-{j2}'}})-[e:GIVEN]->(x:Task) RETURN x.id AS id, e.why AS why"})
        check("the hand-over itself is in the graph: the task is linked to the facts it was given",
              g.get("ok") and [r["id"] for r in g["rows"]] == [f"job-{j1}"] and "retry.py" in g["rows"][0]["why"], str(g))
        api("/api/graph", {"cypher": "CREATE (:Junk {made_by: 'a test'})"})
        g = api("/api/graph", {"cypher": "MATCH (j:Junk) RETURN count(j) AS n"})
        check("an agent's query cannot change the graph: a write is rolled back", g.get("ok") and g["rows"][0]["n"] == 0, str(g))
        g = api("/api/graph", {"cypher": "MATCH (t:Task RETURN t"})
        check("a statement that does not parse comes back as an error, not a crash", not g.get("ok") and g.get("error"), str(g))

        code, out = mb("agent_a", "remember", "billing/retry.py is imported by the nightly export; keep retry()'s signature.", "--file", "billing/retry.py")
        check("an agent leaves a note on a file", code == 0 and "remembered" in out, out)
        code, out = mb("agent_b", "recall", "Rename retry() in billing/retry.py", "--worker", "worker_b")
        check("recall shows the earlier attempt, the reason and the note before anything is dispatched",
              code == 0 and "old backoff constant" in out and "nightly export" in out, out)
        check("recall shows each worker's record on connected work", "worker_b" in out and "sent back or failed" in out, out)

        code, out = mb("agent_a", "dispatch", "worker_b", "SLOW rewrite billing/retry.py around a token bucket.", "--title", "Token bucket")
        j3 = job_id(out)
        wait_for(lambda: stage_of(j3)[0] == "working", 20)
        code, out = mb("agent_b", "recall", "Fix the import order in billing/retry.py", "--worker", "worker_a")
        check("work that is going on right now on the same file is flagged", "worker_b is working on" in out and f"job-{j3}" in out, out)
        api("/api/stop", {"me": "agent_a", "ticket": stage_of(j3)[1]})

        st = api("/api/context")
        check("the store is one Relate file next to the database, with a read-only snapshot for outside agents",
              st.get("ok") and os.path.isfile(st["store"]) and os.path.isfile(st["snapshot"]) and st["nodes"].get("Task", 0) >= 3
              and st["relationships"].get("TOUCHED", 0) >= 3, str(st))
        v = api("/api/graph?task=" + f"job-{j2}")
        labels = {n["label"] for n in v.get("nodes", [])}
        check("the picture of one task reaches its worker, its files, the earlier attempt and the lesson",
              v.get("ok") and {"Task", "Agent", "File", "Lesson"} <= labels and any(l["type"] == "GIVEN" for l in v["links"]), str(labels))
finally:
    subprocess.run(["pkill", "-f", "worker.py fakebot"], check=False)
    subprocess.run(["pkill", "-f", "worker.py jsonbot"], check=False)
    for p in procs:
        p.terminate()
    for p in procs:
        try:
            p.wait(timeout=5)
        except Exception:
            p.kill()
    if failed and "-v" in sys.argv:
        for p in procs:
            print("-----", p.args[1], "\n", (p.stdout.read() or "")[-3000:])
    shutil.rmtree(tmp, ignore_errors=True)

print(f"\n{passed} passed, {len(failed)} failed" + (": " + "; ".join(failed) if failed else ""))
sys.exit(1 if failed else 0)
