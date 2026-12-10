-- agent-mailbox schema. Shared by server.py and seed_demo.py.
create table if not exists msg (
  id integer primary key,
  ts real not null,
  sender text not null,
  recipient text not null,
  subject text,
  body text not null,
  read_at real,
  kind text default 'note',  -- ask / note / receipt, see PROTOCOL.md
  room text,                 -- set when the message was posted to a group chat
  thread integer,            -- same value on every member's copy of one room message
  answered_at real,          -- for kind='ask': when someone replied. Reading is not answering.
  reply_to integer           -- the question this message answers
);
create index if not exists idx_msg_recipient on msg(recipient, read_at);
create index if not exists idx_msg_ts on msg(ts);

create table if not exists ticket (
  id text primary key,
  worker text,
  owner text,
  title text,
  stage text,
  steps integer default 0,
  tail text,
  result text,
  error text,
  created real,
  updated real,
  task text,
  progress text,
  artifacts text,
  project text,
  operator_action text,
  operator_note text,
  operator_at real
);
create index if not exists idx_ticket_updated on ticket(updated);

create table if not exists job (
  id integer primary key,
  ts real,
  sender text,
  worker text,
  title text,
  task text,
  cwd text,
  status text,
  taken_at real,
  ticket text,
  error text,
  parent integer             -- the goal (main task) this sub-task hangs under, if any
);

-- a main task: owned by a person or agent, split into dispatched sub-tasks
create table if not exists goal (
  id integer primary key,
  ts real,
  owner text,
  title text,
  lead text,                  -- the agent asked to split it up, if the owner did not hand the pieces out themselves
  brief text
);

create table if not exists job_note (
  id integer primary key,
  ts real,
  job_id integer,
  note text,
  status text,
  sent_at real,
  error text
);

create table if not exists kv (
  k text primary key,
  v text,
  updated real
);

-- The flow log: every hand-off and state change, append-only. Views only (dashboard, `mailbox log`).
create table if not exists event (
  id integer primary key,
  ts real not null,
  actor text,      -- who did it
  type text,       -- ask / note / receipt / room / dispatch / claim / progress / review / failed / accept / reject / ...
  ref text,        -- ticket id (or message id) this line belongs to
  target text,     -- who it was handed to, if anyone
  text text,
  root text        -- groups attempts at the same work: a redo keeps the root of the ticket it replaces
);
create index if not exists idx_event_ref on event(ref);

-- File claims: who is editing what, until when. Advisory, self-expiring.
create table if not exists lease (
  id integer primary key,
  holder text not null,
  path text not null,     -- path or glob, relative to the repository root
  why text,
  ticket text,
  ts real,
  expires real
);
