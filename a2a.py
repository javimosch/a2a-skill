#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""a2a — agent-to-agent peer messaging over SQLite.

CLI-agnostic. Any agentic CLI (claude, opencode, pi, ...) shells out to this
script to register itself, send messages to peers, and poll for incoming
messages. No central chain of command — each agent decides who to talk to.

Storage: ~/.a2a/{project}/database.db
Project name resolution: --project flag > $A2A_PROJECT > basename($PWD)
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import sys
import textwrap
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    id          TEXT PRIMARY KEY,
    role        TEXT,
    prompt      TEXT,
    cli         TEXT,
    status      TEXT NOT NULL DEFAULT 'active',
    pid         INTEGER,
    created_at  REAL NOT NULL,
    last_seen   REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    sender          TEXT NOT NULL,
    recipient       TEXT,
    body            TEXT NOT NULL,
    thread_id       TEXT,
    ttl_seconds     INTEGER,
    priority        INTEGER DEFAULT 3,
    requires_ack    INTEGER DEFAULT 0,
    created_at      REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS acknowledgments (
    message_id  INTEGER NOT NULL,
    agent_id    TEXT NOT NULL,
    acked_at    REAL NOT NULL,
    PRIMARY KEY (message_id, agent_id)
);

CREATE TABLE IF NOT EXISTS reads (
    agent_id    TEXT NOT NULL,
    message_id  INTEGER NOT NULL,
    read_at     REAL NOT NULL,
    PRIMARY KEY (agent_id, message_id)
);

CREATE TABLE IF NOT EXISTS acknowledgments (
    message_id  INTEGER NOT NULL,
    agent_id    TEXT NOT NULL,
    acked_at    REAL NOT NULL,
    PRIMARY KEY (message_id, agent_id)
);

CREATE TABLE IF NOT EXISTS tasks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT NOT NULL,
    description     TEXT,
    assigned_to     TEXT,
    status          TEXT NOT NULL DEFAULT 'planned',
    priority        INTEGER DEFAULT 3,
    dependencies    TEXT,
    result          TEXT,
    claimed_at      REAL,
    completed_at    REAL,
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_assigned   ON tasks(assigned_to);
CREATE INDEX IF NOT EXISTS idx_tasks_status     ON tasks(status);

CREATE TABLE IF NOT EXISTS task_deps (
    task_id     INTEGER NOT NULL,
    depends_on  INTEGER NOT NULL,
    PRIMARY KEY (task_id, depends_on)
);

CREATE INDEX IF NOT EXISTS idx_messages_recipient ON messages(recipient);
CREATE INDEX IF NOT EXISTS idx_messages_thread    ON messages(thread_id);
CREATE INDEX IF NOT EXISTS idx_messages_created   ON messages(created_at);
"""


# ---------- task state machine ----------

TASK_VALID_STATUSES = {"planned", "in_progress", "review_pending", "approved", "done", "blocked"}

TASK_TRANSITIONS = {
    "planned":       {"in_progress"},
    "in_progress":   {"review_pending", "blocked", "done"},
    "review_pending": {"approved", "in_progress", "blocked"},
    "approved":      {"done", "in_progress"},
    "done":          set(),
    "blocked":       {"in_progress"},
}

TASK_STATUS_ORDER = ["planned", "in_progress", "review_pending", "approved", "done", "blocked"]

def validate_task_transition(current: str, next_status: str) -> None:
    if current not in TASK_VALID_STATUSES:
        die(f"invalid current status '{current}'")
    if next_status not in TASK_VALID_STATUSES:
        die(f"invalid status '{next_status}' — must be one of: {', '.join(sorted(TASK_VALID_STATUSES))}")
    if next_status not in TASK_TRANSITIONS.get(current, set()):
        valid = TASK_TRANSITIONS.get(current, set())
        if not valid:
            die(f"cannot transition from '{current}' — terminal state")
        die(f"invalid transition from '{current}' to '{next_status}' — allowed: {', '.join(sorted(valid))}")

# ---------- paths & db ----------

# Max length for agent IDs (prevents SQLite/text abuse)
MAX_ID_LENGTH = 256
# Max length for thread IDs
MAX_THREAD_ID_LENGTH = 256
# Max length for agent role, cli, prompt fields
MAX_ROLE_LENGTH = 512
MAX_CLI_LENGTH = 128
MAX_PROMPT_LENGTH = 100_000
# Max length for message bodies (prevents abuse, ~100KB)
MAX_BODY_LENGTH = 100_000

# Column list used in all message queries (avoids repetition and drift)
MSG_COLS = "id, sender, recipient, body, thread_id, priority, requires_ack, created_at"
MSG_COLS_M = "m.id, m.sender, m.recipient, m.body, m.thread_id, m.priority, m.requires_ack, m.created_at"

def project_name(explicit: str | None) -> str:
    if explicit is not None:
        if not explicit or not explicit.strip():
            die("project name must not be empty")
        _validate_project_name(explicit)
        return explicit
    env = os.environ.get("A2A_PROJECT")
    if env:
        _validate_project_name(env)
        return env
    name = Path.cwd().name or "default"
    _validate_project_name(name)
    return name


def _validate_project_name(name: str) -> None:
    """Reject project names that could cause path traversal or directory escape."""
    if "/" in name or "\\" in name or name[0] == ".":
        die(f"invalid project name {name!r} — must not contain path separators or start with '.'")


def project_dir(name: str) -> Path:
    return Path.home() / ".a2a" / name


def db_path(name: str) -> Path:
    return project_dir(name) / "database.db"


def connect(name: str, create: bool = False) -> sqlite3.Connection:
    path = db_path(name)
    if not path.exists() and not create:
        die(f"no a2a project at '{path}'. run: a2a init --project '{name}'")
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    # migrate: add ttl_seconds if missing (older dbs)
    try:
        conn.execute("SELECT ttl_seconds FROM messages WHERE 1=0")
    except sqlite3.OperationalError:
        conn.execute("ALTER TABLE messages ADD COLUMN ttl_seconds INTEGER")
    # migrate: add priority if missing (v1.4)
    try:
        conn.execute("SELECT priority FROM messages WHERE 1=0")
    except sqlite3.OperationalError:
        conn.execute("ALTER TABLE messages ADD COLUMN priority INTEGER DEFAULT 3")
    # migrate: add requires_ack if missing (v1.4)
    try:
        conn.execute("SELECT requires_ack FROM messages WHERE 1=0")
    except sqlite3.OperationalError:
        conn.execute("ALTER TABLE messages ADD COLUMN requires_ack INTEGER DEFAULT 0")
    # migrate: add tasks table if missing (phase 2)
    try:
        conn.execute("SELECT id FROM tasks WHERE 1=0")
    except sqlite3.OperationalError:
        conn.executescript("""
            CREATE TABLE tasks (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                title           TEXT NOT NULL,
                description     TEXT,
                assigned_to     TEXT,
                status          TEXT NOT NULL DEFAULT 'planned',
                priority        INTEGER DEFAULT 3,
                dependencies    TEXT,
                result          TEXT,
                claimed_at      REAL,
                completed_at    REAL,
                created_at      REAL NOT NULL,
                updated_at      REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_tasks_assigned ON tasks(assigned_to);
            CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
            CREATE TABLE IF NOT EXISTS task_deps (
                task_id     INTEGER NOT NULL,
                depends_on  INTEGER NOT NULL,
                PRIMARY KEY (task_id, depends_on)
            );
            CREATE INDEX IF NOT EXISTS idx_task_deps_task ON task_deps(task_id);
        """)
    # migrate: add task columns if missing (phased rollout)
    try:
        conn.execute("SELECT description FROM tasks WHERE 1=0")
    except sqlite3.OperationalError:
        conn.executescript(
            "ALTER TABLE tasks ADD COLUMN description TEXT;"
            "ALTER TABLE tasks ADD COLUMN priority INTEGER DEFAULT 3;"
            "ALTER TABLE tasks ADD COLUMN dependencies TEXT;"
            "ALTER TABLE tasks ADD COLUMN result TEXT;"
            "ALTER TABLE tasks ADD COLUMN claimed_at REAL;"
            "ALTER TABLE tasks ADD COLUMN completed_at REAL;"
        )
    return conn


def die(msg: str, code: int = 1) -> None:
    print(f"a2a: {msg}", file=sys.stderr)
    sys.exit(code)


def _validate_finite_float(value: float | None, name: str) -> None:
    """Reject NaN or infinity for float CLI parameters that drive blocking loops."""
    if value is not None and (math.isnan(value) or math.isinf(value)):
        die(f"--{name} must be a finite number")


def now() -> float:
    return time.time()


def _open(args: argparse.Namespace, *, create: bool = False) -> tuple[str, sqlite3.Connection]:
    """Resolve project name and open database connection."""
    name = project_name(args.project)
    conn = connect(name, create=create)
    return name, conn


def cleanup_expired(conn: sqlite3.Connection) -> int:
    """Delete messages past their TTL. Return count deleted."""
    ts = now()
    cur = conn.execute(
        "DELETE FROM messages WHERE ttl_seconds IS NOT NULL "
        "AND created_at + ttl_seconds < ?",
        (ts,)
    )
    return cur.rowcount


def _resolve_agent(args: argparse.Namespace) -> tuple[str, sqlite3.Connection]:
    """Resolve --as agent from args and verify it's registered. Returns (agent_id, conn)."""
    agent = getattr(args, "as_")
    if not agent:
        die("--as <agent-id> is required")
    agent = agent.strip()
    if not agent:
        die("--as agent id must not be empty")
    if len(agent) > MAX_ID_LENGTH:
        die(f"agent id too long ({len(agent)} chars, max {MAX_ID_LENGTH})")
    _, conn = _open(args)
    if not conn.execute("SELECT 1 FROM agents WHERE id=?", (agent,)).fetchone():
        conn.close()
        die(f"unknown agent '{agent}' — register first")
    return agent, conn


# ---------- commands ----------

def cmd_init(args) -> None:
    name, conn = _open(args, create=True)
    conn.close()
    print(f"a2a project '{name}' ready at {db_path(name)}")


def cmd_project(args) -> None:
    name = project_name(args.project)
    path = db_path(name)
    print(json.dumps({
        "project": name,
        "db": str(path),
        "exists": path.exists(),
    }, indent=2))


def cmd_register(args) -> None:
    args.id = args.id.strip()
    if not args.id:
        die("agent id must not be empty")
    if len(args.id) > MAX_ID_LENGTH:
        die(f"agent id too long ({len(args.id)} chars, max {MAX_ID_LENGTH})")
    if args.pid is not None and args.pid <= 0:
        die("--pid must be a positive integer")
    if args.role:
        args.role = args.role.strip()
        if not args.role:
            die("--role must not be whitespace-only")
        if len(args.role) > MAX_ROLE_LENGTH:
            die(f"--role too long ({len(args.role)} chars, max {MAX_ROLE_LENGTH})")
    if args.cli:
        args.cli = args.cli.strip()
        if not args.cli:
            die("--cli must not be whitespace-only")
        if len(args.cli) > MAX_CLI_LENGTH:
            die(f"--cli too long ({len(args.cli)} chars, max {MAX_CLI_LENGTH})")
    if args.prompt:
        if len(args.prompt) > MAX_PROMPT_LENGTH:
            die(f"--prompt too long ({len(args.prompt)} chars, max {MAX_PROMPT_LENGTH})")
    name, conn = _open(args, create=True)
    ts = now()
    try:
        conn.execute(
            "INSERT INTO agents(id, role, prompt, cli, status, pid, created_at, last_seen) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (args.id, args.role, args.prompt, args.cli, "active",
             args.pid, ts, ts),
        )
    except sqlite3.IntegrityError:
        if not args.upsert:
            conn.close()
            die(f"agent '{args.id}' already registered (use --upsert to update)")
        conn.execute(
            "UPDATE agents SET role=COALESCE(NULLIF(?,\"\"),role), prompt=COALESCE(NULLIF(?,\"\"),prompt), "
            "cli=COALESCE(NULLIF(?,\"\"),cli), pid=COALESCE(?,pid), status='active', last_seen=? "
            "WHERE id=?",
            (args.role, args.prompt, args.cli, args.pid, ts, args.id),
        )
    conn.commit()
    conn.close()
    print(f"registered agent '{args.id}' in project '{name}'")


def cmd_unregister(args) -> None:
    args.id = args.id.strip()
    if not args.id:
        die("agent id must not be empty — pass a valid registered agent id")
    if len(args.id) > MAX_ID_LENGTH:
        die(f"agent id too long ({len(args.id)} chars, max {MAX_ID_LENGTH})")
    _, conn = _open(args)
    cur = conn.execute("DELETE FROM agents WHERE id=?", (args.id,))
    conn.commit()
    n = cur.rowcount
    conn.close()
    print(f"removed {n} agent(s)")


def cmd_list(args) -> None:
    _, conn = _open(args)
    rows = conn.execute(
        "SELECT id, role, prompt, cli, status, pid, created_at, last_seen FROM agents "
        "ORDER BY created_at"
    ).fetchall()
    conn.close()
    if args.json:
        print(json.dumps([dict(r) for r in rows], indent=2))
        return
    if not rows:
        print("(no agents registered)")
        return
    print(f"{'ID':<20} {'ROLE':<20} {'CLI':<10} {'STATUS':<10} {'PID':<8}")
    for r in rows:
        print(f"{r['id']:<20} {(r['role'] or '-'):<20} {(r['cli'] or '-'):<10} "
              f"{r['status']:<10} {(r['pid'] or '-')!s:<8}")


def cmd_status(args) -> None:
    """Set agent status. Valid statuses: active, idle, blocked, done."""
    VALID_STATUSES = {"active", "idle", "blocked", "done"}
    if args.state not in VALID_STATUSES:
        die(f"invalid status '{args.state}' — must be one of: {', '.join(sorted(VALID_STATUSES))}")
    _, conn = _open(args)
    agent_id = getattr(args, "as_")
    if agent_id:
        agent_id = agent_id.strip()
    if not agent_id:
        conn.close()
        die("--as <agent-id> is required")
    if len(agent_id) > MAX_ID_LENGTH:
        conn.close()
        die(f"agent id too long ({len(agent_id)} chars, max {MAX_ID_LENGTH})")
    ts = now()
    cur = conn.execute(
        "UPDATE agents SET status=?, last_seen=? WHERE id=?",
        (args.state, ts, agent_id),
    )
    conn.commit()
    n = cur.rowcount
    conn.close()
    if n == 0:
        die(f"unknown agent '{agent_id}' — register first")
    if getattr(args, "json", False):
        print(json.dumps({
            "agent": agent_id,
            "status": args.state,
            "last_seen": ts,
        }, indent=2))
    else:
        print(f"agent '{agent_id}' status -> {args.state}")


def _touch(conn: sqlite3.Connection, agent_id: str) -> None:
    conn.execute("UPDATE agents SET last_seen=? WHERE id=?", (now(), agent_id))


def cmd_send(args) -> None:
    sender = getattr(args, "from_")
    if not sender or not sender.strip():
        die("--from <agent-id> is required — provide a registered agent id")
    sender = sender.strip()
    if len(sender) > MAX_ID_LENGTH:
        die(f"agent id too long ({len(sender)} chars, max {MAX_ID_LENGTH})")
    if not args.to or not args.to.strip():
        die("recipient must not be empty — use 'all' for broadcast")
    _, conn = _open(args)
    # verify sender exists
    if not conn.execute("SELECT 1 FROM agents WHERE id=?", (sender,)).fetchone():
        conn.close()
        die(f"unknown sender '{sender}' — register first")
    # recipient: "all" or "*" or "broadcast" => NULL
    recipient = None if args.to.lower() in ("all", "*", "broadcast") else args.to
    if recipient is not None:
        recipient = recipient.strip()
        if not recipient:
            conn.close()
            die("recipient must not be empty — use 'all' for broadcast")
        if len(recipient) > MAX_ID_LENGTH:
            conn.close()
            die(f"agent id too long ({len(recipient)} chars, max {MAX_ID_LENGTH})")
        if not conn.execute("SELECT 1 FROM agents WHERE id=?", (recipient,)).fetchone():
            conn.close()
            die(f"unknown recipient '{recipient}' — register them first")
    body = args.body
    if body == "-":
        body = sys.stdin.read()
    if not body.strip():
        print("a2a: warning: sending empty message body", file=sys.stderr)
    ttl = getattr(args, "ttl", None)
    if ttl is not None and ttl <= 0:
        die("--ttl must be a positive number of seconds")
    _validate_finite_float(ttl, "ttl")
    thread_id = getattr(args, "thread", None)
    if thread_id is not None and not thread_id.strip():
        die("--thread must not be empty")
    if thread_id is not None and len(thread_id) > MAX_THREAD_ID_LENGTH:
        die(f"--thread too long ({len(thread_id)} chars, max {MAX_THREAD_ID_LENGTH})")
    if len(body) > MAX_BODY_LENGTH:
        die(f"message body too long ({len(body)} chars, max {MAX_BODY_LENGTH})")
    priority = getattr(args, "priority", 3)
    if priority not in (1, 2, 3, 4):
        die("--priority must be 1 (URGENT), 2 (HIGH), 3 (NORMAL), or 4 (LOW)")
    requires_ack = 1 if getattr(args, "require_ack", False) else 0
    cur = conn.execute(
        "INSERT INTO messages(sender, recipient, body, thread_id, ttl_seconds, priority, requires_ack, created_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (sender, recipient, body, thread_id, ttl, priority, requires_ack, now()),
    )
    _touch(conn, sender)
    conn.commit()
    mid = cur.lastrowid
    conn.close()
    target = recipient if recipient else "ALL"
    prio_labels = {1: "URGENT", 2: "HIGH", 3: "NORMAL", 4: "LOW"}
    if getattr(args, "json", False):
        print(json.dumps({
            "id": mid,
            "sender": sender,
            "recipient": target,
            "priority": prio_labels[priority],
        }, indent=2))
    else:
        print(f"#{mid} {sender} -> {target} ({prio_labels[priority]})")


def _fetch_messages(conn: sqlite3.Connection, agent_id: str, unread_only: bool, since: float | None, limit: int | None, mark_read: bool, include_self: bool = False, priority_min: int | None = None) -> list[sqlite3.Row]:
    # messages addressed to agent OR broadcast (recipient IS NULL)
    base = (
        f"SELECT {MSG_COLS_M} "
        "FROM messages m "
        "WHERE (m.recipient = ? OR m.recipient IS NULL) "
    )
    params = [agent_id]
    if not include_self:
        base += "AND m.sender != ? "
        params.append(agent_id)
    if unread_only:
        base += (
            "AND NOT EXISTS (SELECT 1 FROM reads r "
            "WHERE r.agent_id = ? AND r.message_id = m.id) "
        )
        params.append(agent_id)
    if since is not None:
        base += "AND m.created_at > ? "
        params.append(since)
    if priority_min is not None:
        base += "AND m.priority <= ? "
        params.append(priority_min)
    base += "ORDER BY m.priority ASC, m.id ASC"
    if limit:
        base += " LIMIT ?"
        params.append(limit)
    rows = conn.execute(base, params).fetchall()
    if mark_read and rows:
        ts = now()
        conn.executemany(
            "INSERT OR IGNORE INTO reads(agent_id, message_id, read_at) VALUES (?,?,?)",
            [(agent_id, r["id"], ts) for r in rows],
        )
    return rows


def _print_messages(rows: list[sqlite3.Row], as_json: bool) -> None:
    if as_json:
        data = []
        for r in rows:
            d = dict(r)
            if d.get("priority") is not None:
                d["priority"] = int(d["priority"])
            data.append(d)
        print(json.dumps(data, indent=2))
        return
    if not rows:
        return
    for r in rows:
        tgt = r["recipient"] or "ALL"
        ts = time.strftime("%H:%M:%S", time.localtime(r["created_at"]))
        thread = f" [thread:{r['thread_id']}]" if r["thread_id"] else ""
        p = r["priority"] if r["priority"] is not None else 3
        prio_labels = {1: "URGT", 2: "HIGH", 3: "NORM", 4: "LOW"}
        prio_tag = f" [{prio_labels.get(p, 'NORM')}]"
        ack_tag = ""
        try:
            if r["requires_ack"]:
                ack_tag = " [ACK]"
        except (KeyError, IndexError, TypeError):
            pass
        print(f"[{ts}] #{r['id']} {r['sender']} -> {tgt}{thread}{prio_tag}{ack_tag}")
        for line in r["body"].splitlines() or [""]:
            print(f"    {line}")


def cmd_recv(args) -> None:
    agent, conn = _resolve_agent(args)
    limit = args.limit
    if limit is not None and limit < 0:
        die("--limit must be a non-negative integer")
    if args.since is not None and args.since < 0:
        die("--since must be a non-negative timestamp")
    _validate_finite_float(args.wait, "wait")
    _validate_finite_float(args.since, "since")
    priority_min = getattr(args, "priority_min", None)
    if priority_min is not None and (priority_min < 1 or priority_min > 4):
        die("--priority-min must be 1-4")

    deadline = now() + args.wait if args.wait else None
    poll_interval = 0.5
    while True:
        cleanup_expired(conn)
        rows = _fetch_messages(
            conn, agent,
            unread_only=not args.all,
            since=args.since,
            limit=limit,
            mark_read=not args.peek,
            include_self=args.include_self,
            priority_min=priority_min,
        )
        if rows or not args.wait:
            _touch(conn, agent)
            conn.commit()
            _print_messages(rows, args.json)
            conn.close()
            return
        # waiting for new messages
        conn.commit()
        if now() >= deadline:
            _print_messages([], args.json)
            conn.close()
            return
        time.sleep(poll_interval)


def cmd_peek(args) -> None:
    """Show recent messages without marking them read; visible to all observers."""
    _, conn = _open(args)
    cleanup_expired(conn)
    conn.commit()
    limit = args.limit
    if limit <= 0:
        die("--limit must be a positive integer")
    if limit > 1000:
        limit = 1000
    rows = conn.execute(
        f"SELECT {MSG_COLS} FROM messages "
        "ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    conn.close()
    rows = list(reversed(rows))
    _print_messages(rows, args.json)


def cmd_thread(args) -> None:
    """Show all messages in a thread."""
    if not args.id or not args.id.strip():
        die("thread id must not be empty")
    if len(args.id) > MAX_THREAD_ID_LENGTH:
        die(f"--thread too long ({len(args.id)} chars, max {MAX_THREAD_ID_LENGTH})")
    _, conn = _open(args)
    cleanup_expired(conn)
    conn.commit()
    rows = conn.execute(
        f"SELECT {MSG_COLS} FROM messages "
        "WHERE thread_id = ? ORDER BY id ASC",
        (args.id,),
    ).fetchall()
    conn.close()
    if not rows:
        print(f"(no messages in thread '{args.id}')")
    else:
        _print_messages(rows, args.json)


def cmd_clear(args) -> None:
    name = project_name(args.project)
    path = db_path(name)
    if not path.exists():
        print("(nothing to clear)")
        return
    if not args.yes:
        die("refusing without --yes: this deletes the entire project database and all messages. pass --yes to confirm")
    # Remove the database and any WAL-related files
    for suffix in ("", "-wal", "-shm"):
        p = path.with_suffix(path.suffix + suffix)
        if p.exists():
            p.unlink()
    print(f"cleared {name} project database")


# ---------- task commands (phase 2) ----------

def _task_json(task: sqlite3.Row) -> dict:
    d = dict(task)
    if d.get("dependencies") and isinstance(d["dependencies"], str):
        try:
            d["dependencies"] = json.loads(d["dependencies"])
        except (json.JSONDecodeError, TypeError):
            pass
    return d


def cmd_task_create(args) -> None:
    _, conn = _open(args)
    title = args.title.strip()
    if not title:
        conn.close()
        die("task title must not be empty")
    ts = now()
    deps = json.dumps(args.depends_on) if args.depends_on else None
    cur = conn.execute(
        "INSERT INTO tasks(title, description, assigned_to, status, priority, dependencies, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (title, args.description, args.assigned_to, "planned", args.priority, deps, ts, ts),
    )
    conn.commit()
    tid = cur.lastrowid
    if args.depends_on:
        for dep_id in args.depends_on:
            conn.execute(
                "INSERT OR IGNORE INTO task_deps(task_id, depends_on) VALUES (?,?)",
                (tid, dep_id),
            )
    conn.commit()
    conn.close()
    if args.json:
        print(json.dumps({"id": tid, "title": title, "status": "planned"}, indent=2))
    else:
        print(f"task #{tid} created: {title} (planned)")


def cmd_task_list(args) -> None:
    _, conn = _open(args)
    status_filter = args.status
    assigned_filter = args.assigned_to
    query = "SELECT * FROM tasks"
    params = []
    conditions = []
    if status_filter:
        if status_filter not in TASK_VALID_STATUSES:
            conn.close()
            die(f"invalid status '{status_filter}' — must be one of: {', '.join(sorted(TASK_VALID_STATUSES))}")
        conditions.append("status = ?")
        params.append(status_filter)
    if assigned_filter:
        conditions.append("assigned_to = ?")
        params.append(assigned_filter)
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY priority ASC, created_at DESC"
    rows = conn.execute(query, params).fetchall()
    conn.close()
    if args.json:
        print(json.dumps([_task_json(r) for r in rows], indent=2))
        return
    if not rows:
        print("(no tasks)")
        return
    print(f"{'ID':<5} {'TITLE':<40} {'STATUS':<16} {'ASSIGNED':<20} {'PRIO':<5}")
    print("-" * 90)
    for r in rows:
        assigned = r["assigned_to"] or "-"
        status = r["status"]
        title = (r["title"][:37] + "...") if len(r["title"]) > 40 else r["title"]
        deps_str = ""
        raw_deps = r["dependencies"]
        if raw_deps:
            try:
                deps_list = json.loads(raw_deps) if isinstance(raw_deps, str) else raw_deps
                if deps_list:
                    deps_str = f" [deps: {','.join(str(d) for d in deps_list)}]"
            except (json.JSONDecodeError, TypeError):
                pass
        print(f"{r['id']:<5} {title:<40} {status:<16} {assigned:<20} {r['priority'] or 3:<5}{deps_str}")


def cmd_task_status(args) -> None:
    _, conn = _open(args)
    tid = args.task_id
    if tid <= 0:
        conn.close()
        die("task_id must be a positive integer")
    agent_id = getattr(args, "as_", None)
    agent_id = agent_id.strip() if agent_id else ""
    row = conn.execute("SELECT id, status, assigned_to FROM tasks WHERE id=?", (tid,)).fetchone()
    if not row:
        conn.close()
        die(f"task #{tid} not found")
    new_status = args.state
    validate_task_transition(row["status"], new_status)
    if agent_id and row["assigned_to"] and row["assigned_to"] != agent_id:
        conn.close()
        die(f"task #{tid} is assigned to '{row['assigned_to']}', not '{agent_id}'")
    ts = now()
    updates = {"status": new_status, "updated_at": ts}
    if new_status == "in_progress" and row["status"] != "in_progress":
        updates["claimed_at"] = ts
    if new_status == "done":
        updates["completed_at"] = ts
    set_clause = ", ".join(f"{k}=?" for k in updates)
    conn.execute(
        f"UPDATE tasks SET {set_clause} WHERE id=?",
        (*updates.values(), tid),
    )
    conn.commit()
    conn.close()
    label = f" ({agent_id})" if agent_id else ""
    print(f"task #{tid} status: {row['status']} -> {new_status}{label}")


def cmd_task_claim(args) -> None:
    """Claim a task by assigning self and setting status to in_progress."""
    _, conn = _open(args)
    tid = args.task_id
    if tid <= 0:
        conn.close()
        die("task_id must be a positive integer")
    agent_id = args.as_.strip()
    if not agent_id:
        conn.close()
        die("--as <agent-id> is required")
    row = conn.execute("SELECT id, status, assigned_to FROM tasks WHERE id=?", (tid,)).fetchone()
    if not row:
        conn.close()
        die(f"task #{tid} not found")
    if row["status"] == "done":
        conn.close()
        die(f"task #{tid} is already done")
    if row["assigned_to"] and row["assigned_to"] != agent_id:
        conn.close()
        die(f"task #{tid} already assigned to '{row['assigned_to']}'")
    validate_task_transition(row["status"], "in_progress")
    ts = now()
    conn.execute(
        "UPDATE tasks SET status='in_progress', assigned_to=?, claimed_at=?, updated_at=? WHERE id=?",
        (agent_id, ts, ts, tid),
    )
    conn.commit()
    conn.close()
    print(f"task #{tid} claimed by '{agent_id}' -> in_progress")


def cmd_task_complete(args) -> None:
    """Complete a task with an optional result description."""
    _, conn = _open(args)
    tid = args.task_id
    if tid <= 0:
        conn.close()
        die("task_id must be a positive integer")
    agent_id = getattr(args, "as_", None)
    if not agent_id or not agent_id.strip():
        conn.close()
        die("--as <agent-id> is required")
    agent_id = agent_id.strip()
    result = args.result
    row = conn.execute("SELECT id, status, assigned_to FROM tasks WHERE id=?", (tid,)).fetchone()
    if not row:
        conn.close()
        die(f"task #{tid} not found")
    if row["assigned_to"] and row["assigned_to"] != agent_id:
        conn.close()
        die(f"task #{tid} is assigned to '{row['assigned_to']}', not '{agent_id}'")
    validate_task_transition(row["status"], "done")
    ts = now()
    conn.execute(
        "UPDATE tasks SET status='done', result=?, completed_at=?, updated_at=? WHERE id=?",
        (result, ts, ts, tid),
    )
    conn.commit()
    conn.close()
    if result:
        print(f"task #{tid} completed by {agent_id}: {result}")
    else:
        print(f"task #{tid} completed by {agent_id}")


def _init_fts(conn: sqlite3.Connection) -> bool:
    """Initialize FTS5 virtual table and sync existing messages.

    Returns True if FTS5 is available and initialized.
    """
    try:
        already_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages_fts'"
        ).fetchone() is not None
        conn.execute(
            f"CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5("
            f"{MSG_COLS},"
            f"content=messages, content_rowid=id)"
        )
        conn.execute(
            "CREATE TRIGGER IF NOT EXISTS messages_fts_insert AFTER INSERT ON messages BEGIN"
            "  INSERT INTO messages_fts(rowid, id, sender, recipient, body, thread_id, created_at)"
            "  VALUES (new.rowid, new.id, new.sender, new.recipient, new.body, new.thread_id, new.created_at);"
            " END"
        )
        conn.execute(
            "CREATE TRIGGER IF NOT EXISTS messages_fts_delete AFTER DELETE ON messages BEGIN"
            "  DELETE FROM messages_fts WHERE rowid = old.id;"
            " END"
        )
        conn.execute(
            "CREATE TRIGGER IF NOT EXISTS messages_fts_update AFTER UPDATE ON messages BEGIN"
            "  DELETE FROM messages_fts WHERE rowid = old.id;"
            "  INSERT INTO messages_fts(rowid, id, sender, recipient, body, thread_id, created_at)"
            "  VALUES (new.rowid, new.id, new.sender, new.recipient, new.body, new.thread_id, new.created_at);"
            " END"
        )
        if not already_exists:
            conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
        conn.commit()
        return True
    except sqlite3.OperationalError:
        return False


def cmd_search(args) -> None:
    """Search messages by content."""
    query = args.query.strip() if args.query else ""
    if not query:
        die("search query is empty — provide a keyword to search for")
    raw_limit = args.limit
    if raw_limit is not None and raw_limit <= 0:
        die("--limit must be a positive integer")
    limit = min(raw_limit if raw_limit is not None else 50, 200)
    _, conn = _open(args)
    cleanup_expired(conn)
    conn.commit()
    fts_ready = _init_fts(conn)
    use_fts = args.fts or fts_ready
    if use_fts:
        try:
            rows = conn.execute(
                f"SELECT {MSG_COLS_M} "
                "FROM messages_fts JOIN messages m ON messages_fts.rowid = m.rowid "
                "WHERE messages_fts MATCH ? ORDER BY rank LIMIT ?",
                (query, limit),
            ).fetchall()
        except sqlite3.OperationalError:
            use_fts = False
    if not use_fts:
        rows = conn.execute(
            f"SELECT {MSG_COLS} FROM messages "
            "WHERE lower(body) LIKE ? ORDER BY created_at DESC LIMIT ?",
            (f"%{query.lower()}%", limit),
        ).fetchall()
    conn.close()
    if not rows:
        if args.json:
            print("[]")
        else:
            print(f"(no messages matching '{query}')")
    else:
        _print_messages(rows, args.json)


def cmd_stats(args) -> None:
    """Show bus statistics."""
    name, conn = _open(args)
    cleanup_expired(conn)
    conn.commit()

    # Count messages and threads
    msg_count = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    thread_count = conn.execute(
        "SELECT COUNT(DISTINCT thread_id) FROM messages WHERE thread_id IS NOT NULL"
    ).fetchone()[0]
    broadcast_count = conn.execute(
        "SELECT COUNT(*) FROM messages WHERE recipient IS NULL"
    ).fetchone()[0]
    direct_count = msg_count - broadcast_count

    # Priority distribution
    priority_dist = conn.execute(
        "SELECT priority, COUNT(*) FROM messages WHERE priority IS NOT NULL GROUP BY priority ORDER BY priority DESC"
    ).fetchall()
    priority_labels = {1: "URGENT", 2: "HIGH", 3: "NORMAL", 4: "LOW"}
    priority_stats = {}
    for row in priority_dist:
        label = priority_labels.get(row[0], f"P{row[0]}")
        priority_stats[label] = row[1]

    # Ack stats
    ack_required = conn.execute(
        "SELECT COUNT(*) FROM messages WHERE requires_ack = 1"
    ).fetchone()[0]
    acks_sent = conn.execute(
        "SELECT COUNT(*) FROM acknowledgments"
    ).fetchone()[0]
    pending_acks = ack_required - acks_sent if ack_required > acks_sent else 0

    # Count agents and their statuses
    agents = conn.execute("SELECT status, COUNT(*) FROM agents GROUP BY status").fetchall()
    agent_status = {row[0]: row[1] for row in agents}
    active_count = agent_status.get("active", 0)
    done_count = agent_status.get("done", 0)

    # Top senders
    top_senders = conn.execute(
        "SELECT sender, COUNT(*) as count FROM messages GROUP BY sender ORDER BY count DESC LIMIT 5"
    ).fetchall()

    # Task stats
    task_count = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    task_statuses = conn.execute(
        "SELECT status, COUNT(*) FROM tasks GROUP BY status"
    ).fetchall()
    task_status_dict = {row[0]: row[1] for row in task_statuses}
    task_blocked = task_status_dict.get("blocked", 0)
    task_done = task_status_dict.get("done", 0)

    conn.close()

    stats = {
        "project": name,
        "messages": msg_count,
        "direct_messages": direct_count,
        "broadcasts": broadcast_count,
        "threads": thread_count,
        "priority_distribution": priority_stats,
        "acks_required": ack_required,
        "acks_sent": acks_sent,
        "pending_acks": pending_acks,
        "agents_active": active_count,
        "agents_done": done_count,
        "tasks_total": task_count,
        "tasks_blocked": task_blocked,
        "tasks_done": task_done,
        "tasks_by_status": task_status_dict,
        "top_senders": [{"agent": row[0], "count": row[1]} for row in top_senders],
    }

    if args.json:
        print(json.dumps(stats, indent=2))
    else:
        print(f"Project: {stats['project']}")
        print(f"  Messages: {msg_count} total ({direct_count} direct + {broadcast_count} broadcast)")
        print(f"  Threads: {thread_count}")
        if priority_stats:
            ps = ", ".join(f"{k}={v}" for k, v in priority_stats.items())
            print(f"  Priority: {ps}")
        print(f"  Acks: {acks_sent} sent, {pending_acks} pending")
        print(f"  Agents: {active_count} active, {done_count} done")
        if task_count > 0:
            task_summary = ", ".join(f"{k}={v}" for k, v in task_status_dict.items())
            print(f"  Tasks: {task_count} total ({task_summary})")
        if top_senders:
            print("  Top senders:")
            for sender, count in top_senders:
                print(f"    {sender}: {count} messages")


def cmd_wait(args) -> None:
    """Block until N messages exist for agent, or timeout."""
    if args.count <= 0:
        die("--count must be a positive integer")
    if args.timeout < 0:
        die("--timeout must be a non-negative number of seconds")
    _validate_finite_float(args.timeout, "timeout")
    since = getattr(args, "since", None)
    if since is not None and since < 0:
        die("--since must be a non-negative timestamp")
    _validate_finite_float(since, "since")
    agent, conn = _resolve_agent(args)
    deadline = now() + args.timeout
    while True:
        cleanup_expired(conn)
        conn.commit()
        rows = _fetch_messages(conn, agent, unread_only=True, since=since,
                               limit=None, mark_read=False)
        if len(rows) >= args.count:
            conn.close()
            print(f"ok: {len(rows)} unread")
            return
        if now() >= deadline:
            conn.close()
            die(f"timeout: only {len(rows)} unread (wanted {args.count})", code=2)
        time.sleep(0.5)


def cmd_ack(args) -> None:
    """Acknowledge receipt of a message."""
    agent, conn = _resolve_agent(args)
    mid = args.message_id
    if mid <= 0:
        conn.close()
        die("message_id must be a positive integer")
    # Verify message exists
    row = conn.execute("SELECT id FROM messages WHERE id=?", (mid,)).fetchone()
    if not row:
        conn.close()
        die(f"message #{mid} not found")
    ts = now()
    conn.execute(
        "INSERT OR IGNORE INTO acknowledgments(message_id, agent_id, acked_at) VALUES (?,?,?)",
        (mid, agent, ts),
    )
    _touch(conn, agent)
    conn.commit()
    conn.close()
    print(f"acknowledged message #{mid}")


def cmd_pending_acks(args) -> None:
    """Show messages sent TO this agent that requested acknowledgment but haven't been acked yet."""
    agent, conn = _resolve_agent(args)
    rows = conn.execute(
        f"SELECT {MSG_COLS_M} "
        "FROM messages m "
        "WHERE m.requires_ack = 1 "
        "AND m.recipient = ? "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM acknowledgments a "
        "  WHERE a.message_id = m.id AND a.agent_id = ?"
        ") "
        "ORDER BY m.created_at ASC",
        (agent, agent),
    ).fetchall()
    conn.close()
    if args.json:
        print(json.dumps([dict(r) for r in rows], indent=2))
    elif not rows:
        print("(no pending acknowledgments)")
    else:
        print(f"Pending acknowledgments for '{agent}':")
        _print_messages(rows, False)


def cmd_heartbeat(args) -> None:
    """Send a heartbeat to keep agent registration alive and healthy."""
    agent, conn = _resolve_agent(args)
    status = getattr(args, "status", None)
    if status and status not in ("active", "working", "idle", "error"):
        conn.close()
        die("--status must be one of: active, working, idle, error")
    ts = now()
    conn.execute("UPDATE agents SET last_seen=?, status=? WHERE id=?",
                 (ts, status if status else "active", agent))
    conn.commit()
    conn.close()
    print(f"heartbeat '{agent}' -> {status if status else 'active'} at {ts:.3f}")


def cmd_heartbeat_check(args) -> None:
    """Check for agents that missed too many heartbeats (stale/unhealthy)."""
    _, conn = _open(args)
    grace = args.grace
    if grace <= 0:
        conn.close()
        die("--grace must be a positive number of seconds")
    threshold = now() - grace
    stale = conn.execute(
        "SELECT id, status, last_seen FROM agents WHERE last_seen < ? ORDER BY last_seen",
        (threshold,),
    ).fetchall()
    conn.close()
    if args.json:
        print(json.dumps([dict(r) for r in stale], indent=2))
        return
    if not stale:
        print("all agents healthy (no stale heartbeats)")
        return
    print(f"Stale agents (last_seen > {grace}s ago):")
    for r in stale:
        age = int(now() - r["last_seen"])
        print(f"  {r['id']:<20} status={r['status']:<10} last_seen={age}s ago")


# ---------- arg parsing ----------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="a2a",
        description="agent-to-agent peer messaging over SQLite",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent("""\
            Project layout:
              ~/.a2a/{project}/database.db    one db per project

            Project resolution:
              --project NAME  >  $A2A_PROJECT  >  basename($PWD)

            Quick start:
              a2a init
              a2a register alice --role researcher
              a2a register bob   --role critic
              a2a send bob "hi"     --from alice
              a2a recv --as bob --wait 10
              a2a thread <id>                    # thread view (v1.1)
              a2a search <query>    --json      # search bus (FTS5 + LIKE fallback)
              a2a stats            --json       # bus statistics (v1.1)

            Message ordering:
              recv delivers unread messages by priority (1=URGENT, 2=HIGH,
              3=NORMAL, 4=LOW), then insertion id (FIFO within a priority level).
              thread and peek order by insertion id (oldest first).
        """),
    )
    p.add_argument("--project", help="project name (overrides $A2A_PROJECT and cwd)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="create project database")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("project", help="show resolved project info")
    s.set_defaults(func=cmd_project)

    s = sub.add_parser("register", help="register an agent")
    s.add_argument("id")
    s.add_argument("--role")
    s.add_argument("--prompt", help="initial customization prompt")
    s.add_argument("--cli", help="cli being used (claude/opencode/pi/...)")
    s.add_argument("--pid", type=int)
    s.add_argument("--upsert", action="store_true",
                   help="update if already registered")
    s.set_defaults(func=cmd_register)

    s = sub.add_parser("unregister", help="remove an agent")
    s.add_argument("id")
    s.set_defaults(func=cmd_unregister)

    s = sub.add_parser("list", help="list agents")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("status", help="update agent status")
    s.add_argument("state", choices=["active", "idle", "done", "blocked"])
    s.add_argument("--as", dest="as_", required=True)
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("send", help="send a message")
    s.add_argument("to", help="recipient agent id, or 'all' for broadcast")
    s.add_argument("body", help="message body, or '-' to read from stdin")
    s.add_argument("--from", dest="from_", required=True)
    s.add_argument("--thread", help="optional thread/topic id")
    s.add_argument("--ttl", type=int, help="message expires after N seconds (default: never)")
    s.add_argument("--priority", type=int, default=3, choices=[1, 2, 3, 4],
                   help="priority: 1=URGENT, 2=HIGH, 3=NORMAL, 4=LOW (default: 3)")
    s.add_argument("--require-ack", action="store_true",
                   help="require acknowledgment from recipient (creates an ACK obligation)")
    s.add_argument("--json", action="store_true", help="output as JSON")
    s.set_defaults(func=cmd_send)

    s = sub.add_parser("recv", help="receive messages (priority 1 first, then insertion id)",
                       description="Receive unread messages ordered by priority (1=URGENT first), then insertion id (FIFO within a priority level).")
    s.add_argument("--as", dest="as_", required=True)
    s.add_argument("--wait", type=float, default=0,
                   help="block up to N seconds for at least one message")
    s.add_argument("--limit", type=int, default=0)
    s.add_argument("--since", type=float)
    s.add_argument("--all", action="store_true",
                   help="include already-read messages")
    s.add_argument("--include-self", action="store_true",
                   help="include messages sent by this agent")
    s.add_argument("--peek", action="store_true",
                   help="do not mark as read")
    s.add_argument("--priority-min", type=int, default=None, choices=[1, 2, 3, 4],
                   help="min priority: 1=URGENT, 2=HIGH, 3=NORMAL, 4=LOW (shows >= this level)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_recv)

    s = sub.add_parser("peek", help="show recent messages (no read-tracking)",
                       description="Show recent messages oldest first, ordered by insertion id.")
    s.add_argument("--limit", type=int, default=20)
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_peek)

    s = sub.add_parser("thread", help="show all messages in a thread",
                       description="Show all messages in a thread, ordered by insertion id (oldest first).")
    s.add_argument("id", help="thread id")
    s.add_argument("--json", action="store_true", help="output as JSON")
    s.set_defaults(func=cmd_thread)

    s = sub.add_parser("search", help="search messages by content")
    s.add_argument("query", help="search query (FTS5 syntax or substring)")
    s.add_argument("--limit", type=int, default=50, help="max results (default: 50)")
    s.add_argument("--json", action="store_true", help="output as JSON")
    s.add_argument("--fts", action="store_true", help="force FTS5 full-text search")
    s.set_defaults(func=cmd_search)

    s = sub.add_parser("stats", help="show bus statistics")
    s.add_argument("--json", action="store_true", help="output as JSON")
    s.set_defaults(func=cmd_stats)

    s = sub.add_parser("wait", help="block until N unread messages or timeout")
    s.add_argument("--as", dest="as_", required=True)
    s.add_argument("--count", type=int, default=1)
    s.add_argument("--timeout", type=float, default=60)
    s.add_argument("--since", type=float, help="only count messages after this Unix timestamp")
    s.set_defaults(func=cmd_wait)

    s = sub.add_parser("ack", help="acknowledge receipt of a message")
    s.add_argument("message_id", type=int, help="message id to acknowledge")
    s.add_argument("--as", dest="as_", required=True)
    s.set_defaults(func=cmd_ack)

    s = sub.add_parser("pending-acks", help="show messages requiring ack")
    s.add_argument("--as", dest="as_", required=True)
    s.add_argument("--json", action="store_true", help="output as JSON")
    s.set_defaults(func=cmd_pending_acks)

    # ---- task commands (phase 2) ----
    s = sub.add_parser("task-create", help="create a new task")
    s.add_argument("title", help="task title")
    s.add_argument("--description", help="task description")
    s.add_argument("--assigned-to", dest="assigned_to", help="assign to agent")
    s.add_argument("--priority", type=int, default=3, choices=[1, 2, 3, 4],
                   help="priority: 1=highest, 4=lowest (default: 3)")
    s.add_argument("--depends-on", nargs="*", type=int, default=None,
                   help="task IDs this task depends on")
    s.add_argument("--json", action="store_true", help="output as JSON")
    s.set_defaults(func=cmd_task_create)

    s = sub.add_parser("task-list", help="list tasks")
    s.add_argument("--status", choices=sorted(TASK_VALID_STATUSES), help="filter by status")
    s.add_argument("--assigned-to", dest="assigned_to", help="filter by assigned agent")
    s.add_argument("--json", action="store_true", help="output as JSON")
    s.set_defaults(func=cmd_task_list)

    s = sub.add_parser("task-status", help="update task status with state machine validation")
    s.add_argument("task_id", type=int, help="task id")
    s.add_argument("state", choices=sorted(TASK_VALID_STATUSES), help="new status")
    s.add_argument("--as", dest="as_", help="your agent id (validates assignment)")
    s.set_defaults(func=cmd_task_status)

    s = sub.add_parser("task-claim", help="claim a task (assign self, set in_progress)")
    s.add_argument("task_id", type=int, help="task id")
    s.add_argument("--as", dest="as_", required=True, help="your agent id")
    s.set_defaults(func=cmd_task_claim)

    s = sub.add_parser("task-complete", help="complete a task with result")
    s.add_argument("task_id", type=int, help="task id")
    s.add_argument("--result", help="result description")
    s.add_argument("--as", dest="as_", required=True, help="your agent id")
    s.set_defaults(func=cmd_task_complete)

    s = sub.add_parser("heartbeat", help="send a heartbeat to keep agent alive")
    s.add_argument("--as", dest="as_", required=True)
    s.add_argument("--status", choices=["active", "working", "idle", "error"],
                   help="optional status update with heartbeat")
    s.set_defaults(func=cmd_heartbeat)

    s = sub.add_parser("heartbeat-check", help="check for stale/unhealthy agents")
    s.add_argument("--grace", type=float, default=120,
                   help="seconds since last_seen to consider stale (default: 120)")
    s.add_argument("--json", action="store_true", help="output as JSON")
    s.set_defaults(func=cmd_heartbeat_check)

    s = sub.add_parser("clear", help="delete the project database")
    s.add_argument("--yes", action="store_true")
    s.set_defaults(func=cmd_clear)

    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
