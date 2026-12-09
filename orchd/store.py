"""SQLite state: one row per task, plus the messages exchanged about it."""
import os
import hashlib
import sqlite3
import json
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .file_lock import try_lock

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks(
    id TEXT PRIMARY KEY,
    repo TEXT NOT NULL,
    repo_path TEXT NOT NULL,
    title TEXT NOT NULL,
    instructions TEXT NOT NULL,
    done_when TEXT NOT NULL,
    orch_thread TEXT NOT NULL,
    codex_bin TEXT NOT NULL,
    base TEXT,
    branch TEXT,
    worktree TEXT,
    socket TEXT,
    job_id TEXT,
    session_id TEXT,
    status TEXT NOT NULL,
    note TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS workflow_runs(
    id TEXT PRIMARY KEY, request_id INTEGER NOT NULL, parent_run_id TEXT UNIQUE,
    orch_thread TEXT NOT NULL, idempotency_key TEXT NOT NULL,
    plan BLOB NOT NULL, plan_digest TEXT NOT NULL, origin TEXT NOT NULL,
    state TEXT NOT NULL, step_index INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 1, note TEXT,
    created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS workflow_run_root_request ON workflow_runs(request_id) WHERE parent_run_id IS NULL;
CREATE TABLE IF NOT EXISTS workflow_run_attempts(
    id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES workflow_runs(id),
    step_index INTEGER NOT NULL, role TEXT NOT NULL,
    task_id TEXT NOT NULL UNIQUE, state TEXT NOT NULL,
    spec BLOB NOT NULL, output BLOB, output_digest TEXT,
    report_id INTEGER, lock_id INTEGER, note TEXT,
    UNIQUE(run_id, step_index, role)
);
CREATE TABLE IF NOT EXISTS workflow_run_events(
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
    kind TEXT NOT NULL, task_id TEXT, source_message_id INTEGER,
    body TEXT NOT NULL, created_at REAL NOT NULL,
    UNIQUE(run_id, kind, source_message_id)
);
CREATE TABLE IF NOT EXISTS interface_orch_successors(
    old_orch TEXT PRIMARY KEY, current_orch TEXT NOT NULL
);
-- Durable external interface tables; no changes to Entry/intake schemas.
CREATE TABLE IF NOT EXISTS interfaces(
    id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, orch_id TEXT NOT NULL,
    token_hash TEXT NOT NULL, expires_at REAL NOT NULL, idle_seconds INTEGER NOT NULL,
    disabled INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS interface_requests(
    id INTEGER PRIMARY KEY AUTOINCREMENT, interface_id TEXT NOT NULL, orch_id TEXT NOT NULL,
    conversation TEXT NOT NULL, request_key TEXT NOT NULL, body TEXT NOT NULL,
    created_at REAL NOT NULL, wake_at REAL, wake_error TEXT, reply TEXT, ack_at REAL,
    wake_attempts INTEGER NOT NULL DEFAULT 0, wake_due_at REAL NOT NULL DEFAULT 0,
    UNIQUE(interface_id, conversation, request_key)
);
CREATE INDEX IF NOT EXISTS interface_request_owner ON interface_requests(orch_id, id) WHERE reply IS NULL;
CREATE INDEX IF NOT EXISTS interface_reply_route ON interface_requests(interface_id, conversation, id) WHERE reply IS NOT NULL AND ack_at IS NULL;
CREATE INDEX IF NOT EXISTS interface_wake_due ON interface_requests(wake_due_at, id) WHERE wake_at IS NULL AND reply IS NULL;
CREATE TABLE IF NOT EXISTS goals(
    id TEXT PRIMARY KEY,
    repo TEXT NOT NULL,
    type TEXT NOT NULL DEFAULT 'goal' CHECK(type IN ('goal','continuous')),
    intent TEXT NOT NULL DEFAULT '',
    pg TEXT NOT NULL DEFAULT '',
    sprint_goal TEXT NOT NULL DEFAULT '',
    sprint_start TEXT,
    sprint_end TEXT,
    done_when TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    authority TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','waiting','paused','done')),
    ball TEXT NOT NULL DEFAULT '',
    blocker TEXT NOT NULL DEFAULT '',
    follow_up_date TEXT,
    source TEXT NOT NULL DEFAULT '',
    last_confirmed_date TEXT,
    companies TEXT NOT NULL DEFAULT '[]',
    plan TEXT NOT NULL DEFAULT '',
    v REAL CHECK(v BETWEEN 0 AND 10),
    j INTEGER NOT NULL DEFAULT 1 CHECK(j IN (1,2,3,5,8)),
    deadline TEXT,
    last_progress_date TEXT,
    waiting_nat_since TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS goal_history(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    goal_id TEXT NOT NULL REFERENCES goals(id),
    actor TEXT NOT NULL,
    created_at REAL NOT NULL,
    changes TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS goal_history_goal ON goal_history(goal_id, id);
CREATE TABLE IF NOT EXISTS goal_issues(
    goal_id TEXT NOT NULL REFERENCES goals(id),
    issue_ref TEXT NOT NULL,
    position INTEGER NOT NULL CHECK(position >= 0),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    removed_at REAL,
    PRIMARY KEY(goal_id, issue_ref)
);
CREATE INDEX IF NOT EXISTS goal_issues_active_order
    ON goal_issues(goal_id, removed_at, position, issue_ref);
CREATE TABLE IF NOT EXISTS worker_deliveries(
    id TEXT PRIMARY KEY, task_id TEXT NOT NULL, generation TEXT NOT NULL,
    thread_id TEXT NOT NULL, turn_id TEXT, message_ids TEXT NOT NULL,
    state TEXT NOT NULL, error TEXT, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS worker_viewers(
    task_id TEXT NOT NULL, generation TEXT NOT NULL, identity TEXT NOT NULL,
    PRIMARY KEY(task_id, generation, identity)
);
CREATE TABLE IF NOT EXISTS messages(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    kind TEXT NOT NULL,
    body TEXT NOT NULL,
    evidence TEXT,
    wake_error TEXT,
    created_at REAL NOT NULL,
    read_at REAL
);
CREATE TABLE IF NOT EXISTS orchs(
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    model TEXT,
    socket TEXT,
    session_id TEXT,
    job_id TEXT,
    created_at REAL NOT NULL,
    stopped_at REAL
);
CREATE TABLE IF NOT EXISTS entries(
    id TEXT PRIMARY KEY,
    orch_id TEXT NOT NULL,
    thread_id TEXT,
    bound_at REAL NOT NULL,
    thread_seen_at REAL
);
CREATE TABLE IF NOT EXISTS entry_messages(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id TEXT NOT NULL REFERENCES entries(id),
    orch_id TEXT NOT NULL,
    direction TEXT NOT NULL,
    kind TEXT NOT NULL,
    body TEXT NOT NULL,
    body_bytes INTEGER NOT NULL,
    body_sha256 TEXT NOT NULL,
    wire_text TEXT,
    source_raw TEXT,
    source_turn TEXT,
    source_thread TEXT,
    source_item_id TEXT,
    task_id TEXT,
    source_message_id INTEGER,
    reply_to INTEGER,
    question_state TEXT,
    delivery TEXT NOT NULL,
    delivery_error TEXT,
    recipient TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    delivered_at REAL,
    read_at REAL
);
CREATE TABLE IF NOT EXISTS entry_message_tags(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id INTEGER NOT NULL REFERENCES entry_messages(id),
    old_ref TEXT,
    issue_ref TEXT,
    actor TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS entry_question_history(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    question_id INTEGER NOT NULL REFERENCES entry_messages(id),
    version INTEGER NOT NULL DEFAULT 1,
    from_state TEXT,
    to_state TEXT NOT NULL,
    actor TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    original_orch_id TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS entry_question_history_question ON entry_question_history(question_id, id);
CREATE TABLE IF NOT EXISTS entry_answer_submissions(
    entry_id TEXT NOT NULL REFERENCES entries(id),
    idempotency_key TEXT NOT NULL,
    question_id INTEGER NOT NULL REFERENCES entry_messages(id),
    version INTEGER NOT NULL,
    reply_id INTEGER NOT NULL REFERENCES entry_messages(id),
    PRIMARY KEY(entry_id, idempotency_key)
);
CREATE TABLE IF NOT EXISTS intake_log(
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    ref TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS intake_events(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_id TEXT NOT NULL UNIQUE,
    version INTEGER NOT NULL,
    provider TEXT NOT NULL,
    account TEXT NOT NULL,
    company TEXT NOT NULL,
    event_id TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    thread_ref TEXT,
    source_time REAL NOT NULL,
    received_at REAL NOT NULL,
    producer TEXT NOT NULL,
    summary TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    owner_orch TEXT,
    state TEXT NOT NULL DEFAULT 'received',
    acked_at REAL,
    acked_by TEXT,
    classification TEXT,
    level TEXT,
    todo_id TEXT,
    issue_ref TEXT,
    project TEXT,
    excluded_at REAL,
    excluded_by TEXT,
    exclusion_reason TEXT,
    exclusion_rule_version TEXT,
    UNIQUE(provider, account, event_id)
);
CREATE TABLE IF NOT EXISTS intake_drafts(
    draft_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    receipt_id TEXT,
    provider TEXT NOT NULL,
    sender TEXT NOT NULL,
    target TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    level TEXT NOT NULL,
    template TEXT,
    summary TEXT NOT NULL,
    body TEXT NOT NULL,
    body_sha256 TEXT NOT NULL,
    expires_at REAL NOT NULL,
    state TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    connector_receipt_id TEXT,
    outcome_detail TEXT,
    PRIMARY KEY(draft_id, version)
);
CREATE TABLE IF NOT EXISTS intake_approvals(
    approval_id TEXT PRIMARY KEY,
    draft_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    body_sha256 TEXT NOT NULL,
    sender TEXT NOT NULL,
    target TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    expires_at REAL NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    actor TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS intake_content(
    receipt_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    text TEXT,
    unavailable_reason TEXT,
    text_sha256 TEXT,
    text_bytes INTEGER NOT NULL DEFAULT 0,
    attachments TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS intake_suggestions(
    receipt_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    suggestion_sha256 TEXT NOT NULL,
    urgency TEXT NOT NULL,
    body TEXT NOT NULL,
    producer TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY(receipt_id, revision)
);
CREATE TABLE IF NOT EXISTS intake_notifications(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_id TEXT NOT NULL,
    owner_orch TEXT NOT NULL,
    urgency TEXT NOT NULL DEFAULT 'normal',
    state TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    due_at REAL NOT NULL,
    delivered_at REAL,
    error TEXT,
    created_at REAL NOT NULL,
    UNIQUE(receipt_id, owner_orch)
);
CREATE TABLE IF NOT EXISTS intake_decisions(
    decision_id TEXT PRIMARY KEY,
    receipt_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    action TEXT NOT NULL,
    actor TEXT NOT NULL,
    owner_orch TEXT NOT NULL,
    reason TEXT NOT NULL,
    goal_id TEXT,
    goal_na_reason TEXT,
    issue_ref TEXT,
    issue_na_reason TEXT,
    task_id TEXT,
    question_id INTEGER,
    approval TEXT,
    external_receipt TEXT,
    state TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    created_at REAL NOT NULL,
    completed_at REAL
);
CREATE INDEX IF NOT EXISTS intake_decisions_receipt ON intake_decisions(receipt_id, created_at);
-- Delivery checks (#119): one immutable row per preflight or pre-PR check run.
CREATE TABLE IF NOT EXISTS check_runs(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    kind TEXT NOT NULL CHECK(kind IN ('preflight','pr')),
    hub TEXT NOT NULL,
    hub_commit TEXT NOT NULL,
    definition_sha256 TEXT NOT NULL,
    argv TEXT NOT NULL,
    cwd TEXT NOT NULL,
    namespace TEXT NOT NULL,
    base_sha TEXT,
    head_sha TEXT,
    exit_code INTEGER,
    passed INTEGER NOT NULL CHECK(passed IN (0,1)),
    output TEXT NOT NULL,
    started_at REAL NOT NULL,
    duration REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS check_runs_task ON check_runs(task_id, id);
"""

# Columns added after v1. Nullable so old rows and old code keep working against the same DB.
TASK_COLUMNS = ("goal_id TEXT REFERENCES goals(id)", "goal_critical INTEGER CHECK(goal_critical IN (0,1))",
                "model TEXT", "model_reason TEXT", "group_id TEXT", "task_type TEXT", "rework_of TEXT",
                "auto_model INTEGER NOT NULL DEFAULT 0", "auto_retry_count INTEGER NOT NULL DEFAULT 0",
                "found_by TEXT", "outcome TEXT", "rating INTEGER",
                "verify TEXT", "manual_checks TEXT", "verifies TEXT",
                "backend TEXT NOT NULL DEFAULT 'exec'", "generation TEXT", "endpoint TEXT",
                "control_endpoint TEXT", "supervisor_identity TEXT", "server_identity TEXT",
                "active_turn TEXT", "turn_state TEXT", "last_completed_turn TEXT", "base_branch TEXT",
                "remote_branch TEXT", "remote_repo TEXT")
MESSAGE_COLUMNS = ("recipient_orch TEXT", "notice_error TEXT", "notice_recipient TEXT",
                   "entry_reply_id INTEGER REFERENCES entry_messages(id)")
ORCH_COLUMNS = ("first_seen_dead REAL", "last_verified_dead REAL", "archived_at REAL", "codex_probe TEXT", "prune_requested_at REAL")
SUBMISSION_COLUMNS = ("body_sha256 TEXT",)
# entry_messages columns a DB created from an early #37 draft lacks (nullable: ALTER cannot add NOT NULL).
ENTRY_MESSAGE_COLUMNS = ("body_bytes INTEGER", "body_sha256 TEXT", "wire_text TEXT", "source_thread TEXT",
                         "source_item_id TEXT", "source_raw TEXT", "source_turn TEXT",
                         "version INTEGER NOT NULL DEFAULT 1", "supersedes INTEGER REFERENCES entry_messages(id)",
                         "superseded_by INTEGER REFERENCES entry_messages(id)", "revisit_at REAL",
                         "note TEXT", "reason TEXT", "queue_order INTEGER", "notified_at REAL", "issue_ref TEXT",
                         "original_orch_id TEXT")

# Message kinds the Orch reads in its inbox; the rest (dispatch, answer, close, usage) are the event log.
ORCH_KINDS = ("ack", "progress", "report", "question", "adopt", "task_question_answer", "question_dismissed")

# starting -> running -> acked -> done|blocked|question -> closed; failed if launch breaks.
OPEN = ("starting", "running", "acked", "done", "blocked", "question", "failed")


def home():
    return Path(os.environ.get("ORCHD_HOME", Path.home() / ".local/share/orchd"))


def connect(path=None):
    path = Path(path or home() / "orchd.db")
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=30, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    try:
        con.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
        have = {r["name"] for r in con.execute("PRAGMA table_info(tasks)")}
        for column in TASK_COLUMNS:
            if column.split()[0] not in have:
                con.execute(f"ALTER TABLE tasks ADD COLUMN {column}")
        for table, columns in (("intake_content", ("unavailable_reason TEXT", "channel_metadata TEXT NOT NULL DEFAULT '{}'")),
                               ("intake_drafts", ("payload_json TEXT", "payload_hash TEXT")),
                               ("intake_approvals", ("payload_hash TEXT", "entry_answer_ref INTEGER REFERENCES entry_messages(id)")),
                               ("messages", MESSAGE_COLUMNS), ("entry_messages", ENTRY_MESSAGE_COLUMNS),
                               ("entry_question_history", ("original_orch_id TEXT",)),
                               ("interface_requests", ("interim TEXT", "interim_ack_at REAL", "dismissed_at REAL", "dismiss_reason TEXT", "dismiss_ack_at REAL")),
                               ("orchs", ORCH_COLUMNS), ("entry_answer_submissions", SUBMISSION_COLUMNS),
                               ("intake_events", ("excluded_at REAL", "excluded_by TEXT",
                                                  "exclusion_reason TEXT", "exclusion_rule_version TEXT"))):
            have = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
            for column in columns:
                if column.split()[0] not in have:
                    con.execute(f"ALTER TABLE {table} ADD COLUMN {column}")
        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS task_remote_branch ON tasks(remote_repo, remote_branch) "
                    "WHERE remote_branch IS NOT NULL")
        # After the columns exist: on an early-draft DB this index would fail inside SCHEMA.
        con.execute("CREATE INDEX IF NOT EXISTS interface_interim_route ON interface_requests(interface_id, conversation, id) "
                    "WHERE interim IS NOT NULL AND interim_ack_at IS NULL")
        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS entry_messages_source ON entry_messages(source_thread, source_item_id)")
        con.commit()
    except BaseException:
        con.rollback()
        con.close()
        raise
    return con


class DatabaseUnavailable(Exception):
    """connect_readonly found no usable database; the message says what to do."""


def connect_readonly(path=None):
    """Return a read-only in-memory snapshot; never create or change files beside the source or take its write
    lock. A missing or older-than-this-orchd database raises DatabaseUnavailable instead of being created or
    migrated; run any other orchd command to migrate it. The private temporary DB/WAL copy is removed before return."""
    path = Path(path or home() / "orchd.db")
    if not path.is_file():
        raise DatabaseUnavailable(f"no database at {path}; nothing was created")
    # Never let SQLite open the source: mode=ro can create or rewrite SHM, and immutable ignores committed WAL.
    # Reuse the stable DB+WAL copy used by stats, then detach an in-memory connection from its temporary files.
    from .stats import open_snapshot, SnapshotError
    con = None
    try:
        with open_snapshot(path) as snapshot:
            con = sqlite3.connect(":memory:")
            snapshot.con.backup(con)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only=ON")
        have = {r["name"] for r in con.execute("PRAGMA table_info(tasks)")}
    except (sqlite3.Error, OSError, SnapshotError) as error:
        if con is not None:
            con.close()
        raise DatabaseUnavailable(f"cannot read {path} read-only: {error}") from None
    missing = [name for name in ("id", "status", "note", "worktree", *(c.split()[0] for c in TASK_COLUMNS))
               if name not in have]
    if not have or missing:
        con.close()
        raise DatabaseUnavailable(f"database {path} is older than this orchd (tasks columns missing: "
                                  f"{', '.join(missing) or 'whole table'}); it was not changed. Run any other "
                                  "orchd command (for example `orchd list`) to migrate it, then retry.")
    return con


@contextmanager
def task_delivery(con, task_ids, timeout=65):
    """Cross-process task locks for ownership changes and transport, never a SQLite write lock.

    Ordered batches cannot deadlock. The wait is bounded; process exit releases the locks. Keep lock files
    (unlinking a file while another process waits on it would create two independent locks).
    """
    database = con.execute("PRAGMA database_list").fetchone()[2]
    if not database:
        raise ValueError("task delivery requires a file-backed database")
    directory = Path(database).resolve().with_name(Path(database).name + ".delivery-locks")
    directory.mkdir(exist_ok=True)
    handles = []
    deadline = time.monotonic() + timeout
    try:
        for task_id in sorted(set(task_ids)):
            handle = open(directory / hashlib.sha256(task_id.encode()).hexdigest(), "a")
            handles.append(handle)
            while True:
                try:
                    try_lock(handle)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("task delivery busy; retry after the current notification")
                    time.sleep(0.01)
        yield
    finally:
        for handle in reversed(handles):
            handle.close()


class AdoptionMoves(list):
    """Move tuples plus the registry snapshots validated against the runtime probe."""
    def __init__(self, target, owners, in_transaction=None):
        super().__init__()
        self.in_transaction = in_transaction  # run inside the move's write transaction; its error rolls back
        self.target = dict(target)
        self.owners = {owner: dict(row) if row is not None else None for owner, row in owners.items()}


def new_task_id():
    return uuid.uuid4().hex[:8]


def create_task(con, **fields):
    now = time.time()
    fields.setdefault("status", "starting")
    fields.update(created_at=now, updated_at=now)
    cols = ",".join(fields)
    con.execute(f"INSERT INTO tasks({cols}) VALUES({','.join('?' * len(fields))})", tuple(fields.values()))
    return get_task(con, fields["id"])


def update_task(con, task_id, **fields):
    fields["updated_at"] = time.time()
    sets = ",".join(f"{k}=?" for k in fields)
    con.execute(f"UPDATE tasks SET {sets} WHERE id=?", (*fields.values(), task_id))


def get_task(con, task_id):
    row = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row is None:
        raise KeyError(f"unknown task {task_id}")
    return row


def open_tasks(con):
    marks = ",".join("?" * len(OPEN))
    return con.execute(f"SELECT * FROM tasks WHERE status IN ({marks}) ORDER BY created_at,id", OPEN).fetchall()


def get_orch(con, orch_id):
    return con.execute("SELECT * FROM orchs WHERE id=?", (orch_id,)).fetchone()


def orch_prune_reserved(orch):
    return (orch["prune_requested_at"] is not None
            or (orch["stopped_at"] is not None and orch["archived_at"] is not None))


def list_orchs(con):
    """Registry inventory including owners with zero open tasks; no writes."""
    marks = ",".join("?" * len(OPEN))
    return con.execute(
        "SELECT o.*,COUNT(t.id) AS open_task_count "
        "FROM orchs o LEFT JOIN tasks t ON t.orch_thread=o.id "
        f"AND t.status IN ({marks}) GROUP BY o.id ORDER BY o.created_at,o.id", OPEN).fetchall()


def known_job_ids(con):
    """Registered Orchs and historical workers must not be called unidentified sessions."""
    return {r[0] for r in con.execute(
        "SELECT job_id FROM orchs UNION SELECT job_id FROM tasks") if r[0]}


def register_orch(con, id, kind, model=None, socket=None, session_id=None, job_id=None):
    con.execute("INSERT OR IGNORE INTO orchs(id,kind,model,socket,session_id,job_id,created_at) "
                "VALUES(?,?,?,?,?,?,?)", (id, kind, model, socket, session_id, job_id, time.time()))
    return get_orch(con, id)


def stop_orch(con, orch_id):
    con.execute("UPDATE orchs SET stopped_at=? WHERE id=?", (time.time(), orch_id))


def add_message(con, task_id, kind, body, evidence=None, *, entry_reply_id=None):
    cur = con.execute("INSERT INTO messages(task_id,kind,body,evidence,created_at,entry_reply_id) VALUES(?,?,?,?,?,?)",
                      (task_id, kind, body, evidence, time.time(), entry_reply_id))
    return cur.lastrowid


def unread_for_thread(con, thread):
    return con.execute(
        "SELECT m.*, t.repo, t.title, t.status, t.model, t.model_reason, t.group_id FROM messages m JOIN tasks t ON t.id=m.task_id "
        f"WHERE t.orch_thread=? AND m.read_at IS NULL AND m.kind IN ({','.join('?' * len(ORCH_KINDS))}) "
        "ORDER BY m.id", (thread, *ORCH_KINDS)).fetchall()


def notification_delivery(con, task_id):
    """Public inbox metadata only: never read/return body, evidence or raw errors.

An error prefix can contain private text too. Return only a known built-in
exception class name (including queue subprocess errors), otherwise 'unknown'.
"""
    import builtins
    import subprocess

    marks = ','.join('?' * len(ORCH_KINDS))
    where = f"task_id=? AND read_at IS NULL AND kind IN ({marks})"
    counts = con.execute(
        f"SELECT COUNT(*) AS unread, COUNT(wake_error) AS failed FROM messages WHERE {where}",
        (task_id, *ORCH_KINDS)).fetchone()
    latest = con.execute(
        "SELECT id,kind,created_at,recipient_orch,substr(wake_error,1,instr(wake_error,':')-1) AS error_type "
        f"FROM messages WHERE {where} AND wake_error IS NOT NULL ORDER BY id DESC LIMIT 1",
        (task_id, *ORCH_KINDS)).fetchone()
    failure = None
    if latest is not None:
        name = latest["error_type"]
        error_class = getattr(builtins, name, None) or getattr(subprocess, name, None)
        safe = isinstance(error_class, type) and issubclass(error_class, Exception)
        failure = dict(message_id=latest["id"], kind=latest["kind"], created_at=latest["created_at"],
                       error_type=name if safe else "unknown")
        if latest["recipient_orch"] is not None:
            failure["recipient_orch"] = latest["recipient_orch"]
    result = dict(unread_count=counts["unread"], unread_wake_failed_count=counts["failed"],
                  latest_unread_wake_failure=failure)
    # Non-inbox old-owner notices have their own delivery history. They never become unread private
    # inbox bodies for the task's new group. Failed notice INSERTs are recorded on the adopt event.
    notices = con.execute(
        "SELECT id,kind,created_at,COALESCE(notice_recipient,recipient_orch, "
        "CASE WHEN kind='adopt_notice' AND json_valid(evidence) "
        "THEN json_extract(evidence, '$.old_orch') END) AS recipient_orch, "
        "substr(COALESCE(notice_error,wake_error),1,instr(COALESCE(notice_error,wake_error),':')-1) AS error_type "
        "FROM messages WHERE task_id=? AND ((kind='adopt_notice' AND wake_error IS NOT NULL) "
        "OR notice_error IS NOT NULL) ORDER BY id DESC", (task_id,)).fetchall()
    if notices:
        notice = notices[0]
        name = notice["error_type"]
        cls = getattr(builtins, name, None) or getattr(subprocess, name, None) or getattr(sqlite3, name, None)
        safe = isinstance(cls, type) and issubclass(cls, Exception)
        result.update(notice_wake_failed_count=len(notices), latest_notice_wake_failure=dict(
            message_id=notice["id"], kind=notice["kind"], created_at=notice["created_at"],
            recipient_orch=notice["recipient_orch"], error_type=name if safe else "unknown"))
    return result


def latest_message(con, task_id, kind):
    return con.execute("SELECT * FROM messages WHERE task_id=? AND kind=? ORDER BY id DESC LIMIT 1",
                       (task_id, kind)).fetchone()


def move_task_orch(con, moves, to_orch):
    """Move open tasks to another Orch and log one adopt event each, all in one transaction.

    moves: [(task_id, expected_from_orch, body, evidence)]. Only tasks.orch_thread changes: messages
    (and their read_at), worktree, branch, job and worker process stay as they were. Any failure, or a task
    that closed or changed owner since the caller looked, rolls the whole batch back. Returns the adopt
    message ids in order. moves.in_transaction(con), if set (AdoptionMoves), runs inside the same write transaction after the
    moves; whatever it raises rolls the moves back too.
    """
    marks = ",".join("?" * len(OPEN))
    with task_delivery(con, [m[0] for m in moves]), immediate(con):
        target = get_orch(con, to_orch)
        if target is None:
            raise ValueError(f"unknown orch {to_orch}; the new owner must be registered")
        if target["stopped_at"] is not None:
            raise ValueError(f"orch {to_orch} is stopped")
        if target["kind"] not in ("claude", "codex"):
            raise ValueError(f"orch {to_orch} has an unsupported kind")
        if isinstance(moves, AdoptionMoves):
            if dict(target) != moves.target:
                raise ValueError("target registry changed while adopting; nothing was moved")
            for owner, expected in moves.owners.items():
                row = get_orch(con, owner)
                if (dict(row) if row is not None else None) != expected:
                    raise ValueError("old owner registry changed while adopting; nothing was moved")
        ids = []
        now = time.time()
        for task_id, from_orch, body, evidence in moves:
            from . import task_continuations
            lease = task_continuations.get(con, task_id)
            if lease and lease['state'] != 'released':
                raise ValueError('retained continuation forbids controller replacement; original owner unchanged')
            cur = con.execute(
                f"UPDATE tasks SET orch_thread=?, updated_at=? WHERE id=? AND orch_thread=? AND status IN ({marks})",
                (to_orch, now, task_id, from_orch, *OPEN))
            if cur.rowcount != 1:
                raise ValueError(f"task {task_id} changed owner or closed while adopting; nothing was moved")
            ids.append(add_message(con, task_id, "adopt", body, evidence))
            con.execute("UPDATE messages SET recipient_orch=? WHERE id=?", (to_orch, ids[-1]))
        if getattr(moves, "in_transaction", None) is not None:
            moves.in_transaction(con)
        return ids


def mark_read(con, ids):
    now = time.time()
    con.executemany("UPDATE messages SET read_at=? WHERE id=?", [(now, i) for i in ids])


# Answers to a Codex worker that is mid-turn wait here (kind=answer_queued, read_at = delivered at) until the
# Orch flushes them into the worker's next turn. Plain message rows, so no schema change.
QUEUED = "answer_queued"


@contextmanager
def immediate(con):
    """Hold SQLite's write lock for the block (short commits only; never around a spawn or a socket send)."""
    con.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        con.execute("ROLLBACK")
        raise
    con.execute("COMMIT")


ANSWER_TARGET_FIELDS = ("session_id", "branch", "worktree", "generation", "model", "orch_thread")


def answer_target(con, row):
    """Optional immutable target of an explicitly bound followup queue entry."""
    try:
        evidence = json.loads(row["evidence"] or "null")
    except (ValueError, TypeError):
        return None
    if not isinstance(evidence, dict) or not isinstance(evidence.get("followup_id"), int):
        return None
    event = con.execute("SELECT body FROM messages WHERE id=? AND task_id=? AND kind='followup'",
                        (evidence["followup_id"], row["task_id"])).fetchone()
    if event is None:
        return None
    try:
        body = json.loads(event["body"])
        if not isinstance(body, dict):
            raise ValueError("followup record is not an object")
    except (ValueError, TypeError) as error:
        raise ValueError("invalid followup queue target record") from error
    target = body.get("target")
    if target is not None and (not isinstance(target, dict) or set(target) != set(ANSWER_TARGET_FIELDS)
                               or not target.get("session_id")):
        raise ValueError("invalid followup queue target")
    return target


def pending_answers(con, task_id):
    rows = con.execute("SELECT * FROM messages WHERE task_id=? AND kind=? AND read_at IS NULL ORDER BY id",
                       (task_id, QUEUED)).fetchall()
    task = get_task(con, task_id) if rows else None
    for row in rows:
        target = answer_target(con, row)
        if target is not None and any(task[k] != v for k, v in target.items()):
            raise ValueError("queued followup target changed; reconcile the original worker before delivery")
    return rows


def pending_answer_count(con, task_id):
    """Undelivered FIFO entries (answers and followups), including closed tasks; never read their bodies."""
    return con.execute("SELECT COUNT(*) FROM messages WHERE task_id=? AND kind=? AND read_at IS NULL",
                       (task_id, QUEUED)).fetchone()[0]
