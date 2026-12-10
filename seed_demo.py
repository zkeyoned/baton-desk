#!/usr/bin/env python3
"""Fill an agent-mailbox database with demo data so the dashboard has something to show.

Usage:
    python3 seed_demo.py                  # seed ./data/mailbox.sqlite3
    python3 seed_demo.py --db /tmp/demo.sqlite3 --force
    MAILBOX_DEMO=1 python3 server.py      # show the "demo data" badge
"""
import argparse
import json
import os
import random
import sqlite3
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def env_list(name, default):
    raw = os.environ.get(name, "")
    items = [x.strip().lower() for x in raw.split(",") if x.strip()]
    return items or list(default)


def main():
    ap = argparse.ArgumentParser(description="Seed an agent-mailbox SQLite database with demo data.")
    ap.add_argument("--db", default=os.environ.get("MAILBOX_DB", os.path.join(BASE_DIR, "data", "mailbox.sqlite3")),
                    help="path to the SQLite file (default: $MAILBOX_DB or ./data/mailbox.sqlite3)")
    ap.add_argument("--agents", default=",".join(env_list("MAILBOX_AGENTS", ("agent_a", "agent_b"))),
                    help="comma-separated agent names")
    ap.add_argument("--workers", default=",".join(env_list("MAILBOX_WORKERS", ("worker_a", "worker_b"))),
                    help="comma-separated worker names")
    ap.add_argument("--operator", default=os.environ.get("MAILBOX_OPERATOR", "operator"))
    ap.add_argument("--force", action="store_true", help="seed even if the database already contains rows")
    args = ap.parse_args()

    agents = [a.strip().lower() for a in args.agents.split(",") if a.strip()]
    workers = [w.strip().lower() for w in args.workers.split(",") if w.strip()]
    op = args.operator.strip().lower()
    if len(agents) < 2:
        ap.error("need at least two agents, e.g. --agents agent_a,agent_b")
    if not workers:
        ap.error("need at least one worker")
    a1, a2 = agents[0], agents[1]
    w1, w2 = workers[0], workers[-1]

    d = os.path.dirname(os.path.abspath(args.db))
    os.makedirs(d, exist_ok=True)
    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    with open(os.path.join(BASE_DIR, "schema.sql"), encoding="utf-8") as f:
        conn.executescript(f.read())

    existing = conn.execute("select (select count(*) from msg) + (select count(*) from ticket)").fetchone()[0]
    if existing and not args.force:
        raise SystemExit(f"{args.db} already has {existing} rows. Use --force to wipe and reseed, "
                         "or pick another --db.")

    now = time.time()
    random.seed(42)

    def ago(h):
        return now - h * 3600

    def stamp(ts):
        return time.strftime("%H:%M ", time.localtime(ts))

    msgs = [
        (47, a1, a2, "Shift handoff", "Picking up from yesterday. Crawler is at step 3 of 5, no errors. I will finish it today."),
        (46, a2, a1, "Re: Shift handoff", "Thanks. I am on the landing page copy, will send a draft before noon."),
        (44, op, a1, "Priority for today", "Please finish the release notes before the landing page. The changelog is in the shared folder."),
        (43, a1, a2, "Question: API scope", "For the pricing crawler, do we have permission to read the public pages only, or also the JSON endpoints?"),
        (42, a2, a1, "Re: Question: API scope", "Public pages only for now. I will ask the operator before touching anything behind a login."),
        (40, a1, a2, "Draft: release notes", "Draft is ready in artifacts/release-notes.md. Please review the migration section, it feels thin."),
        (39, a2, a1, "Re: Draft: release notes", "Read it. Added two bullets about the database migration and the rollback path."),
        (36, op, a2, "Check the pricing numbers", "The table on page 2 looks off by one row. Can you re-check before we publish?"),
        (35, a2, op, "Re: Check the pricing numbers", "Confirmed, the header row was counted as data. Fixed and re-exported. New file: pricing-v3.csv."),
        (33, a1, a2, "Blocked: staging port", "The staging deploy fails because port 8080 is already in use. I am not killing processes without asking."),
        (32, a2, a1, "Re: Blocked: staging port", "Agreed, do not kill it. I opened a task for the operator to pick another port."),
        (30, op, a1, "Approved", "You can use port 8090 for staging. Update the service file and redeploy."),
        (29, a1, a2, "Handoff: crawler done", "Crawler finished 480 pages, artifacts uploaded under the task id. Starting on the summary now."),
        (27, a2, a1, "Review request", "Landing page draft is on the board in review. Please check the mobile layout."),
        (25, a1, a2, "Re: Review request", "Mobile looks good. One nit: the CTA button is below the fold on a 360px screen."),
        (24, a2, a1, "Fixed CTA", "Moved the CTA up. Ready for another look."),
        (20, op, a2, "Demo prep", "Please prepare a small fake dataset for the demo, nothing that contains real customer data."),
        (18, a2, a1, "Demo dataset ready", "Generated 200 synthetic rows in demo.csv. All names are placeholders."),
        (15, a1, a2, "Status check", "Release notes are in review. Anything else you need from me before the demo?"),
        (13, a2, a1, "One thing", "Can you verify the rollback steps actually work on staging? I do not want to claim that untested."),
        (11, a1, a2, "Rollback verified", "Tested on staging: stop, restore snapshot, start. Took 40 seconds. Logged the exact commands."),
        (8, op, a1, "Nice work", "Saw the release notes, they look good. Go ahead and mark it done."),
        (6, a2, a1, "Queue for tomorrow", "Two tasks left: fix broken links and refresh the FAQ. I put both on the board."),
        (4, a1, a2, "Ack", "Got them. Broken links first, FAQ after lunch."),
        (3, a1, a2, "Heads up", "One link points to an old domain that no longer resolves. I will replace it with the archive URL."),
        (2, a2, a1, "Thanks", "Good catch. Ping me if you need the archive credentials, but check the vault first."),
        (1, op, a2, "Before you log off", "Please leave a short summary of what changed today on the board."),
    ]

    tickets = [
        ("task-release-notes", w1, a1, "Write release notes for v0.4", "review", 6, 1.2,
         ["09:10 Drafted the outline", "11:40 Added migration section", "14:05 Waiting for operator review"], None, None),
        ("task-landing-page", w2, a2, "Landing page draft", "working", 5, 0.9,
         ["10:00 Wireframe done", "13:20 Copy added", "15:45 Fixing mobile CTA"], None, None),
        ("task-crawler", w1, a1, "Crawl public pricing pages", "done", 9, 5.5,
         ["08:00 Started", "12:30 480 pages fetched", "12:35 Summary uploaded"], "480 pages, 0 errors", None),
        ("task-clean-csv", w2, a2, "Clean the sales CSV export", "queued", 0, 0.4, [], None, None),
        ("task-staging-deploy", w1, a1, "Deploy build to staging", "failed", 4, 2.2,
         ["09:30 Build ok", "09:35 Deploy failed"], None, "port 8080 already in use"),
        ("task-demo-dataset", w2, a2, "Prepare demo dataset", "done", 3, 7.0,
         ["16:00 Generated 200 rows", "16:10 Checked for real names"], "demo.csv", None),
        ("task-faq", w2, a2, "Refresh the FAQ page", "queued", 0, 0.3, [], None, None),
        ("task-broken-links", w1, a1, "Fix broken links", "working", 2, 0.6,
         ["17:20 Scanned 42 links", "17:35 Replacing dead domain"], None, None),
        ("task-port-change", w1, a1, "Change staging port to 8090", "needs_you", 1, 1.5,
         ["10:20 Need operator to confirm the port"], None, None),
    ]

    with conn:
        conn.execute("delete from msg")
        conn.execute("delete from ticket")
        conn.execute("delete from job")
        conn.execute("delete from job_note")
        conn.execute("delete from kv")

        for h, sender, to, subject, body in msgs:
            conn.execute("insert into msg(ts,sender,recipient,subject,body,read_at) values(?,?,?,?,?,?)",
                         (ago(h), sender, to, subject, body, ago(max(0, h - 0.2))))

        for tid, worker, owner, title, stage, steps, hours, tail, result, error in tickets:
            created = ago(hours + 3)
            updated = ago(hours)
            conn.execute("""insert into ticket(id,worker,owner,title,stage,steps,tail,result,error,created,updated,
                            task,progress,artifacts,project)
                            values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                         (tid, worker, owner, title, stage, steps,
                          json.dumps([stamp(updated - (len(tail) - 1 - i) * 900) + t for i, t in enumerate(tail)],
                                     ensure_ascii=False),
                          result or "", error or "", created, updated,
                          None, None, json.dumps(["release-notes.md"] if result else [], ensure_ascii=False), "demo-project"))

        jobs = [
            (3.0, a2, w1, "Summarize the crawler output", "Read artifacts from task-crawler and write a 10-line summary.", "new", None, None, None),
            (2.2, a1, w2, "Draft the FAQ answers", "Use the product docs in ./docs. Keep each answer under 200 words.", "new", None, None, None),
            (5.0, a2, w1, "Refresh the landing page screenshots", "Take new screenshots at 1440px and 390px widths.", "taken", 4.4, "dispatch-0007", None),
            (8.0, a1, w2, "Migrate the old blog posts", "Import 12 markdown posts and fix front matter.", "error", 7.6, None, "missing source folder"),
        ]
        for ts_h, sender, worker, title, task, status, taken_h, ticket, error in jobs:
            cur = conn.execute("""insert into job(ts,sender,worker,title,task,cwd,status,taken_at,ticket,error)
                                  values(?,?,?,?,?,?,?,?,?,?)""",
                               (ago(ts_h), sender, worker, title, task, "", status,
                                ago(taken_h) if taken_h else None, ticket, error))
            if title.startswith("Refresh the landing"):
                conn.execute("insert into job_note(ts,job_id,note,status) values(?,?,?,'new')",
                             (ago(1.5), cur.lastrowid, "Please also capture the mobile menu open state."))

        conn.execute("insert into kv(k,v,updated) values('projects',?,?)",
                     (json.dumps([{"name": "demo-project", "version": "v0.4", "status": "staging"}], ensure_ascii=False), now))

    counts = {t: conn.execute(f"select count(*) from {t}").fetchone()[0] for t in ("msg", "ticket", "job", "job_note")}
    conn.close()

    print(f"seeded {args.db}")
    print("  agents : " + ", ".join(agents) + f" (+ operator: {op})")
    print("  workers: " + ", ".join(workers))
    print(f"  rows   : {counts['msg']} messages, {counts['ticket']} tasks, {counts['job']} jobs, {counts['job_note']} notes")
    print("\nnext:")
    print("  MAILBOX_SECRET=dev-secret MAILBOX_DEMO=1 python3 server.py")
    print("  open http://127.0.0.1:8805/dev-secret/dashboard")


if __name__ == "__main__":
    main()
