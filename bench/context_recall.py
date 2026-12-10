#!/usr/bin/env python3
"""Does the right reason reach the next worker? A small, honest measurement. No model, no API key.

    python3 bench/context_recall.py

1. History. A real desk (server.py + worker processes) runs 24 earlier jobs on a made-up shop codebase.
   12 are sent back with a project-specific reason nobody could guess (\"finance's importer reads ';' and
   integer cents\"). 12 are accepted and only add noise. In half of the sent-back jobs the brief never names
   the file — only the worker's report does (\"Done. Changed billing/export.py\"), as with a real worker that
   finds the code it has to touch.
2. Probes. 36 new briefs, none sharing a sentence with the history:
     12 name the same file as a sent-back job, about something else       (the reason should come along)
     12 describe the same topic in other words, no file named             (it should come along)
     12 are unrelated                                                      (no reason should come along)
3. Four ways of deciding what the next worker is told, all reading the same history:
     graph       — the desk's own brief (context.Graph.brief_for: the Relate walk behind every dispatch)
     keyword     — the best-matching earlier briefs by shared words and file names (a search over the task list)
     keyword+    — the same, also searching the workers' reports
     last-3      — paste the three most recent reasons into every brief
"""
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import context as ctxmod  # noqa: E402

PY = sys.executable
DESK = os.path.join(ROOT, "bench-desk")

# (case, brief, file the worker changed, brief names the file?, reason it was sent back)
REJECTED = [
    ("01", "Export the daily billing CSV for finance", "billing/export.py", False,
     "Finance's importer reads ';' as the delimiter and amounts as integer cents; this used ',' and floats."),
    ("02", "Show the invoice total with tax", "billing/invoice.py", False,
     "Tax must be rounded per line, not on the total: the auditors reconcile line by line."),
    ("03", "Log users out after a period of inactivity", "auth/session.py", False,
     "The idle timeout must come from settings.SESSION_IDLE, not a hard-coded 15 minutes: enterprise tenants set their own."),
    ("04", "Throttle the public search API", "api/rate_limit.py", False,
     "Limit per API key, not per IP: our biggest customers sit behind one NAT."),
    ("05", "Make the checkout button respond faster", "web/checkout.js", False,
     "It removed the double-submit guard; two clicks now create two orders."),
    ("06", "Add a database index for order lookups", "db/migrations/0042_orders.sql", False,
     "CREATE INDEX without CONCURRENTLY locks the orders table in production."),
    ("07", "Build the monthly revenue report in reports/monthly.py", "reports/monthly.py", True,
     "Months must follow the fiscal calendar that starts in April, not January."),
    ("08", "Send a welcome email to new sign-ups from notify/email.py", "notify/email.py", True,
     "It sends from no-reply@; legal requires the support address as Reply-To on every customer email."),
    ("09", "Make product search tolerate typos in search/index.py", "search/index.py", True,
     "It reindexes everything on startup, which takes 40 minutes on the real catalogue."),
    ("10", "Send a push notification when an order ships, in mobile/push.ts", "mobile/push.ts", True,
     "It also fires at night: users in quiet hours (22:00-08:00 local time) must not be pushed."),
    ("11", "Deploy the API with zero downtime: infra/deploy.yml", "infra/deploy.yml", True,
     "maxUnavailable 1 with two replicas halves capacity during a deploy; keep it at 0."),
    ("12", "Refund a partially shipped order in payments/refund.py", "payments/refund.py", True,
     "It refunded the whole order; only the lines that have not shipped may be refunded."),
]
ACCEPTED = [
    ("13", "Add type hints to billing/export.py", "billing/export.py"),
    ("14", "Rename variables in billing/invoice.py for readability", "billing/invoice.py"),
    ("15", "Add a docstring to every function in auth/session.py", "auth/session.py"),
    ("16", "Move constants out of reports/monthly.py", "reports/monthly.py"),
    ("17", "Fix a typo in the subject line in notify/email.py", "notify/email.py"),
    ("18", "Bump the base image in infra/deploy.yml", "infra/deploy.yml"),
    ("19", "Parse ISO dates in utils/dates.py", "utils/dates.py"),
    ("20", "List users with pagination in api/users.py", "api/users.py"),
    ("21", "Profile page layout in web/profile.js", "web/profile.js"),
    ("22", "Speed up the user tests in tests/test_users.py", "tests/test_users.py"),
    ("23", "Write the setup guide in docs/README.md", "docs/README.md"),
    ("24", "Password strength meter in auth/password.py", "auth/password.py"),
]
BY_FILE = {   # same file as sent-back case N, about something else
    "01": "Add a column for the customer's VAT number in billing/export.py",
    "02": "Show the currency symbol next to amounts in billing/invoice.py",
    "03": "Add a remember-me option to auth/session.py",
    "04": "Return a Retry-After header from api/rate_limit.py",
    "05": "Show a loading spinner in web/checkout.js",
    "06": "Add a courier column in db/migrations/0042_orders.sql",
    "07": "Add a top-10 customers table to reports/monthly.py",
    "08": "Put the company logo in the header of notify/email.py messages",
    "09": "Support synonyms like tee = t-shirt in search/index.py",
    "10": "Translate the messages in mobile/push.ts into German",
    "11": "Add a readiness probe to infra/deploy.yml",
    "12": "Write an audit log line for each refund in payments/refund.py",
}
BY_TOPIC = {  # same topic as sent-back case N, other words, no file
    "01": "The finance export CSV needs a cost-centre column",
    "02": "Invoices should show the discount next to the tax",
    "03": "People say they get logged out too quickly after inactivity",
    "04": "Partners need a higher throttle on the public search API",
    "05": "After the checkout button is clicked, show the order number",
    "06": "Order lookups are slow again, look at the database index",
    "07": "The revenue report needs a quarterly view",
    "08": "The welcome email should link to the help centre",
    "09": "In product search, rank exact matches above typo matches",
    "10": "Also send a push notification when an order is delivered",
    "11": "Zero downtime deploys for the background worker as well",
    "12": "Let support cancel the unshipped part of a partially shipped order",
}
UNRELATED = [
    "Handle leap years when parsing dates in utils/dates.py",
    "Add a sort parameter to api/users.py",
    "Dark mode for web/profile.js",
    "Split tests/test_users.py into smaller files",
    "Document the environment variables in docs/README.md",
    "Require 12 characters minimum in auth/password.py",
    "Replace the favicon in web/static/favicon.ico",
    "Translate the admin pages into Spanish",
    "Rotate the TLS certificates on the staging server",
    "Archive log files older than 90 days to cold storage",
    "Rename the billing-bot Slack integration to finops-bot",
    "Add an export button to the profile page",
]
REASON = {c: r for c, _, _, _, r in REJECTED}


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def build_history():
    """Run the 24 earlier jobs on a real desk: dispatch, work, review."""
    shutil.rmtree(DESK, ignore_errors=True)
    os.makedirs(DESK)
    port, secret = free_port(), "bench"
    url = f"http://127.0.0.1:{port}/{secret}"
    bench_map = {c: f for c, _, f, _, _ in REJECTED} | {c: f for c, _, f in ACCEPTED}
    workers = {n: {"cmd": [PY, os.path.join(ROOT, "bench", "bench_worker.py")], "timeout": 60} for n in ("ada", "ben", "cy")}
    json.dump(workers, open(os.path.join(DESK, "workers.json"), "w"))
    env = dict(os.environ, MAILBOX_SECRET=secret, MAILBOX_PORT=str(port), MAILBOX_HOST="127.0.0.1", MAILBOX_NO_OPEN="1",
               MAILBOX_DB=os.path.join(DESK, "desk.sqlite3"), MAILBOX_AGENTS="lead", MAILBOX_WORKERS="ada,ben,cy",
               MAILBOX_OPERATOR="you", MAILBOX_URL=url, MAILBOX_WORKERS_FILE=os.path.join(DESK, "workers.json"),
               MAILBOX_WORK_DIR=os.path.join(DESK, "work"), MAILBOX_POLL="0.2", MAILBOX_BEAT="0.2", MAILBOX_OPEN_LIMIT="100", BENCH_MAP=json.dumps(bench_map))
    procs = []
    log = open(os.path.join(DESK, "log.txt"), "a")

    def spawn(*a):
        procs.append(subprocess.Popen([PY, *a], cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT))

    def mb(*a):
        r = subprocess.run([PY, os.path.join(ROOT, "mailbox"), *a], cwd=ROOT, env=dict(env, MAILBOX_ME="lead"),
                           capture_output=True, text=True, timeout=60)
        return r.stdout + r.stderr

    def ticket_of(jid, seconds=40):
        end = time.time() + seconds
        while time.time() < end:
            t = json.loads(urllib.request.urlopen(f"{url}/api/job?id={jid}", timeout=10).read()).get("ticket") or {}
            if t.get("stage") == "review":
                return t["id"]
            time.sleep(0.2)
        sys.exit(f"job {jid} did not come back — see bench-desk/log.txt")

    try:
        spawn(os.path.join(ROOT, "server.py"))
        for _ in range(80):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1).read()
                break
            except Exception:
                time.sleep(0.25)
        for w in workers:
            spawn(os.path.join(ROOT, "worker.py"), w)
        order = [(c, b, "reject") for c, b, _, _, _ in REJECTED] + [(c, b, "accept") for c, b, _ in ACCEPTED]
        order.sort(key=lambda x: x[0])
        names = ["ada", "ben", "cy"]
        for i, (c, brief, verdict) in enumerate(order):
            out = mb("dispatch", names[i % 3], f"{brief}. #{c}", "--title", brief)
            m = re.search(r"queued job (\d+)", out)
            if not m:
                sys.exit("dispatch failed: " + out[-400:])
            jid = int(m.group(1))
            tk = ticket_of(jid)
            print("  " + (mb("reject", tk, REASON[c]) if verdict == "reject" else mb("accept", tk)).strip().splitlines()[0][:90])
    finally:
        for p in procs:
            p.send_signal(signal.SIGTERM)
        for p in procs:
            try:
                p.wait(10)
            except Exception:
                p.kill()


def reasons_in(text):
    return {c for c, r in REASON.items() if r[:60] in text}


def history_rows(db):
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    rows = []
    for j in con.execute("select j.title, j.task, j.ticket, t.result, t.operator_action, t.operator_note from job j "
                         "left join ticket t on t.id = j.ticket order by j.id"):
        brief = (j["task"] or "").split(ctxmod.MARK)[0]
        rows.append({"text": (j["title"] or "") + " " + brief, "result": j["result"] or "",
                     "reason": j["operator_note"] if j["operator_action"] == "reject" else ""})
    return rows


def keyword(rows, probe, with_reports, k=4):
    pt, pf = set(ctxmod.terms_in(probe)), set(ctxmod.paths_in(probe))
    scored = []
    for i, h in enumerate(rows):
        text = h["text"] + (" " + h["result"] if with_reports else "")
        s = len(pt & set(ctxmod.terms_in(text))) + 2 * len(pf & set(ctxmod.paths_in(text)))
        if s >= 2:
            scored.append((s, i, h))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    return "\n".join(h["reason"] for _, _, h in scored[:k] if h["reason"])


def main():
    print("Building the history on a real desk (24 jobs, 12 sent back with a reason)…")
    build_history()
    db = os.path.join(DESK, "desk.sqlite3")
    graph = ctxmod.Graph(db)
    rows = history_rows(db)
    last3 = "\n".join([h["reason"] for h in rows if h["reason"]][-3:])
    methods = {
        "graph": lambda p: graph.brief_for(p)[0],
        "keyword": lambda p: keyword(rows, p, False),
        "keyword+": lambda p: keyword(rows, p, True),
        "last-3": lambda p: last3,
    }
    probes = [("file", c, p) for c, p in BY_FILE.items()] + [("topic", c, p) for c, p in BY_TOPIC.items()] + \
             [("unrelated", None, p) for p in UNRELATED]
    res = {}
    for name, fn in methods.items():
        r = res[name] = {"file": 0, "topic": 0, "noise": 0, "attached": 0, "misses": []}
        for kind, case, p in probes:
            got = reasons_in(fn(p))
            r["attached"] += len(got)
            if case and case in got:
                r[kind] += 1
            elif case:
                r["misses"].append(f"{kind} #{case}")
            r["noise"] += len(got - {case})
    print("\nWhich earlier reason reached the new brief (12 probes per column):\n")
    print(f"  {'method':<10} {'same file':>10} {'same topic':>11} {'wrong reasons attached':>24} {'(of them to unrelated work)':>28}")
    for name in methods:
        r = res[name]
        unrel = sum(len(reasons_in(methods[name](p))) for p in UNRELATED)
        print(f"  {name:<10} {r['file']:>7}/12 {r['topic']:>8}/12 {r['noise']:>24} {unrel:>28}")
    print("\n  graph missed: " + (", ".join(res["graph"]["misses"]) or "nothing"))
    json.dump(res, open(os.path.join(DESK, "result.json"), "w"), indent=1)


if __name__ == "__main__":
    main()
