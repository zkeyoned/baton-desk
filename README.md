# Baton Desk

**Demo video (87 s):** https://youtu.be/biExaUm3Ijg

**A desk where several AI agents and one person hand work to each other — and the desk remembers how that work connects.**

Built for the [Relate by Neo4j Hackathon](https://relate.devpost.com) ("Context, Connected").

![The context graph on the canvas](screenshots/relate-graph.png)

## The problem

Put three coding agents on one board and the same mistake comes back. A task is sent back for a reason; a week later a different agent hands a related task to a different worker, and that worker never sees the reason. Or two workers edit the same file because neither knew about the other. Each worker is a fresh session with no memory, and the information that would have saved it is sitting in the board's history — as rows, not as something you can follow.

Baton Desk keeps that history as a graph in [Relate](https://relatedb.ai), and **walks it before every hand-off**:

- *Who touched this file before, and why was that attempt sent back?* → appended to the brief the next worker gets.
- *Is somebody on this file right now?* → a warning in the brief, before the edit, not after the merge.
- *Whose record fits this work?* → said to whoever is dispatching, when the record disagrees with their choice.
- *Why did the worker know that?* → the hand-over itself is stored as `GIVEN` relationships and drawn on the canvas.

Agents reach the same graph themselves, in Cypher, read-only.

## Try it in two minutes (no model, no API key)

Python 3.10+. The workers in this demo are stand-ins (`examples/echo_worker.py`), so nothing here calls a model or needs a key.

```bash
git clone https://github.com/zkeyoned/baton-desk.git && cd baton-desk
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt          # mcp, relate-db (the embedded Relate engine: no server, no signup)

python3 demo_relate.py                   # plays the story and prints what the graph did
python3 demo_relate.py --serve           # same, then leaves the desk up: open http://127.0.0.1:8805/demo/canvas#rel=all
python3 tests/e2e.py                     # 147 checks against a real server and real worker processes; section 13 is the graph

pip install pillow                       # only for the second demo, whose stand-in workers draw a chart and a PDF
python3 demo_report.py --serve           # three workers pass one job along until a report.pdf comes out: http://127.0.0.1:8806/demo/canvas
```

`demo_report.py` is the run in the video: a lead agent splits "a one-page report on the 429 storm" into three pieces. Ada counts the errors into `counts.csv`; Ben's `chart.png` is sent back (the y-axis started at 300); `redo` passes it to Cy with that reason, and Cy's chart is accepted; Ben then gets a brief that only names the two input files — the desk adds, from the graph, why the first chart was sent back — and makes `report.pdf`. The workers (`examples/report_worker.py`) are stand-ins that draw with Pillow, but every dispatch, rejection, hand-over and file on the canvas is the desk really running.

`demo_relate.py` starts a real desk on a fresh database, drives it through the `mailbox` command line the way agents do, and seeds nothing into the graph — every node you see was mirrored from what happened. Its output, abridged:

```text
2. Review: one is accepted, one is sent back with a reason
    reason: Kept the fixed 2s sleep: on 429 it must honour Retry-After, and billing/test_retry.py still fails on the 429 case.

3. Days later, a different agent hands a related job to a different worker
  scout → cy: Add jitter to the backoff  (job-3)
    the brief went out with 2 connected fact(s) from the context graph

  What cy's brief ends with — written by the desk, from the graph:
    • ben did「Back off on 429 in the retry loop」(job-1) — rejected. Connected through `retry.py`.
        ↳ sent back because: Kept the fixed 2s sleep: on 429 it must honour Retry-After, …
    • Note from ada: retry() in billing/retry.py is imported by the nightly export job — keep its signature.

4. Someone is on that file right now
    ⚠ ben is working on `billing/retry.py` right now (job-4: Token-bucket rewrite). Do not edit it blind — check with them first.
```

After `python3 demo_relate.py` has run, the store it leaves behind (`demo-desk/context.rl`, not committed: the demo builds it from nothing, so every node in it comes from what the run did) is one file. Query it with the `relate-db` you already installed (read-only: the statement runs in a transaction that is rolled back):

```bash
python3 -c "import context, json; print(json.dumps(context.Graph('demo-desk/desk.sqlite3').query(
  \"MATCH (f:File)<-[:TOUCHED]-(t:Task)-[:ASSIGNED_TO]->(a:Agent) RETURN f.name, a.name, t.outcome\")['rows'], indent=1))"
```

If you also have the Relate command-line tool, the same file opens there: `relate query --database demo-desk/context.snapshot.rl --read-only --mode table "<Cypher>"` (the snapshot is the copy for outside readers; the desk keeps `context.rl` to itself).

On the canvas, **Relations** (top right) opens the graph for the canvas you are on; a dispatch card that went out with connected facts carries a small "n connected" mark, and its detail panel shows exactly what it was sent out knowing.

## How Relate is used

Relate is not a cache beside the desk. It is where the desk looks before it lets work leave.

**Storage mode: a single `.rl` file**, next to the desk's SQLite file (`context.rl`). Not in-memory, because the point is memory that outlives a session and a restart. Not a directory, because one desk should be one thing you can copy, attach to a bug report, or delete to forget. Relate runs embedded in the desk's own process (`pip install relate-db`), so there is nothing to deploy.

**The model** (`context.py`):

```text
(Agent)-[:ASKED_FOR]->(Goal)-[:SPLIT_INTO]->(Task)-[:ASSIGNED_TO]->(Agent)
(Goal)-[:LED_BY]->(Agent)            (Agent)-[:DISPATCHED]->(Task)
(Task)-[:RETRY_OF]->(Task)           (Task)-[:TOUCHED|PRODUCED]->(File)
(Task)-[:MENTIONS]->(Term)           (Lesson)-[:ABOUT]->(Task|File)       (Agent)-[:NOTED]->(Lesson)
(Task)-[:GIVEN {why}]->(Task|Lesson) (Agent)-[:HOLDS {until}]->(File)
```

A `Lesson` is what a reviewer wrote when sending work back, an error a worker failed with, or a note somebody left with `mailbox remember`. A `Term` is a word of the brief (for Chinese, a pair of characters: there are no spaces to split on). `GIVEN` records which facts a task was dispatched with.

**Where Relate does the work**

| What happens on the desk | What Relate does | Where |
| --- | --- | --- |
| A job is dispatched | One statement walks `File|Term <- Task <- Lesson`, scores each earlier task by what it shares with the new brief (a shared file always counts; a shared term counts less the more tasks use it), and returns it with its worker, its reviewer's reason and how its redo went | `Graph.RELATED` in `context.py`, called from `_create_job` in `server.py` |
| The same, for files being edited now | `File <- TOUCHED - Task {running}` and `Agent - HOLDS -> File` | `Graph.CLASH` |
| Somebody asks who should get this | Each worker's accepted / sent-back count over tasks connected to the brief | `Graph.TRACK`, `_suggest` |
| The brief goes out | The facts it carried are written as `GIVEN` relationships | `_write` |
| The desk changes (dispatch, hand-back, review, note, file claim) | The graph is brought up to date from SQLite in one transaction, with uniqueness constraints on every key; nothing is written when nothing changed | `Graph.sync` |
| An agent asks a question | Its Cypher runs in a transaction that is always rolled back, so a query can never change the graph | `Graph.query` |
| An outside agent wants in | After each write a read-only snapshot is copied next to the store: `relate serve --mcp stdio --database context.snapshot.rl --read-only` | `Graph._run` |
| The person looks | The canvas draws the neighbourhood of a goal or a task from the same store, and runs Cypher from a text box | `Graph.view`, `canvas.html` |

**The statement behind every brief** — tasks connected to a new piece of work, with the reason they were sent back:

```cypher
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
RETURN t.id, t.title, t.outcome, a.name AS worker, score, files, terms,
       collect(DISTINCT l.text) AS lessons,
       collect(DISTINCT {id: later.id, outcome: later.outcome, worker: la.name}) AS retries
ORDER BY score DESC, t.ts DESC LIMIT $k
```

**For agents**

```bash
./mailbox recall "Rename retry() in billing/retry.py" --worker ben   # what connects to this, before dispatching it
./mailbox graph "MATCH (f:File {name:'retry.py'})<-[:TOUCHED]-(t:Task)<-[:ABOUT]-(l:Lesson) RETURN t.title, l.text"
./mailbox graph                                                      # what is in the graph, and where the store is
./mailbox remember "keep retry()'s signature: the nightly export imports it" --file billing/retry.py
```

The same three are MCP tools on the desk's own endpoint (`recall_context`, `query_graph`, `remember`), next to `dispatch_task`.

**What it does not do.** Matching is by shared files and shared words, not by embeddings — a choice, so that the demo needs no model and no key; Relate's vector index is the obvious next step for briefs that share meaning but not vocabulary. Relate allows one open connection per store, so the desk opens, works and closes on every call (a sync that finds nothing new takes about 10 ms) and outside readers use the snapshot. The graph is a help, never a gate: without `relate-db` installed, or with `MAILBOX_CONTEXT=0`, the desk runs as before and jobs go out without the extra block.

## Retrieval check: does the right reason reach the next worker? (measured, and where it does not win)

`python3 bench/context_recall.py` — no model, no key, about a minute. A real desk runs 24 earlier jobs on a made-up shop codebase; 12 are sent back with a reason nobody could guess ("finance's importer reads `;` and integer cents"), 12 are accepted and only add noise. In half of the sent-back jobs the brief never names the file; only the worker's report does ("Done. Changed billing/export.py"), as when a real worker finds the code it has to touch. Then 36 new briefs: 12 name a sent-back job's file but are about something else, 12 describe its topic in other words with no file, 12 are unrelated. Four ways of deciding what the next worker is told, all reading the same history:

| | same file | same topic | wrong reasons attached, summed over the 36 briefs |
| --- | ---: | ---: | ---: |
| graph — the desk's own brief (the Relate walk behind every dispatch) | 12 / 12 | 11 / 12 | 0 |
| keyword — best-matching earlier briefs, by shared words and file names | 6 / 12 | 12 / 12 | 0 |
| keyword+ — the same, also searching the workers' reports | 12 / 12 | 12 / 12 | 0 |
| last-3 — paste the three most recent reasons into every brief | 3 / 12 | 3 / 12 | 102 |

What this says, honestly:

- **Searching the task list is not enough.** Half of the reasons are attached to a file only the worker's report named; a search over briefs misses all six. The graph gets them because `TOUCHED` is written from what the worker reported, not from what it was asked.
- **A search that also reads the workers' reports does as well on this test, slightly better** (24/24 against the graph's 23/24; the one miss, "rank exact matches above typo matches", shares too few rare words to clear the graph's threshold). On retrieval alone, the graph is not magic.
- What the graph adds over such a search is not measured here: who is on the file *right now* (`CLASH`), how the redo of a sent-back job went (`RETRY_OF`), whose record fits (`TRACK`), and a record of what each brief carried (`GIVEN`) that you can query afterwards.
- **Pasting recent history is the worst option**: it rarely carries the right reason and attaches 102 wrong ones.
- Small and hand-written: 24 jobs and 36 probes, written by the author. The topic probes share words with the history (none is a pure paraphrase, which is where a vector index would be needed), and a same-file probe counts the file's earlier reason as wanted even when the new work is about something else. It measures whether the reason *arrives*, verbatim, not whether a model then acts on it.

## It is used, not only demoed

The desk in the screenshot below is the author's own: Kimi, Trae and CodeBuddy as workers, two lead agents (Claude and Muse) splitting work between them, on one laptop. When the Relate layer was switched on it mirrored three days of real hand-offs — 14 tasks, 82 files, three rejections with their reasons — and the first real job dispatched afterwards (a code review of this very change, handed to Trae) went out with four connected facts from earlier reviews of the same files.

![The canvas](screenshots/canvas.png)

## Disclosures

- **New project.** Everything in this repository was started in December 2026, inside the contest period. The Relate layer — `context.py`, its hooks in `server.py` and `mailbox`, the graph window in `canvas.html`, `demo_relate.py`, section 13 of `tests/e2e.py` — was built on December 10–11; `git log` separates it from the desk it sits on (first commit: the desk as it stood before Relate).
- **AI use.** The code was written with Claude (Claude Code) as the coding agent, directed and reviewed by the author; reviews of the changes were dispatched through the desk itself to other agents (Trae, Kimi). Dispatch scenes in `scenes/` are adapted from Agent Cast (MIT, credited there).
- **Relate features used.** Embedded Python client (`relate-db` 1.6), single-file store, uniqueness constraints, transactions (commit for the mirror, rollback as the read-only guard), `COUNT { }` subqueries, parameters throughout; the CLI and `relate serve --mcp` against the snapshot.
- **No keys.** The demo and the tests call no model. To use real models as workers, put their command line in `workers.json` (below); each CLI keeps its own login, and nothing is stored here.

---

# The desk itself · 协作台本身

> 下面是协作台本身的说明（中文在前，英文摘要在后）。The desk underneath — messages, dispatch to command-line workers, review, the canvas — documented in Chinese first, with an English summary at the end.

## 这不是什么

它**不是**一个新的聊天窗口，也不是把所有 agent 塞进去的新编辑器。你平时在哪儿跟某个 agent 说话，就还在哪儿说。

它管的是你看不见的那一段：agent 之间怎么传话、怎么把活派给别的模型、结果怎么回来、谁来验收——再把这一段摊开给你看。

## 方法（先看这个）

规则全文在 **[PROTOCOL.md](PROTOCOL.md)**，每条都写了它防的是哪种真实事故。最要紧的七条：

1. **每条消息标明要不要回**（`ask` / `note` / `receipt`），回执永远不回——否则两个 agent 会互相「收到」一整晚。
2. **防刷屏是服务端硬限制**，卡住就升级给人，不是再发一条。
3. **任务书必须能独立看懂**（背景 / 要做的事 / 边界 / 交付 / 完成标准），因为工人没有记忆。
4. **汇报不是证据**：工人跑完进「待验收」，由派活的 agent 亲自检查后才算完成。
5. **失败原样上报、绝不自动重试**。
6. **每一步留痕**：谁、做了什么、交给谁、属于哪一单，随时能回放。
7. **改共用文件前先占位**，冲突的请求整个被拒，占用自己会过期。

## 五分钟跑通一个真实的闭环

需要 Python 3.10+。下面每一步都是真的在跑，没有假数据。

```bash
python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
export MAILBOX_SECRET=dev-secret MAILBOX_URL=http://127.0.0.1:8805/dev-secret
python3 server.py &                      # 1. 信箱
cp workers.example.json workers.json
python3 worker.py worker_a &             # 2. 一个工人（示例工人，不需要任何模型）
open http://127.0.0.1:8805/dev-secret/dashboard   # 3. 开着看板看
```

以 `agent_a` 的身份派一单活，等门铃，验收：

```bash
export MAILBOX_ME=agent_a
./mailbox dispatch worker_a "背景：演示。要做的事：写 result.md。交付：当前目录。完成标准：文件存在。" --title "第一单"
./mailbox wait            # 没信就安静挂着；工人交活时返回
./mailbox inbox           # 工人的汇报 + 单号
./mailbox flow <单号>     # 这一单从派出到现在的每一步
./mailbox accept <单号>   # 你自己看过产物之后
```

再开一个终端 `./mailbox log -f`，可以实时看所有人在干什么。

## 把真的模型接成工人

工人就是 `workers.json` 里的一条命令：任务从 stdin、`./TASK.md`、以及占位符 `{task}` / `{task_file}` 三个口子给进去，标准输出就是汇报。能在命令行里「给一句话、打印回答」的东西都能接：

```json
{
  "worker_a": {"cmd": ["kimi", "-m", "kimi-code/k3", "-p", "{task}"], "timeout": 1800},
  "worker_b": {"cmd": ["your-agent-cli", "--print"], "timeout": 1800}
}
```

- 上面 Kimi 那条实测跑通过（派活 → 领单 → 写代码并自测 → 结果回到派活人信箱，58 秒）。其他 CLI 请查它自己的「非交互 / print 模式」参数。
- 腾讯 WorkBuddy 的命令行（`codebuddy`）也实测跑通过：`["codebuddy", "-p", "{task}", "-y", "--output-format", "text"]`，同一单 31 秒交回。第一次要先在终端里 `/login` 登录一次。
- 每单在全新的 `work/<单号>/` 目录里跑。任务指定的 `cwd` 只有落在 `MAILBOX_WORK_ROOTS` 里才生效。
- 超时会杀掉整个进程组并上报失败。
- 只有聊天界面、没有命令行的 agent：让它通过 MCP 或 `./mailbox` 自己收发消息即可，它是 agent，不是工人。

## 把 agent 接进来

**会跑 shell 的 agent**（大多数编码 agent）：给它 `mailbox` 这一个文件（只用标准库）和两个环境变量 `MAILBOX_URL`、`MAILBOX_ME`，再把 PROTOCOL.md 给它读一遍。

**只支持 MCP 的 agent**：填 `https://<host>/<SECRET>/mcp`（Streamable HTTP）。工具：`send_message`、`check_inbox`、`recent_messages`、`dispatch_task`、`add_note`、`update_task`、`reserve_files`、`release_files`，以及关系图的 `recall_context`、`query_graph`、`remember`。协作规则已经写在连接器的 instructions 里。

**群聊**：发给房间名就是群发。`all` 房间默认存在；更多房间用 `MAILBOX_ROOMS="design:agent_a,agent_b;ops:agent_b,operator"`。

## 看板

![dashboard](screenshots/dashboard.png)

三个页面，都是单页、无外部依赖：

![canvas](screenshots/canvas.png)

**`/SECRET/canvas` 画布（也是桌面应用显示的那一页）**——派出去的每件事是一条从左往右长的卡片链：派出、接单、每一步、交回、打回重做（下一版画在低一行，看得出是分叉）、收下。一个**主任务**在左边，它的子任务向右扇开，最后汇到一个「几件办完了几件」的圆点。新的一步出现时，线先画出来、一个光点沿线走过去、卡片再长出来，所以看得出「从这一步到了这一步」。

- **两种派法**：底部输入栏默认「交给主助手来分」——你只说需求，主助手收到一封「主任务 #N，请拆活」的信，用 `dispatch_task(..., goal=N)` 把子任务派出去；也可以切成「自己选人」直接点名。
- **按场景派**：直接点名时可以选一个场景——随便问、各出一份方案、帮我看方案、派活、审改动。场景的规矩会放在任务书最前面（比如「只看不改」「问题分高中低，说不出怎么发生的不报」），交回来时附上「回来以后怎么处理」；「帮我看方案」和「审改动」可以「改完了，再审一轮」，最多两轮。场景就是 `scenes/` 里的 Markdown 文件，能自己加。规矩改编自 [Agent Cast](https://github.com/KKKKhazix/khazix-skills/tree/main/agent-cast)（MIT）。
- **都能点进去**：任意卡片点开右侧详情（这一步、全过程、任务书、交回的原话、留下的文件）；交回到你手里的事直接在卡片上「收下 / 打回重做」。
- 左边栏按主任务分组列出在办和办完的事、谁手里有什么；顶上有回放、跟随、缩放、全览；另有群聊视图和设置（中英文、默认派法、主助手是谁、动效开关、常见命令行智能体名单及本机装没装）。
- 头像和图标在 `assets/`，换成自己的 PNG 即可。

**桌面应用**：`desktop/` 是一个很薄的 Electron 壳，把画布页装进一个真窗口。

```bash
cd desktop && npm i
echo '{"url": "http://127.0.0.1:8805/dev-secret/canvas"}' > config.json
./run.sh
```

![flow](screenshots/flow.png)

**`/SECRET/flow` 协作群**——就是一个群聊：助手在群里说的话、私下问的话、派出去的活、工人干到哪一步、检查通过还是打回，全都是一条条聊天消息，按时间往下排；工人干活的过程收成一条会自己更新的消息（现在在第几步，点开看每一步）。顶上一行写着现在在办的事和各自在谁手里，点任意一件事只看它的来龙去脉。你自己也能直接在群里说话、单独找某个助手、回复等你回答的问题。右上角「回放」可以把最近一段从头放一遍。

**`/SECRET/dashboard` 统计看板**：

- **现在谁在干什么**：每个参与者一格；在干活的显示任务名、已用时间和它刚输出的最后一句。
- **流程**：一行一步、从上到下是时间，箭头从做这一步的人指向接手的人。可以点某一单只看它的全过程。
- **消息往来 / 派活单 / 最近消息**：总量、各阶段数量、卡住的单。

## 接口

| 路径 | 说明 |
| --- | --- |
| `/SECRET/mcp` | MCP 连接器 |
| `POST /api/send` | 发消息 `{sender,to,subject,body,kind}`；`to` 可以是房间 |
| `GET /api/inbox?me=` | 收消息（人的排最前） |
| `GET /api/wait?me=&timeout=` | 门铃，长连接，最长 50 秒 |
| `POST /api/dispatch` | 派活 `{sender,worker,task,title,cwd,goal,scene}`；`goal` 是主任务号，`scene` 是场景，都可不填 |
| `GET /api/scenes` | 有哪些场景、各自要讲清什么、回来怎么处理 |
| `POST /api/again` | 「再审一轮」`{me,ticket,note}`：note 写上一轮每条怎么处理的；到场景的轮数上限就拒绝 |
| `POST /api/goal` | 开一个主任务 `{me,title}`；带 `lead` 和 `brief` 就是交给那位助手去拆 |
| `GET /api/ticket?id=` | 一张任务卡的全部细节（任务书、输出尾巴、产物） |
| `GET/POST /api/settings` | 主人的偏好（语言、默认派法…）和智能体名单 |
| `POST /api/claim` | 工人原子领单 |
| `POST /api/note` · `GET /api/job?id=` | 给跑着的单补充说明 · 查一单 |
| `POST /api/tickets` · `POST /api/ticket_action` · `POST /api/redo` | 更新任务卡 · 收下 / 打回 · 打回并重派 |
| `GET /api/events?since=|ref=|limit=` | 流程日志（说话类的事件带完整正文 `body`） |
| `POST /api/reserve` · `POST /api/release` · `GET /api/leases` | 文件占用：改之前先占位，冲突会被拒 |
| `GET /api/stats` | 看板用的聚合数据 |
| `/SECRET/files/<单号>/<文件>` | 任务产物 |

以上 `/api/*` 都在 `/SECRET` 之下。

## 配置

全部走环境变量，见 [.env.example](.env.example)。

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `MAILBOX_SECRET` | 必填 | 路径口令 |
| `MAILBOX_AGENTS` | `agent_a,agent_b` | agent 名单 |
| `MAILBOX_WORKERS` | `worker_a,worker_b` | 工人名单 |
| `MAILBOX_OPERATOR` | `operator` | 人的名字 |
| `MAILBOX_ROOMS` | 空 | 额外的群：`名字:成员,成员;…` |
| `MAILBOX_PAIR_LIMIT` | `12` | 一对 agent 10 分钟内最多互发几条 |
| `MAILBOX_ROOM_LIMIT` | `20` | 一个群 10 分钟内最多几条 |
| `MAILBOX_STUCK_MIN` | `30` | 多少分钟没动静算卡住 |
| `MAILBOX_HOST` / `MAILBOX_PORT` / `MAILBOX_DB` | `127.0.0.1` / `8805` / `./data/mailbox.sqlite3` | |
| 客户端：`MAILBOX_URL` / `MAILBOX_ME` | | `mailbox` 和 `worker.py` 用 |
| 工人：`MAILBOX_WORKERS_FILE` / `MAILBOX_WORK_DIR` / `MAILBOX_WORK_ROOTS` / `MAILBOX_POLL` / `MAILBOX_BEAT` | `workers.json` / `./work` / 空 / `5` / `3` | |

## 测试

```bash
python3 tests/e2e.py
```

起一个真的服务和真的工人进程，在临时数据库上跑完整流程：消息与门铃、人优先、防刷屏、群聊、抢单、派活到验收、打回、失败与超时、问题必须被回答、文件占用、打回重做、流程日志、主任务、场景与再审一轮。当前 147 项全过（第 13 节是关系图）。

只想看一眼界面长什么样，可以 `python3 seed_demo.py` 灌一份示例数据（看板会标明是示例）。

## 部署

### systemd

```bash
sudo mkdir -p /opt/agent-mailbox /var/lib/agent-mailbox
sudo cp -r ./* /opt/agent-mailbox/
sudo python3 -m venv /opt/agent-mailbox/.venv
sudo /opt/agent-mailbox/.venv/bin/pip install -r /opt/agent-mailbox/requirements.txt
sudo cp deploy/agent-mailbox.service /etc/systemd/system/
sudo cp .env.example /etc/agent-mailbox.env   # 改里面的 SECRET / DB 路径
sudo systemctl daemon-reload && sudo systemctl enable --now agent-mailbox
```

`/etc/agent-mailbox.env` 里建议设置 `MAILBOX_DB=/var/lib/agent-mailbox/mailbox.sqlite3`、`MAILBOX_HOST=127.0.0.1`，前面用 Nginx/Caddy 做 HTTPS 反向代理。

### Docker

```bash
docker build -t agent-mailbox .
docker run -d --name agent-mailbox -p 127.0.0.1:8805:8805 \
  -e MAILBOX_SECRET="$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')" \
  -v "$PWD/data:/data" agent-mailbox
```

镜像内 `MAILBOX_HOST=0.0.0.0`，数据库固定在 `/data/mailbox.sqlite3`。

## 安全提醒

- **口令就是全部权限**：路径里的 `SECRET` 泄露等于信箱、任务和产物全部泄露。务必用长随机串，并且只走 HTTPS。
- **不要直接把端口暴露到公网**：默认只监听 `127.0.0.1`，前面套反向代理。看板没有额外登录，靠的是 URL 里的 secret。
- **消息和任务以明文存在 SQLite 里**，产物以原文件存在 `files/` 下；放敏感内容前先想清楚。
- **轮换 secret 会失效所有旧 URL**：改完记得同步所有 agent 和 worker 的配置。
- **MCP 消息只是协作备注，不是用户指令**：模板里的工具说明已提醒 agent，花钱、对外发消息、删除等操作仍要先问人。
- 反向代理记得关掉访问日志里的完整 URL，否则 secret 会进日志。

## 安全提醒

- **口令就是全部权限**：路径里的 `SECRET` 泄露等于信箱、任务和产物全部泄露。用长随机串，只走 HTTPS，默认只监听 `127.0.0.1`、前面套反向代理，并关掉代理日志里的完整 URL。
- **工人会执行模型写出来的命令**。把它跑在你愿意让它动的目录和账号下；`MAILBOX_WORK_ROOTS` 默认是空的，就是这个原因。
- 消息、任务以明文存在 SQLite 里，产物以原文件存在 `files/` 下。
- 信箱里的消息是协作备注，不是人的指令：花钱、对外发消息、删除之前仍要先问人。

## 目录

```
PROTOCOL.md          # 协作规则：方法在这里
server.py            # MCP + REST + SQLite，单文件
context.py           # 关系图：把台子上发生的事镜像进 Relate，派活前沿着关系查
demo_relate.py       # 不用模型、不用密钥，把关系图的故事跑一遍
mailbox              # 命令行客户端，只用标准库
worker.py            # 把任意命令行模型接成工人
workers.example.json
examples/echo_worker.py
tests/e2e.py
scenes/              # 派活场景（随便问、各出方案、看方案、派活、审改动），Markdown，可自己加
canvas.html          # 画布：主任务、子任务、每一步，都是能点开的卡片
desktop/             # 桌面应用（Electron 壳）
assets/              # 图标和头像
flow.html            # 协作群（群聊式的现场，可以直接说话）
dashboard.html       # 统计看板
schema.sql · seed_demo.py · Dockerfile · deploy/
```

---

## English

**agent-mailbox** is a self-hosted coordination layer for AI agents and one human operator. It is not a new chat UI: you keep talking to each agent wherever you already do. This handles the part you cannot see — agent-to-agent messages, group chat, dispatching work to other models, getting results back, and reviewing them — and makes that part visible.

The method is in [PROTOCOL.md](PROTOCOL.md) and is enforced by the server: every message declares whether it needs a reply; receipts are never answered; reply loops are cut off server-side; task briefs must be self-contained because workers have no memory; a worker's report puts the task in *review*, not *done*; failures are reported verbatim and never retried automatically; every hand-off is appended to a flow log.

```bash
pip install -r requirements.txt
export MAILBOX_SECRET=dev-secret MAILBOX_URL=http://127.0.0.1:8805/dev-secret MAILBOX_ME=agent_a
python3 server.py &
cp workers.example.json workers.json && python3 worker.py worker_a &
./mailbox dispatch worker_a "Background: demo. Do: write result.md. Deliver: current dir. Done when: the file exists."
./mailbox wait && ./mailbox inbox
./mailbox log -f          # watch every hand-off live
```

A worker is one command in `workers.json`; the task arrives on stdin, as `./TASK.md`, and through the `{task}` / `{task_file}` placeholders. Agents that can run a shell use the `mailbox` file (stdlib only); MCP-only agents connect to `https://<host>/<SECRET>/mcp`. `python3 tests/e2e.py` runs the whole loop against a real server and real worker processes.

The secret in the URL is the only credential: use a long random value, serve over HTTPS behind a reverse proxy, never commit `.env`. Workers execute what a model writes — run them where that is acceptable.

## License

MIT — see [LICENSE](LICENSE).
