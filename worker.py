#!/usr/bin/env python3
"""worker.py — turns a queued job into a finished one. Standard library only.

    python3 worker.py worker_a

Loop: claim the oldest job addressed to this worker → run the configured command with the task
on stdin → keep the ticket's progress line fresh while it runs → put the output on the ticket as
`review` (or `failed`) → mail the result to whoever dispatched it.

What command a worker runs is configured in workers.json (see workers.example.json):

    {"worker_a": {"cmd": ["claude", "-p"], "timeout": 1800},
     "worker_b": {"cmd": ["python3", "examples/echo_worker.py"], "timeout": 60}}

Anything that takes a prompt and prints its answer works: a coding-agent CLI in print mode, a script
that calls a model API, a shell pipeline. The task is given three ways — on stdin, as ./TASK.md, and
through the placeholders "{task}" / "{task_file}" in cmd, e.g. ["some-agent", "-p", "{task}"].
The worker has no memory between jobs — that is why the dispatching agent must write a
self-contained task.

Environment (same .env as the server and the CLI):
  MAILBOX_URL          http://127.0.0.1:8805/<SECRET>
  MAILBOX_WORK_ROOTS   colon-separated directories a job is allowed to name as its cwd.
                       Empty (default): every job runs in its own fresh ./work/<ticket>/ directory.
  MAILBOX_WORK_DIR     where those fresh directories are created (default ./work)
  MAILBOX_POLL         seconds between polls when idle (default 5)
"""
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)


def load_cli():
    """Reuse the CLI's config loading and HTTP helper (the file has no .py suffix)."""
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("mailbox_cli", os.path.join(HERE, "mailbox"))
    spec = importlib.util.spec_from_loader("mailbox_cli", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


cli = load_cli()
URL, _ = cli.load_env()
POLL = float(os.environ.get("MAILBOX_POLL", "5"))
ROOTS = [os.path.realpath(os.path.expanduser(p)) for p in os.environ.get("MAILBOX_WORK_ROOTS", "").split(":") if p]
stopping = False


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def stamp(text):
    return time.strftime("%H:%M ") + text


def pick_cwd(job):
    """A job may ask for a directory, but only inside MAILBOX_WORK_ROOTS. Otherwise it gets a fresh one."""
    want = (job.get("cwd") or "").strip()
    if want:
        real = os.path.realpath(os.path.expanduser(want))
        if os.path.isdir(real) and any(real == r or real.startswith(r + os.sep) for r in ROOTS):
            return real, None
        note = f"asked for cwd {want!r}, which is not inside MAILBOX_WORK_ROOTS — ran in a fresh directory instead"
    else:
        note = None
    d = os.path.join(os.environ.get("MAILBOX_WORK_DIR") or os.path.join(HERE, "work"), job["ticket"])
    os.makedirs(d, exist_ok=True)
    return d, note


class Ticket:
    def __init__(self, job, worker):
        self.job, self.worker = job, worker
        self.id = job["ticket"]
        self.tail = [stamp(f"picked up by {worker}")]
        self.created = job.get("taken_at") or time.time()

    def push(self, stage, note=None, result="", error="", artifacts=None, progress=None):
        if note:
            self.tail.append(stamp(note))
        body = {"id": self.id, "worker": self.worker, "owner": self.job["sender"], "title": self.job["title"],
                "stage": stage, "steps": len(self.tail), "tail": self.tail[-8:], "result": result, "error": error,
                "created": self.created, "updated": time.time()}
        if artifacts is not None:
            body["artifacts"] = artifacts
        if progress is not None:
            body["progress"] = progress
        try:
            cli.call(URL, "/api/tickets", [body])
        except Exception as e:
            log("could not update ticket:", e)


BEAT = float(os.environ.get("MAILBOX_BEAT", "3"))


# ---------------------------------------------------------------------------------------------
# Structured output. Agents that print one JSON object per line (Claude Code / CodeBuddy
# `--output-format stream-json`, Codex `exec --json`, Kimi Code `--output-format stream-json`)
# tell us exactly what they do: each tool call becomes a real step (what the agent mutters to itself in
# between is NOT a step — one long review used to show up as 92 "steps" of thinking aloud), the session id lets a
# mid-run note continue the same conversation, and the final answer is separated from the noise.
# Plain-text agents keep working as before (last printed line = progress).
# ---------------------------------------------------------------------------------------------
def _short(x, n=140):
    x = " ".join(str(x or "").split())
    return x if len(x) <= n else x[:n - 1] + "…"


_VERB = {"bash": "运行", "shell": "运行", "powershell": "运行", "read": "看", "readfile": "看", "write": "写",
         "writefile": "写", "edit": "改", "multiedit": "改", "strreplacefile": "改", "glob": "找文件", "grep": "搜",
         "webfetch": "查网页", "fetchurl": "查网页", "websearch": "上网搜", "searchweb": "上网搜", "agent": "派子任务",
         "task": "派子任务"}
_QUIET = {"todowrite", "taskcreate", "taskupdate", "tasklist", "taskget", "settodolist", "think", "enterplanmode", "exitplanmode"}


def tool_step(name, args):
    n = (name or "").lower().replace("_", "")
    if n in _QUIET:
        return None
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            args = {"_": args}
    if not isinstance(args, dict):
        args = {}
    arg = next((args[k] for k in ("command", "cmd", "file_path", "path", "pattern", "url", "query", "description", "_") if args.get(k)), "")
    if isinstance(arg, list):
        arg = " ".join(map(str, arg))
    if n in ("read", "readfile", "write", "writefile", "edit", "multiedit", "strreplacefile") and arg:
        arg = os.path.basename(str(arg))
    return _short(f"{_VERB.get(n, '用 ' + str(name))} {arg}".strip())


class Stream:
    """Reads an agent's structured output one line at a time."""

    def __init__(self):
        self.session = None
        self.final = ""
        self.error = ""
        self.structured = False
        self.usage = {}                    # {"in", "out", "cached"} tokens, summed over every run of the job
        self.model = ""

    def _count(self, u, i="input_tokens", o="output_tokens", c=("cache_read_input_tokens", "cached_input_tokens")):
        if isinstance(u, dict):
            for k, v in (("in", u.get(i)), ("out", u.get(o)), ("cached", next((u.get(x) for x in c if u.get(x)), 0))):
                self.usage[k] = self.usage.get(k, 0) + int(v or 0)

    def feed(self, line):
        line = line.strip()
        if not line.startswith("{"):
            return []
        try:
            d = json.loads(line)
        except Exception:
            return []
        if not isinstance(d, dict):
            return []
        self.structured = True
        steps, t, role = [], d.get("type"), d.get("role")
        add = lambda x: x and steps.append(x)
        # a wrapper script around an agent that has no structured output of its own (Trae through Feishu):
        # each thing the agent says while working is a step, the last line is everything it answered
        if t == "xzt.say":
            add(_short(" ".join(str(d.get("text", "")).split())))
            return steps
        if t == "xzt.final":
            self.final = str(d.get("text", ""))
            return steps
        # Claude Code / CodeBuddy
        if d.get("session_id") and not role:
            self.session = d["session_id"]
        if t == "system" and d.get("subtype") == "init" and d.get("model"):
            self.model = d["model"]
        if t == "assistant" and isinstance(d.get("message"), dict):
            for x in d["message"].get("content") or []:
                if x.get("type") == "tool_use":
                    add(tool_step(x.get("name"), x.get("input")))
                elif x.get("type") == "text" and (x.get("text") or "").strip():
                    self.final = x["text"]
        elif t == "result":
            self.final = d.get("result") or self.final
            self._count(d.get("usage"))
            if isinstance(d.get("modelUsage"), dict) and d["modelUsage"]:
                self.model = ", ".join(d["modelUsage"])
            if d.get("is_error") or d.get("subtype", "success") != "success":
                self.error = _short(d.get("result") or d.get("subtype"), 240)
        # Codex exec --json
        elif t == "thread.started":
            self.session = d.get("thread_id") or self.session
        elif t in ("item.started", "item.completed"):
            it = d.get("item") or {}
            k = it.get("type") or it.get("item_type")
            if t == "item.started" and k == "command_execution":
                add(_short("运行 " + str(it.get("command", ""))))
            elif t == "item.completed":
                if k == "agent_message" and it.get("text"):
                    self.final = it["text"]
                elif k == "file_change":
                    add(_short("改 " + ", ".join(os.path.basename(c.get("path", "")) for c in it.get("changes") or [])))
                elif k == "mcp_tool_call":
                    add(_short(f"用 {it.get('server', '')}.{it.get('tool', '')}"))
                elif k == "web_search":
                    add(_short("上网搜 " + str(it.get("query", ""))))
        elif t == "turn.completed":
            self._count(d.get("usage"))
        elif t in ("turn.failed", "error"):
            e = d.get("error")
            self.error = _short(e.get("message") if isinstance(e, dict) else (e or d.get("message")), 240)
        # Kimi Code
        if role == "assistant":
            for tc in d.get("tool_calls") or []:
                f = tc.get("function") or {}
                add(tool_step(f.get("name"), f.get("arguments")))
            c = d.get("content")
            if isinstance(c, list):
                c = "".join(x.get("text", "") for x in c if isinstance(x, dict))
            if isinstance(c, str) and c.strip():
                self.final = c
        elif role == "meta":
            if d.get("type") == "session.resume_hint":
                self.session = d.get("session_id") or self.session
            elif d.get("type") == "turn.step.retrying":
                add(_short(f"连接出错，重试第 {d.get('next_attempt')} 次（{d.get('error_message', '')}）"))
        return steps


def fill(cmd, **kw):
    out = []
    for a in cmd:
        for k, v in kw.items():
            a = a.replace("{" + k + "}", v)
        out.append(a)
    return out


NOTE_PROMPT = ("The person who assigned this task just added this, while you were working:\n\n{note}\n\n"
               "Take it into account and carry on with the same task from where you stopped. "
               "Your last message must again be the full final answer for the whole task.")


def pending_notes(job_id):
    try:
        return [n for n in cli.call(URL, "/api/job_notes").get("notes", []) if n["job_id"] == job_id]
    except Exception:
        return []


def called_off(job_id):
    try:
        return bool(cli.call(URL, f"/api/job_stopped?id={job_id}").get("stopped"))
    except Exception:
        return False


def note_sent(nid, error=""):
    try:
        cli.call(URL, "/api/job_note_sent", {"id": nid, "error": error})
    except Exception:
        pass


# ---------------------------------------------------------------------------------------------
# git worktree. A job pointed at a folder inside a git repository never edits that checkout:
# it gets its own copy on branch xzt/<ticket>. Afterwards the change is committed on that
# branch and the board shows the diff with "merge" / "drop" buttons (server: /api/git).
# ---------------------------------------------------------------------------------------------
def git(cwd, *args, check=False):
    r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, errors="replace")
    if check and r.returncode:
        raise RuntimeError((r.stderr or r.stdout).strip()[:300])
    return r.stdout.strip() if r.returncode == 0 else ""


def open_worktree(cwd, ticket):
    """Returns (run_dir, info) or (cwd, None) when cwd is not in a usable repository."""
    top = git(cwd, "rev-parse", "--show-toplevel")
    if not top or any(os.path.realpath(top) == r for r in ROOTS) or not git(top, "rev-parse", "--verify", "HEAD"):
        return cwd, None          # not a repo, a repo with no commits, or a whole work root (e.g. ~/Desktop) — no copy
    base = git(top, "rev-parse", "HEAD")
    branch = f"xzt/{ticket}"
    wt = os.path.join(os.environ.get("MAILBOX_WORK_DIR") or os.path.join(HERE, "work"), ticket + "-wt")
    git(top, "worktree", "add", "-q", "-b", branch, wt, base, check=True)
    rel = os.path.relpath(os.path.realpath(cwd), os.path.realpath(top))
    run = os.path.join(wt, rel) if rel != "." else wt
    os.makedirs(run, exist_ok=True)
    dirty = bool(git(top, "status", "--porcelain", "--untracked-files=no"))
    return run, {"repo": top, "branch": branch, "base": base, "worktree": wt, "dirty": dirty, "state": "running",
                 "head": git(top, "rev-parse", "--abbrev-ref", "HEAD")}


def close_worktree(info, title, worker):
    """Commit whatever the agent left, describe the change, drop the copy if nothing changed."""
    wt = info["worktree"]
    git(wt, "add", "-A")
    if git(wt, "status", "--porcelain"):
        env = dict(os.environ, GIT_AUTHOR_NAME=worker, GIT_AUTHOR_EMAIL=f"{worker}@xiezuotai.local",
                   GIT_COMMITTER_NAME=worker, GIT_COMMITTER_EMAIL=f"{worker}@xiezuotai.local")
        subprocess.run(["git", "-C", wt, "commit", "-q", "-m", f"{title}\n\n协作台 {os.path.basename(wt)[:-3]} · {worker}"],
                       env=env, capture_output=True)
    files = [l for l in git(wt, "diff", "--name-only", f"{info['base']}..HEAD").splitlines() if l]
    info["files"] = files[:200]
    info["stat"] = git(wt, "diff", "--shortstat", f"{info['base']}..HEAD")
    info["patch"] = git(wt, "diff", f"{info['base']}..HEAD")[:400000]
    if not files:
        git(info["repo"], "worktree", "remove", "--force", wt)
        git(info["repo"], "branch", "-D", info["branch"])
        info["state"] = "nochange"
    else:
        info["state"] = "open"
    return info


# What a job made. A worker's answer is text; the thing it was asked for is often a file — a picture, a PDF, a
# report. Two places to look: new files in the fresh folder it ran in, and files its answer names by full path
# (an agent that works in its own app, or in a folder you pointed it at, says where it saved things).
DELIVER = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".pdf", ".mp4", ".mov", ".webm", ".mp3", ".wav", ".m4a",
           ".md", ".csv", ".html", ".txt", ".json", ".docx", ".xlsx", ".pptx", ".zip"}
DELIVER_MAX, DELIVER_N = 60 * 1024 * 1024, 12
PLUMBING = {"TASK.md", "output.txt", "steps.txt", "raw.jsonl", "changes.diff"}


def deliverables(cwd, fresh, output, started):
    found, seen = [], set()

    def add(p):
        try:
            rp = os.path.realpath(p)
            if rp in seen or not os.path.isfile(rp) or os.path.basename(rp) in PLUMBING:
                return
            if os.path.splitext(rp)[1].lower() not in DELIVER or not 0 < os.path.getsize(rp) <= DELIVER_MAX:
                return
            if os.path.getmtime(rp) < started - 2:          # it was already there: not something this job made
                return
            seen.add(rp)
            found.append(rp)
        except OSError:
            pass
    if fresh:
        for base, dirs, files in os.walk(cwd):
            dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("node_modules", "__pycache__", "venv")]
            if base[len(cwd):].count(os.sep) >= 2:
                dirs[:] = []
            for f in sorted(files):
                if not f.startswith("."):
                    add(os.path.join(base, f))
    home = os.path.realpath(cwd)
    for m in re.finditer(r"(?:~|/Users|/home|/tmp|/private|/var)/[^\s`\"'<>()（）【】，。；：]+\.[A-Za-z0-9]{1,5}", output or ""):
        rp = os.path.realpath(os.path.expanduser(m.group(0)))
        if any(rp == r or rp.startswith(r + os.sep) for r in ROOTS + [home]):
            add(rp)
    return found[:DELIVER_N]


def run_job(job, worker, conf):
    t = Ticket(job, worker)
    cwd, cwd_note = pick_cwd(job)
    timeout = float(conf.get("timeout", 900))
    log(f"job {job['id']} → ticket {t.id}: {job['title']}")
    gitinfo = None
    if job.get("cwd") and not cwd_note and conf.get("worktree", True):
        try:
            cwd, gitinfo = open_worktree(cwd, t.id)
        except Exception as e:
            t.push("failed", f"could not make a git worktree: {e}", error=str(e))
            report(job, t, "failed", "", f"Could not make a separate git worktree for this repository: {e}", [], cwd_note)
            return
    where = (f"开了一份独立副本（分支 {gitinfo['branch']}），在里面改，不碰你的原文件夹"
             + ("；注意：原文件夹里还有没提交的改动，副本里没有" if gitinfo["dirty"] else "")) if gitinfo \
        else f"running in {os.path.basename(cwd)}" + (" (requested cwd refused)" if cwd_note else "")
    t.push("working", where, progress={"git": {k: v for k, v in gitinfo.items() if k != "patch"}} if gitinfo else None)
    env = dict(os.environ, MAILBOX_JOB_ID=str(job["id"]), MAILBOX_TICKET=t.id, MAILBOX_SENDER=job["sender"],
               MAILBOX_ME=worker, MAILBOX_URL=URL)
    started, lines, last_line = time.time(), [], [""]
    task_file = os.path.join(cwd, "TASK.md")
    try:
        if not gitinfo:                    # never drop a TASK.md into somebody's repository
            with open(task_file, "w", encoding="utf-8") as f:
                f.write(job["task"])
    except OSError:
        pass
    st = Stream()
    steps = []                             # real steps from structured output, shown as the progress line

    def launch(cmd, stdin_text):
        p = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True)

        def reader():
            for line in p.stdout:
                lines.append(line)
                got = st.feed(line)
                if got:
                    steps.extend(got)
                elif line.strip() and not st.structured:
                    last_line[0] = line.strip()[:160]
        th = threading.Thread(target=reader, daemon=True)
        th.start()
        try:
            p.stdin.write(stdin_text)
            p.stdin.close()
        except BrokenPipeError:
            pass
        return p, th

    try:
        proc, th = launch(fill(conf["cmd"], task_file=task_file, task=job["task"]), job["task"])
    except Exception as e:
        t.push("failed", f"could not start: {e}", error=str(e))
        report(job, t, "failed", "", f"The worker command could not be started: {e}", [], cwd_note)
        return

    missed, shown, beat, status, sent_steps, last_note_check = [], "", time.time(), None, 0, 0
    resume = conf.get("resume")

    def take_notes(finished):
        """Notes the dispatcher added while the job runs. With a resumable agent the run stops and the same
        session continues with the note; otherwise the note is reported as not applied."""
        nonlocal proc, th
        ns = pending_notes(job["id"])
        if not ns:
            return False
        if not (resume and st.session):
            if resume and not finished:
                return False               # session id not known yet — keep the note for a moment
            for n in ns:
                note_sent(n["id"], "this worker cannot take notes mid-run; quoted in the result mail")
                missed.append(n["note"])
            return False
        note = "\n\n".join(n["note"] for n in ns)
        if not finished:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except Exception:
                proc.terminate()
            try:
                proc.wait(timeout=20)
            except Exception:
                pass
        th.join(timeout=5)
        for n in ns:
            note_sent(n["id"])
        t.push("working", "收到插话，停下来接着同一个会话做：" + _short(note, 100))
        try:
            proc, th = launch(fill(resume, session=st.session, task=NOTE_PROMPT.format(note=note), task_file=task_file), "")
        except Exception as e:
            missed.append(note)
            t.push("working", f"插话没接上：{e}")
            return False
        return True

    while True:
        code = proc.poll()
        if code is not None:
            th.join(timeout=5)
            if code == 0 and take_notes(True):
                continue
            status = "review" if code == 0 and not st.error else "failed"
            reason = "" if status == "review" else (st.error or f"exit code {code}")
            break
        if time.time() - started > timeout or stopping:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except Exception:
                proc.terminate()
            status = "failed"
            reason = "worker was stopped" if stopping else f"timed out after {int(timeout)}s"
            break
        if time.time() - last_note_check > 3:
            last_note_check = time.time()
            if called_off(job["id"]):       # whoever handed it out changed their mind
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except Exception:
                    proc.terminate()
                status, reason = "stopped", "called off"
                break
            if take_notes(False):
                continue
        # Progress: structured steps are pushed one by one; plain output shows its last line.
        # A silent task still checks in every 15s, so the board can tell "quiet but alive" from "stuck".
        idle = time.time() - beat
        if sent_steps < len(steps) and idle > 1:
            for x in steps[sent_steps:len(steps)][-5:]:
                t.tail.append(stamp(x))
            sent_steps = len(steps)
            beat = time.time()
            t.push("working")
        elif (last_line[0] != shown and idle > BEAT) or idle > 15:
            beat = time.time()
            if last_line[0] != shown:
                shown = last_line[0]
                t.push("working", shown)
            else:
                t.push("working")
        time.sleep(0.5)
    th.join(timeout=5)
    take_notes(True) if status not in ("review", "stopped") else None
    try:                                   # a finished (or dead) job must not keep files locked
        cli.call(URL, "/api/release", {"me": worker})
    except Exception:
        pass
    if status == "stopped":                # the board already shows it as stopped; nothing to hand back, nobody to mail
        try:
            proc.wait(timeout=10)
        except Exception:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                pass
        if gitinfo:
            try:
                close_worktree(gitinfo, job["title"], worker)
            except Exception:
                pass
        log(f"job {job['id']} was called off after {int(time.time() - started)}s")
        return
    raw = "".join(lines).strip()
    output = st.final.strip() if st.structured and st.final.strip() else raw
    took = int(time.time() - started)
    arts = []

    def upload(name, data):
        try:
            req = urllib.request.Request(URL + f"/api/upload?tid={t.id}&name={name}", data=data.encode() or b"(empty)", method="POST")
            urllib.request.urlopen(req, timeout=20).read()
            arts.append({"name": name, "path": f"files/{t.id}/{name}"})
        except Exception as e:
            log("upload failed:", e)
    upload("output.txt", output or "(no output)")
    used = set(PLUMBING)
    for path in deliverables(cwd, not gitinfo and (not job.get("cwd") or bool(cwd_note)), output, started):
        base, ext = os.path.splitext(os.path.basename(path))
        safe = lambda b: re.sub(r"^[^0-9A-Za-z\u4e00-\u9fff]", "f", re.sub(r"[^0-9A-Za-z\u4e00-\u9fff._ -]", "_", b)[:80] or "file") + ext.lower()
        name = safe(base)
        while name in used:
            base += "_2"
            name = safe(base)
        try:
            with open(path, "rb") as f:
                req = urllib.request.Request(URL + f"/api/upload?tid={t.id}&name={urllib.parse.quote(name)}", data=f.read(), method="POST")
            if json.loads(urllib.request.urlopen(req, timeout=120).read()).get("ok"):
                used.add(name)
                arts.append({"name": name, "path": f"files/{t.id}/{name}", "size": os.path.getsize(path), "made": True})
        except Exception as e:
            log("could not keep", path, e)
    if st.structured:
        upload("steps.txt", "\n".join(steps) or "(no steps)")
        upload("raw.jsonl", raw)
    progress = None
    if gitinfo:
        try:
            gitinfo = close_worktree(gitinfo, job["title"], worker)
            if gitinfo.get("patch"):
                upload("changes.diff", gitinfo["patch"])
        except Exception as e:
            gitinfo["state"], gitinfo["error"] = "error", str(e)[:300]
        progress = {"git": {k: v for k, v in gitinfo.items() if k != "patch"}}
    if st.structured:
        progress = dict(progress or {}, usage=st.usage or None, model=st.model or None, took=took, steps=len(steps))
    else:
        progress = dict(progress or {}, took=took)
    if status != "review" and not st.error:  # "exit code 1" says nothing: name the line that explains it (quota, login, crash)
        why = next((l.strip() for l in reversed(raw.splitlines())
                    if re.search(r"error|failed|limit|denied|unauthori|not logged|quota|429|traceback|exception", l, re.I)
                    and not re.match(r"\s*(Warning|See log|To resume)", l)), "")
        if why:
            reason = f"{reason}: {why[:240]}"
    gl = ""
    if gitinfo and gitinfo.get("state") == "open":
        gl = f" · 改了 {len(gitinfo['files'])} 个文件，在分支 {gitinfo['branch']}，等你合并"
    elif gitinfo and gitinfo.get("state") == "nochange":
        gl = " · 没改任何文件，副本已删"
    if status == "review":
        t.push("review", f"finished in {took}s — waiting for review{gl}", result=output[-12000:], artifacts=arts, progress=progress)
    else:
        t.push("failed", reason + gl, result=output[-12000:], error=reason, artifacts=arts, progress=progress)
    if gitinfo and gitinfo.get("state") == "open":
        missed_extra = (f"\n\nThe change is on branch {gitinfo['branch']} of {gitinfo['repo']} "
                        f"({gitinfo['stat']}); the original checkout was not touched. Merge or drop it from the board.")
    else:
        missed_extra = ""
    report(job, t, status, output + missed_extra, reason, missed, cwd_note)
    log(f"job {job['id']} {status} in {took}s")


def report(job, t, status, output, reason, missed, cwd_note):
    """Close the loop: whoever dispatched the job gets the outcome in their inbox."""
    shown = output[-6000:] if output else "(the command printed nothing)"
    extra = ""
    if cwd_note:
        extra += f"\n\nNote: {cwd_note}."
    if missed:
        extra += "\n\nThese notes arrived while the job was running and were NOT applied:\n" + "\n".join("- " + m for m in missed)
    if job.get("after"):
        extra += f"\n\nWhat to do with this answer (scene rule): {job['after']}"
    if status == "review":
        subject, kind = f"[{t.id}] finished: {job['title']}", "note"
        body = (f"Worker {t.worker} finished job {job['id']}. The ticket is in 'review'.\n"
                "This is the worker's own report, not proof — open the files or re-run the check before you accept it "
                f"(`mailbox accept {t.id}`) or send it back (`mailbox reject {t.id} \"<what is wrong>\"`).\n\n"
                f"--- output ---\n{shown}{extra}")
    else:
        subject, kind = f"[{t.id}] FAILED: {job['title']}", "ask"
        body = (f"Worker {t.worker} could not finish job {job['id']}: {reason}.\n"
                "Nothing was retried automatically (a second run could repeat side effects). Decide: fix the task and "
                f"dispatch again, or tell the human.\n\n--- output ---\n{shown}{extra}")
    try:
        cli.call(URL, "/api/send", {"sender": t.worker, "to": job["sender"], "subject": subject, "body": body, "kind": kind})
    except Exception as e:
        log("could not mail the result:", e)


def main():
    global stopping
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    worker = sys.argv[1].strip().lower()
    path = os.environ.get("MAILBOX_WORKERS_FILE", os.path.join(HERE, "workers.json"))
    if not os.path.isfile(path):
        sys.exit(f"worker: {path} not found — copy workers.example.json to workers.json and edit it")
    conf = json.load(open(path, encoding="utf-8")).get(worker)
    if not conf or not conf.get("cmd"):
        sys.exit(f"worker: no \"cmd\" configured for {worker!r} in {path}")

    def stop(*_):
        global stopping
        stopping = True
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    log(f"{worker} ready: {' '.join(conf['cmd'])} (timeout {conf.get('timeout', 900)}s)")
    while not stopping:
        try:
            r = cli.call(URL, "/api/claim", {"worker": worker})
        except Exception as e:
            log("server unreachable:", e)
            time.sleep(min(POLL * 4, 30))
            continue
        if not r.get("ok"):
            sys.exit("worker: " + str(r.get("error")))
        if r.get("job"):
            try:                                  # pick up edits to workers.json without a restart
                conf = json.load(open(path, encoding="utf-8")).get(worker) or conf
            except Exception:
                pass
            run_job(r["job"], worker, conf)
        else:
            time.sleep(POLL)
    log("stopped")


if __name__ == "__main__":
    main()
