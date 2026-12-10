"""The desk's connected context: a Relate graph of how the work on this desk relates.

SQLite stays the record of what happened (messages, jobs, the flow log). This module mirrors it into a
single-file Relate store as a graph — goals, tasks, agents, files, terms, reviews — and answers the
questions a table cannot answer in one hop:

  * who touched this file before, and why was that attempt sent back?
  * which worker has a track record on what this brief is about?
  * is somebody else, right now, working on the same files?

`brief_for()` turns those answers into a short block that is appended to a task before a worker gets it,
and records which facts were handed over (GIVEN edges), so the canvas can show why an agent knew something.

Storage mode: one `.rl` file next to the SQLite database. One desk = one file: it can be copied, attached
to a bug report, or deleted to forget. Relate locks a store while a connection is open, so every call here
opens, works and closes; after each write a read-only snapshot is copied next to it for outside agents
(`relate serve --mcp stdio --database <snapshot> --read-only`).
"""
import json
import os
import re
import shutil
import sqlite3
import threading
import time

try:
    import relate
except Exception:          # the desk runs without Relate; it just has no connected context
    relate = None

MARK = "\n\n--- 协作台已经知道的 · What the desk already knows (from the context graph) ---\n"
_LOCK = threading.Lock()
SCHEMA_VERSION = 4

_STOP = set("""the a an and or of to in on for with is are was were be been it this that these those as at by from
not no do does did done can could should would will you your we our they them their i me my he she his her its
if then else when what which who how why all any some each more most other into out up down over under again
task tasks please make sure use using file files run result results new one two also only just than too very
via per etc job jobs work worker agent agents step steps output answer write read check fix add change""".split())
_PATH = re.compile(r"(?<![\w/.-])((?:~|\.{1,2})?/?(?:[\w.@+-]+/)+[\w.@+-]+\.[A-Za-z0-9]{1,8}|[\w@+-]+\.(?:py|js|ts|tsx|jsx|html|css|md|json|sql|sh|yml|yaml|toml|txt|csv|rs|go|java|swift|kt|c|h|cpp))(?![\w/])")
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_]{2,}")
_CJK = re.compile(r"[一-鿿]{2,}")


def available():
    return relate is not None


def paths_in(text, cwd=""):
    """File paths a piece of text talks about, normalised so the same file is one node however it was written."""
    out = []
    for m in _PATH.finditer(text or ""):
        p = m.group(1).strip(".,;:)('\"")
        if p.startswith(("http", "//")) or len(p) > 200:
            continue
        p = os.path.expanduser(p)
        if cwd and not os.path.isabs(p):
            p = os.path.join(cwd, p)
        p = os.path.normpath(p)
        home = os.path.expanduser("~")
        if p.startswith(home):
            p = "~" + p[len(home):]
        if p not in out:
            out.append(p)
    return out[:30]


def terms_in(text):
    """What a brief is about, as terms that can be shared between tasks: words, and pairs of CJK characters
    (Chinese has no spaces; a full-text index would see a whole sentence as one term)."""
    text = _PATH.sub(" ", text or "")
    seen, out = set(), []
    for w in _WORD.findall(text):
        w = w.lower()
        if w not in _STOP and w not in seen and len(w) < 30:
            seen.add(w)
            out.append(w)
    for run in _CJK.findall(text):
        for i in range(len(run) - 1):
            w = run[i:i + 2]
            if w not in seen:
                seen.add(w)
                out.append(w)
    return out[:60]


class Graph:
    def __init__(self, sqlite_path, store_path=None):
        self.sqlite_path = sqlite_path
        self.path = store_path or os.path.join(os.path.dirname(sqlite_path) or ".", "context.rl")
        self.snapshot = re.sub(r"\.rl$", "", self.path) + ".snapshot.rl"

    # ------------------------------------------------------------------ plumbing

    def _open(self):
        if relate is None:
            raise RuntimeError("Relate is not installed (pip install relate-db)")
        for i in range(12):                     # another call (or an outside tool) may hold the file for a moment
            try:
                return relate.connect(self.path)
            except relate.DatabaseError as e:
                if "locked" not in str(e) or i == 11:
                    raise
                time.sleep(0.05)

    def _run(self, fn, write=False):
        with _LOCK:
            conn = self._open()
            try:
                return fn(conn)
            finally:
                conn.close()
                if write:
                    try:
                        shutil.copyfile(self.path, self.snapshot + ".tmp")
                        os.replace(self.snapshot + ".tmp", self.snapshot)
                    except OSError:
                        pass

    @staticmethod
    def _rows(conn, q, p=None):
        return [dict(r) for r in conn.execute(q, p or {})]

    def query(self, cypher, params=None, limit=200):
        """Run a statement an agent wrote. Whatever it is, nothing it does is kept: it runs inside a
        transaction that is rolled back. Rows are capped."""
        def go(conn):
            conn.autocommit = False
            try:
                cur = conn.execute(cypher, params or {})
                cols = list(cur.columns or [])
                rows = []
                for r in cur:
                    if len(rows) >= limit:
                        return {"columns": cols, "rows": rows, "truncated": True}
                    rows.append({k: _plain(v) for k, v in dict(r).items()})
                return {"columns": cols, "rows": rows, "truncated": False}
            finally:
                conn.rollback()
        return self._run(go)

    # ------------------------------------------------------------------ mirror

    def sync(self):
        """Bring the graph up to date with SQLite. Cheap enough to call before every question:
        nothing is written when nothing changed since the last call."""
        src = sqlite3.connect(self.sqlite_path, timeout=10)
        src.row_factory = sqlite3.Row
        try:
            stamp = src.execute("select (select coalesce(max(id),0) from event) || ':' || (select coalesce(max(updated),0) from ticket)"
                                " || ':' || (select count(*) from goal) || ':' || (select count(*) from lease) || '/' || (select count(*) from lease where expires > strftime('%s','now'))"
                                " || ':' || (select coalesce(max(id),0) from job) || ':' || (select count(*) from job where status in ('new','taken'))").fetchone()[0]
            if src.execute("select 1 from sqlite_master where name='ctx_note'").fetchone():
                stamp += ":" + str(src.execute("select coalesce(max(id),0) from ctx_note").fetchone()[0])
            stamp = f"v{SCHEMA_VERSION}:{stamp}"

            def same(conn):
                r = self._rows(conn, "MATCH (m:Meta {id:'sync'}) RETURN m.stamp AS s")
                return bool(r) and r[0]["s"] == stamp
            if os.path.exists(self.path) and self._run(same):
                return False
            data = self._collect(src)
        finally:
            src.close()
        def write(conn):
            old = self._rows(conn, "MATCH (m:Meta {id:'sync'}) RETURN m.stamp AS s")
            if old and not str(old[0]["s"]).startswith(f"v{SCHEMA_VERSION}:"):      # the shape changed: rebuild from SQLite, which has everything
                self._write(conn, data, stamp, wipe=True)
            else:
                self._write(conn, data, stamp)
        self._run(write, write=True)
        return True

    def _collect(self, src):
        cols = {}
        has = lambda table, col: col in (cols.get(table) or cols.setdefault(table, {r[1] for r in src.execute(f"pragma table_info({table})")}))
        goals = [dict(g) for g in src.execute("select * from goal")]
        jobs = [dict(j) for j in src.execute("select * from job")]
        tickets = {t["id"]: dict(t) for t in src.execute("select * from ticket")}
        roots, redo = {}, {}
        for e in src.execute("select ref, root, type from event where root is not null order by id"):
            roots.setdefault(e["ref"], e["root"])
        leases = [dict(l) for l in src.execute("select * from lease")]
        now = time.time()
        tasks, agents, people = [], {}, set()
        by_root = {}
        for j in sorted(jobs, key=lambda j: j["id"]):
            tid = f"job-{j['id']}"
            t = tickets.get(j.get("ticket") or "") or {}
            brief = (j.get("brief") if has("job", "brief") and j.get("brief") else j.get("task")) or ""
            brief = brief.split(MARK)[0]
            root = roots.get(j.get("ticket") or "") or roots.get(tid) or tid
            verdict = t.get("operator_action") or ""
            stage = t.get("stage") or {"new": "queued", "taken": "working"}.get(j.get("status") or "", j.get("status") or "")
            if verdict == "confirm" and stage == "done":
                outcome = "accepted"
            elif verdict == "reject":
                outcome = "rejected"
            elif verdict == "stopped" or j.get("status") == "stopped":
                outcome = "stopped"
            elif stage == "failed" or j.get("status") == "error":
                outcome = "failed"
            elif stage == "review":
                outcome = "waiting for review"
            elif stage in ("queued", "working", "needs_you"):
                outcome = "in progress"
            else:
                outcome = stage or "unknown"
            arts = []
            try:
                arts = [a.get("name") if isinstance(a, dict) else str(a) for a in json.loads(t.get("artifacts") or "[]")]
            except Exception:
                pass
            arts = [a for a in arts if a and a not in ("output.txt", "steps.txt", "raw.jsonl")]
            cwd = j.get("cwd") or ""
            files = paths_in(brief, cwd)
            for p in paths_in((t.get("result") or "")[:6000], cwd):
                if p not in files:
                    files.append(p)
            took = (t.get("updated") or 0) - (j.get("taken_at") or t.get("created") or 0) if t.get("updated") else None
            row = {"id": tid, "ticket": j.get("ticket") or "", "title": j.get("title") or "", "brief": brief[:1500],
                   "scene": (j.get("scene") if has("job", "scene") else "") or "", "round": (j.get("round") if has("job", "round") else None) or 1,
                   "cwd": cwd, "ts": j.get("ts") or 0, "stage": stage, "outcome": outcome,
                   "running": outcome == "in progress", "took": round(took) if took and took > 0 else None,
                   "result": (t.get("result") or "").strip()[-400:], "error": (t.get("error") or j.get("error") or "")[:300],
                   "worker": j.get("worker") or "", "sender": j.get("sender") or "", "goal": j.get("parent"),
                   "files": files[:30], "made": arts[:12], "terms": terms_in((j.get("title") or "") + " " + brief),
                   "note": (t.get("operator_note") or "").strip()[:600], "verdict": verdict, "root": root, "prev": None,
                   "given": _given(j.get("ctx"))}
            if root in by_root and by_root[root]:
                row["prev"] = by_root[root][-1]["id"]
            by_root.setdefault(root, []).append(row)
            tasks.append(row)
            agents[row["worker"]] = "worker"
            if row["sender"]:
                people.add(row["sender"])
        # the same file is one node however it was written: a bare `server.py` becomes the one full path that ends in it
        anchored = sorted({p for t in tasks for p in t["files"] if p.startswith(("/", "~"))})
        for t in tasks:
            t["files"] = list(dict.fromkeys(_anchor(p, anchored) for p in t["files"]))
        for g in goals:
            people.add(g["owner"])
            if g.get("lead"):
                people.add(g["lead"])
        notes = []
        if src.execute("select 1 from sqlite_master where name='ctx_note'").fetchone():
            notes = [dict(n) for n in src.execute("select * from ctx_note")]
            for n in notes:
                n["files"] = json.dumps([_anchor(p, anchored) for p in json.loads(n.get("files") or "[]")], ensure_ascii=False)
        held = [{"holder": l["holder"], "path": l["path"], "why": l.get("why") or "", "until": l["expires"]}
                for l in leases if (l.get("expires") or 0) > now]
        return {"goals": goals, "tasks": tasks, "agents": agents, "people": sorted(p for p in people if p),
                "held": held, "notes": notes}

    def _write(self, conn, d, stamp, wipe=False):
        ex = conn.execute
        for label, key in (("Task", "id"), ("Goal", "id"), ("Agent", "name"), ("File", "path"), ("Term", "text"), ("Lesson", "id")):
            ex(f"CREATE CONSTRAINT {label.lower()}_{key} IF NOT EXISTS FOR (n:{label}) REQUIRE n.{key} IS UNIQUE")
        conn.autocommit = False
        try:
            if wipe:
                ex("MATCH (n) DETACH DELETE n")
            ex("UNWIND $rows AS r MERGE (a:Agent {name:r.name}) SET a.kind = r.kind",
               {"rows": [{"name": p, "kind": "member"} for p in d["people"]] +
                        [{"name": n, "kind": k} for n, k in d["agents"].items() if n]})
            ex("UNWIND $rows AS g MERGE (n:Goal {id:g.id}) SET n.title=g.title, n.brief=g.brief, n.ts=g.ts, n.stopped=g.stopped "
               "WITH n, g MATCH (o:Agent {name:g.owner}) MERGE (o)-[:ASKED_FOR]->(n)",
               {"rows": [{"id": g["id"], "title": g["title"] or "", "brief": (g.get("brief") or "")[:1500], "ts": g["ts"] or 0,
                          "stopped": bool(g.get("stopped")), "owner": g["owner"]} for g in d["goals"]]})
            ex("UNWIND $rows AS g MATCH (n:Goal {id:g.id}), (a:Agent {name:g.lead}) MERGE (n)-[:LED_BY]->(a)",
               {"rows": [{"id": g["id"], "lead": g["lead"]} for g in d["goals"] if g.get("lead")]})
            props = ("ticket", "title", "brief", "scene", "round", "cwd", "ts", "stage", "outcome", "running", "took", "result", "error")
            ex("UNWIND $rows AS r MERGE (t:Task {id:r.id}) SET t += r.p",
               {"rows": [{"id": t["id"], "p": {k: t[k] for k in props if t[k] is not None}} for t in d["tasks"]]})
            ex("UNWIND $rows AS r MATCH (t:Task {id:r.id}), (a:Agent {name:r.worker}) MERGE (t)-[:ASSIGNED_TO]->(a)",
               {"rows": [{"id": t["id"], "worker": t["worker"]} for t in d["tasks"] if t["worker"]]})
            ex("UNWIND $rows AS r MATCH (t:Task {id:r.id}), (a:Agent {name:r.sender}) MERGE (a)-[:DISPATCHED]->(t)",
               {"rows": [{"id": t["id"], "sender": t["sender"]} for t in d["tasks"] if t["sender"]]})
            ex("UNWIND $rows AS r MATCH (t:Task {id:r.id}), (g:Goal {id:r.goal}) MERGE (g)-[:SPLIT_INTO]->(t)",
               {"rows": [{"id": t["id"], "goal": t["goal"]} for t in d["tasks"] if t["goal"]]})
            ex("UNWIND $rows AS r MATCH (t:Task {id:r.id}), (p:Task {id:r.prev}) MERGE (t)-[:RETRY_OF]->(p)",
               {"rows": [{"id": t["id"], "prev": t["prev"]} for t in d["tasks"] if t["prev"]]})
            ex("UNWIND $rows AS r MATCH (t:Task {id:r.id}) UNWIND r.files AS p MERGE (f:File {path:p}) SET f.name = last(split(p, '/')) MERGE (t)-[:TOUCHED]->(f)",
               {"rows": [{"id": t["id"], "files": t["files"]} for t in d["tasks"] if t["files"]]})
            ex("UNWIND $rows AS r MATCH (t:Task {id:r.id}) UNWIND r.made AS p MERGE (f:File {path:r.id + '/' + p}) SET f.made = true MERGE (t)-[:PRODUCED]->(f)",
               {"rows": [{"id": t["id"], "made": t["made"]} for t in d["tasks"] if t["made"]]})
            ex("UNWIND $rows AS r MATCH (t:Task {id:r.id}) UNWIND r.terms AS w MERGE (k:Term {text:w}) MERGE (t)-[:MENTIONS]->(k)",
               {"rows": [{"id": t["id"], "terms": t["terms"]} for t in d["tasks"] if t["terms"]]})
            ex("UNWIND $rows AS r MATCH (t:Task {id:r.id}) UNWIND r.given AS g MATCH (o:Task {id:g.to}) MERGE (t)-[e:GIVEN]->(o) SET e.why = g.why",
               {"rows": [{"id": t["id"], "given": t["given"]} for t in d["tasks"] if t["given"]]})
            # what a reviewer said about an attempt is the thing the next attempt most needs
            lessons = []
            for t in d["tasks"]:
                if t["verdict"] == "reject" and t["note"]:
                    lessons.append({"id": f"review:{t['id']}", "kind": "sent back", "text": t["note"], "task": t["id"], "by": "", "ts": t["ts"]})
                elif t["outcome"] == "failed" and (t["error"] or t["result"]):
                    lessons.append({"id": f"failure:{t['id']}", "kind": "failed", "text": (t["error"] or t["result"])[:400], "task": t["id"], "by": "", "ts": t["ts"]})
            for n in d["notes"]:
                lessons.append({"id": f"note:{n['id']}", "kind": "note", "text": n["text"], "task": n.get("task") or "", "by": n.get("author") or "",
                                "ts": n.get("ts") or 0, "files": json.loads(n.get("files") or "[]")})
            ex("UNWIND $rows AS r MERGE (l:Lesson {id:r.id}) SET l.kind=r.kind, l.text=r.text, l.ts=r.ts", {"rows": lessons})
            ex("UNWIND $rows AS r MATCH (l:Lesson {id:r.id}), (t:Task {id:r.task}) MERGE (l)-[:ABOUT]->(t)",
               {"rows": [l for l in lessons if l["task"]]})
            ex("UNWIND $rows AS r MATCH (l:Lesson {id:r.id}), (a:Agent {name:r.by}) MERGE (a)-[:NOTED]->(l)",
               {"rows": [l for l in lessons if l["by"]]})
            ex("UNWIND $rows AS r MATCH (l:Lesson {id:r.id}) UNWIND r.files AS p MERGE (f:File {path:p}) MERGE (l)-[:ABOUT]->(f)",
               {"rows": [l for l in lessons if l.get("files")]})
            ex("UNWIND $rows AS r MATCH (l:Lesson {id:r.id}) UNWIND r.terms AS w MERGE (k:Term {text:w}) MERGE (l)-[:MENTIONS]->(k)",
               {"rows": [{"id": l["id"], "terms": terms_in(l["text"])[:20]} for l in lessons if l["kind"] == "note"]})
            # who holds which file right now: rebuilt each time, a claim that expired is simply gone
            ex("MATCH (:Agent)-[h:HOLDS]->(:File) DELETE h")
            ex("UNWIND $rows AS r MERGE (a:Agent {name:r.holder}) MERGE (f:File {path:r.path}) MERGE (a)-[h:HOLDS]->(f) SET h.why=r.why, h.until=r.until",
               {"rows": d["held"]})
            ex("UNWIND $rows AS r MATCH (t:Task {id:r.id}) UNWIND r.given AS g MATCH (o:Lesson {id:g.to}) MERGE (t)-[e:GIVEN]->(o) SET e.why = g.why",
               {"rows": [{"id": t["id"], "given": t["given"]} for t in d["tasks"] if t["given"]]})
            ex("MERGE (m:Meta {id:'sync'}) SET m.stamp=$s, m.at=$t", {"s": stamp, "t": time.time()})
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.autocommit = True

    # ------------------------------------------------------------------ questions

    RELATED = """
    // tasks connected to this brief through a file it names or a term it uses; a shared file always counts,
    // a shared term counts less the more tasks use it
    MATCH (x)<-[:TOUCHED|MENTIONS]-(t:Task)
    WHERE ((x:File AND x.path IN $files) OR (x:Term AND x.text IN $terms)) AND t.id <> $self AND NOT t.running
    WITH t, x, COUNT { (x)<-[:TOUCHED|MENTIONS]-(:Task) } AS df
    WITH t, sum(CASE WHEN x:File THEN 2.0 + 2.0 / (1 + log(toFloat(df))) ELSE 1.0 / (1 + log(toFloat(df))) END) AS score,
         [f IN collect(CASE WHEN x:File THEN x.path END) WHERE f IS NOT NULL] AS files,
         [w IN collect(CASE WHEN x:Term THEN x.text END) WHERE w IS NOT NULL] AS terms
    WHERE score >= $floor
    MATCH (t)-[:ASSIGNED_TO]->(a:Agent)
    OPTIONAL MATCH (l:Lesson)-[:ABOUT]->(t)
    OPTIONAL MATCH (g:Goal)-[:SPLIT_INTO]->(t)
    OPTIONAL MATCH (later:Task)-[:RETRY_OF]->(t)
    OPTIONAL MATCH (later)-[:ASSIGNED_TO]->(la:Agent)
    RETURN t.id AS id, t.ticket AS ticket, t.title AS title, t.outcome AS outcome, t.ts AS ts, a.name AS worker,
           score, files, terms, collect(DISTINCT l.text) AS lessons, g.id AS goal, g.title AS goal_title,
           collect(DISTINCT {id: later.id, outcome: later.outcome, worker: la.name, ts: later.ts}) AS retries
    ORDER BY score DESC, ts DESC LIMIT $k
    """

    TRACK = """
    // how each worker has done on tasks connected to this brief (same files, same terms)
    MATCH (x)<-[:TOUCHED|MENTIONS]-(t:Task)-[:ASSIGNED_TO]->(a:Agent)
    WHERE ((x:File AND x.path IN $files) OR (x:Term AND x.text IN $terms)) AND NOT t.running
    WITH a, t, sum(CASE WHEN x:File THEN 4.0 ELSE 1.0 END) AS w
    WHERE w >= $floor
    RETURN a.name AS worker, count(t) AS tasks,
           sum(CASE WHEN t.outcome = 'accepted' THEN 1 ELSE 0 END) AS accepted,
           sum(CASE WHEN t.outcome IN ['rejected', 'failed'] THEN 1 ELSE 0 END) AS bounced,
           avg(t.took) AS avg_seconds
    ORDER BY accepted DESC, bounced ASC
    """

    CLASH = """
    // work that is going on right now and names the same files, and files somebody has claimed
    MATCH (f:File) WHERE f.path IN $files
    OPTIONAL MATCH (f)<-[:TOUCHED]-(t:Task {running: true})-[:ASSIGNED_TO]->(a:Agent) WHERE t.id <> $self
    OPTIONAL MATCH (h:Agent)-[c:HOLDS]->(f)
    WITH f, t, a, h, c WHERE t IS NOT NULL OR h IS NOT NULL
    RETURN f.path AS file, t.id AS task, t.title AS title, a.name AS worker, h.name AS holder, c.why AS why
    LIMIT 10
    """

    SIBLINGS = """
    MATCH (g:Goal {id: $goal})-[:SPLIT_INTO]->(t:Task)-[:ASSIGNED_TO]->(a:Agent) WHERE t.id <> $self
    RETURN t.id AS id, t.title AS title, t.outcome AS outcome, a.name AS worker, g.title AS goal_title
    ORDER BY t.ts LIMIT 8
    """

    NOTES = """
    MATCH (l:Lesson {kind: 'note'})-[:ABOUT|MENTIONS]->(x)
    WHERE (x:File AND x.path IN $files) OR (x:Term AND x.text IN $terms)
    WITH l, sum(CASE WHEN x:File THEN 4.0 ELSE 1.0 END) AS w WHERE w >= $floor
    OPTIONAL MATCH (a:Agent)-[:NOTED]->(l)
    RETURN l.id AS id, l.text AS text, head(collect(a.name)) AS by, w, l.ts AS ts ORDER BY w DESC, ts DESC LIMIT 4
    """

    def recall(self, text, cwd="", worker="", goal=None, self_id="", k=4):
        """Everything the graph connects to a piece of work, as data."""
        self.sync()
        files, terms = paths_in(text, cwd), terms_in(text)
        raw = paths_in(text)                       # as written, before the working directory was applied
        p = {"files": files, "terms": terms, "self": self_id or "", "k": k, "floor": 2.0}

        def go(conn):
            loose = [f for f in files if not f.startswith(("/", "~"))]
            if loose:
                anchored = [r["p"] for r in conn.execute(
                    "MATCH (f:File) WHERE f.name IN $names AND (f.path STARTS WITH '/' OR f.path STARTS WITH '~') AND f.made IS NULL RETURN f.path AS p",
                    {"names": [os.path.basename(f) for f in loose]})]
                files[:] = list(dict.fromkeys(_anchor(f, anchored) for f in files))
                p["files"] = files
            out = {"files": files, "terms": terms, "worker": worker}
            out["related"] = self._rows(conn, self.RELATED, p) if (files or terms) else []
            out["track"] = self._rows(conn, self.TRACK, p) if (files or terms) else []
            out["clashes"] = self._rows(conn, self.CLASH, p) if files else []
            out["siblings"] = self._rows(conn, self.SIBLINGS, {"goal": int(goal), "self": self_id or ""}) if goal else []
            out["notes"] = self._rows(conn, self.NOTES, dict(p, files=list(dict.fromkeys(files + raw)))) if (files or terms) else []
            return out
        r = self._run(go)
        # one line per piece of work: a task that was retried shows up once, with how the retry went
        seen, rel = set(), []
        for t in r["related"]:
            if t["id"] in seen:
                continue
            seen.add(t["id"])
            t["lessons"] = [l for l in t["lessons"] if l]
            tries = sorted((x for x in t.pop("retries", []) if x and x.get("id")), key=lambda x: x.get("ts") or 0)
            if tries:
                t["retried_as"], t["retry_outcome"], t["retry_worker"] = tries[-1]["id"], tries[-1]["outcome"], tries[-1]["worker"]
            rel.append(t)
        clash, once = [], set()                    # a file with two running tasks and a holder is still one warning each
        for c in r["clashes"]:
            for key, keep in ((("task", c["file"], c.get("task")), ("task", "title", "worker")), (("hold", c["file"], c.get("holder")), ("holder", "why"))):
                if key[2] and key not in once:
                    once.add(key)
                    clash.append({"file": c["file"], **{f: c.get(f) for f in keep}})
        r["clashes"] = clash
        r["related"] = rel
        r["suggest"] = _suggest(r["track"], worker)
        return r

    def brief_for(self, text, cwd="", worker="", goal=None, self_id=""):
        """The block appended to a task, and the facts it was built from. Empty when the graph has nothing to say."""
        r = self.recall(text, cwd, worker, goal, self_id)
        lines, given = [], []
        for c in r["clashes"]:
            if c.get("task"):
                lines.append(f"⚠ {c['worker']} is working on `{c['file']}` right now ({c['task']}: {_cut(c['title'], 60)}). Do not edit it blind — check with them first.")
                given.append({"to": c["task"], "why": "same file, in progress"})
            if c.get("holder") and c["holder"] != worker:
                lines.append(f"⚠ `{c['file']}` is claimed by {c['holder']}" + (f" ({_cut(c['why'], 60)})" if c.get("why") else "") + ".")
        for t in r["related"]:
            via = ", ".join(f"`{n}`" for n in list(dict.fromkeys(os.path.basename(f) for f in t["files"]))[:3]) or "「" + "、".join(t["terms"][:4]) + "」"
            line = f"• {t['worker']} did「{_cut(t['title'], 60)}」({t['id']}) — {t['outcome']}. Connected through {via}."
            for l in t["lessons"][:2]:
                line += f"\n    ↳ sent back because: {_cut(l, 260)}"
            if t.get("retried_as"):
                line += f"\n    ↳ redone by {t['retry_worker']} as {t['retried_as']} — {t['retry_outcome']}."
            lines.append(line)
            given.append({"to": t["id"], "why": ("file " + t["files"][0]) if t["files"] else ("terms " + " ".join(t["terms"][:4]))})
        for n in r["notes"]:
            lines.append(f"• Note" + (f" from {n['by']}" if n.get("by") else "") + f": {_cut(n['text'], 260)}")
            given.append({"to": n["id"], "why": "note"})
        sib = [s for s in r["siblings"]]
        if sib:
            lines.append("Same main task「" + _cut(sib[0]["goal_title"], 50) + "」, other pieces: " +
                         "; ".join(f"{s['worker']} — {_cut(s['title'], 40)} ({s['outcome']})" for s in sib[:5]) + ".")
        if not lines:
            return "", r, []
        block = MARK + "\n".join(lines) + ("\n\nThis came from the desk's Relate graph. To follow a connection further: "
                                             "`mailbox graph \"<Cypher>\"` (read-only), or `mailbox recall <text>`.")
        return block[:3500], r, given

    def view(self, goal=None, task=None, limit=400):
        """Nodes and links for the picture on the canvas: one main task, one task's neighbourhood, or the whole desk."""
        self.sync()
        if task:
            q = ("MATCH (t:Task) WHERE t.id = $task OR t.ticket = $task "
                 "OPTIONAL MATCH (t)-[r1]-(n1) WHERE NOT n1:Term "
                 "OPTIONAL MATCH (n1)-[r2]-(n2) WHERE (n1:File OR n1:Lesson OR n1:Task) AND NOT n2:Term AND NOT n2:Meta "
                 "WITH collect(DISTINCT t) + collect(DISTINCT n1) + collect(DISTINCT n2) AS ns UNWIND ns AS n RETURN DISTINCT n LIMIT $limit")
            p = {"task": str(task), "limit": limit}
        elif goal:
            q = ("MATCH (g:Goal {id:$goal}) OPTIONAL MATCH (g)-[:SPLIT_INTO]->(t:Task) "
                 "OPTIONAL MATCH (t)-[r1]-(n1) WHERE NOT n1:Term "
                 "OPTIONAL MATCH (g)-[]-(a:Agent) "
                 "WITH collect(DISTINCT g) + collect(DISTINCT t) + collect(DISTINCT n1) + collect(DISTINCT a) AS ns UNWIND ns AS n RETURN DISTINCT n LIMIT $limit")
            p = {"goal": int(goal), "limit": limit}
        else:
            q = "MATCH (n) WHERE NOT n:Term AND NOT n:Meta RETURN n LIMIT $limit"
            p = {"limit": limit}

        def go(conn):
            nodes = {}
            for r in conn.execute(q, p):
                n = r["n"]
                if n is None:
                    continue
                nodes[_nid(n)] = _node(n)
            ids = list(nodes)
            links = []
            if ids:
                for r in conn.execute("MATCH (a)-[r]->(b) WHERE elementId(a) IN $ids AND elementId(b) IN $ids "
                                      "RETURN elementId(a) AS s, elementId(b) AS t, type(r) AS type, r.why AS why", {"ids": ids}):
                    links.append({"s": r["s"], "t": r["t"], "type": r["type"], "why": r["why"]})
            counts = {r["l"]: r["n"] for r in conn.execute("MATCH (n) WHERE NOT n:Meta RETURN labels(n)[0] AS l, count(*) AS n")}
            rels = conn.execute("MATCH ()-[r]->() RETURN count(r) AS n").single()["n"]
            return {"nodes": list(nodes.values()), "links": links, "counts": counts, "relationships": rels}
        return self._run(go)

    def given(self, task):
        """What a task was sent out knowing."""
        self.sync()
        return self._run(lambda conn: self._rows(
            conn, "MATCH (t:Task)-[g:GIVEN]->(x) WHERE t.id = $t OR t.ticket = $t "
                  "OPTIONAL MATCH (x)-[:ASSIGNED_TO]->(a:Agent) OPTIONAL MATCH (l:Lesson)-[:ABOUT]->(x) "
                  "RETURN labels(x)[0] AS kind, x.id AS id, coalesce(x.title, x.text) AS text, x.outcome AS outcome, "
                  "a.name AS worker, g.why AS why, collect(l.text) AS lessons", {"t": str(task)}))

    def stats(self):
        self.sync()

        def go(conn):
            return {"nodes": {r["l"]: r["n"] for r in conn.execute("MATCH (n) WHERE NOT n:Meta RETURN labels(n)[0] AS l, count(*) AS n")},
                    "relationships": {r["t"]: r["n"] for r in conn.execute("MATCH ()-[r]->() RETURN type(r) AS t, count(*) AS n")},
                    "store": self.path, "snapshot": self.snapshot, "relate": relate.__version__}
        return self._run(go)


def add_note(sqlite_path, author, text, task="", files=None, ticket="", root=""):
    """Something an agent or the person wants the desk to remember, tied to a task and/or files."""
    c = sqlite3.connect(sqlite_path, timeout=10)
    try:
        c.execute("create table if not exists ctx_note(id integer primary key, ts real, author text, text text, task text, files text)")
        cur = c.execute("insert into ctx_note(ts,author,text,task,files) values(?,?,?,?,?)",
                        (time.time(), author, text[:2000], task or "", json.dumps(files or [], ensure_ascii=False)))
        # the mirror looks at the flow log to know something changed
        if ticket:
            c.execute("insert into event(ts,actor,type,ref,target,text,root) values(?,?,?,?,?,?,?)",
                      (time.time(), author, "remember", ticket, "", text[:300], root or ticket))
        c.commit()
        return cur.lastrowid
    finally:
        c.close()


def _anchor(p, anchored):
    """`server.py` or `tests/e2e.py` is the full path that ends in it, when exactly one known path does."""
    if p.startswith(("/", "~")):
        return p
    hits = [a for a in anchored if a.endswith("/" + p)]
    return hits[0] if len(hits) == 1 else p


def _given(raw):
    try:
        return [g for g in (json.loads(raw or "{}").get("given") or []) if g.get("to")]
    except Exception:
        return []


def _suggest(track, asked):
    """Who the record says fits: only said when it is not who was asked, and the difference is real."""
    ok = [t for t in track if t["tasks"] >= 1]
    if not ok or not asked:
        return None
    mine = next((t for t in ok if t["worker"] == asked), None)
    best = ok[0]
    if best["worker"] == asked or best["accepted"] == 0:
        return None
    if mine is None and best["accepted"] >= 2:
        return {"worker": best["worker"], "why": f"{best['worker']} has had {best['accepted']} of {best['tasks']} related tasks accepted; {asked} has not worked on this before"}
    if mine and mine["bounced"] > mine["accepted"] and best["accepted"] > mine["accepted"]:
        return {"worker": best["worker"], "why": f"on related work {asked} was sent back {mine['bounced']} of {mine['tasks']} times; {best['worker']} had {best['accepted']} of {best['tasks']} accepted"}
    return None


def _cut(s, n):
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[:n - 1] + "…"


def _nid(n):
    return getattr(n, "element_id", None) or f"n{getattr(n, 'id', id(n))}"


def _plain(v):
    if relate is not None and isinstance(v, getattr(relate, "Node", ())):
        return _node(v)
    if relate is not None and isinstance(v, getattr(relate, "Relationship", ())):
        return {"type": getattr(v, "type", ""), "properties": {k: _plain(x) for k, x in dict(getattr(v, "properties", {}) or {}).items()}}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    if isinstance(v, (str, int, float, bool)) or v is None:
        return v
    return str(v)


def _node(n):
    props = dict(getattr(n, "properties", None) or {})
    labels = list(getattr(n, "labels", []) or [])
    label = labels[0] if labels else ""
    name = props.get("title") or props.get("name") or props.get("path") or props.get("text") or str(props.get("id", ""))
    return {"id": _nid(n), "label": label, "name": _cut(str(name), 80), "key": props.get("id", props.get("name", props.get("path"))),
            "props": {k: (_cut(v, 300) if isinstance(v, str) else v) for k, v in props.items() if k not in ("brief", "result")}}
