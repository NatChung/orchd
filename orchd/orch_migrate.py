"""Operator-only, in-place Claude to Codex cutover for per-chat Orchs."""
import json
import re
import time
import uuid
from pathlib import Path

from . import codex_orch, config, entry, orch_revive, paths, store
from .orch_health import owner_health


def _source(con, owner):
    old = store.get_orch(con, owner)
    if (not old or not re.fullmatch(r"o[0-9a-f]{7}", owner) or not orch_revive.revivable(old)
            or not old["job_id"] or not old["socket"] or old["archived_at"] or store.orch_prune_reserved(old)):
        raise ValueError(f"{owner}: expected an active Claude Orch")
    rows = con.execute("SELECT id,thread_id FROM entries WHERE orch_id=?", (owner,)).fetchall()
    if len(rows) != 1 or not entry.is_per_chat_id(rows[0][0]) or rows[0][0] != "chat-" + str(rows[0][1]):
        raise ValueError(f"{owner}: expected one verified per-chat binding")
    return dict(old), rows[0][0]


def _idle(rt, old):
    jobs = rt.live_jobs()
    job = jobs[old["job_id"]] if owner_health(old, jobs)["state"] == "alive" else {}
    if (job.get("status") != "idle"
            or job.get("sessionId") != old["session_id"]
            or not isinstance(job.get("cwd"), str) or not job["cwd"]
            or Path(job["cwd"]).resolve() != paths.orch_home().resolve()
            or rt.socket_listening(old["socket"]) is not True):
        raise ValueError(f"{old['id']}: Claude job not confirmed idle in this home")


def _handoff(rt, old, token):
    folder = paths.orch_home() / "groups"
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError("Missing local groups directory")
    path = folder / f"migration-{old['id']}-{token}.md"
    _idle(rt, old)
    rt.send_uds(old["socket"], old["session_id"],
                f"[orchd migration] Write a concise Traditional Chinese handoff for your successor to "
                f"groups/{path.name} using Write now. Include project, latest progress, task IDs, decisions, "
                "pending questions, constraints, authorized next steps and pauses. No secrets or personal data. "
                "Only write that file. Do not contact Operator or others, dispatch, change tasks, or act on pending work. "
                "End the file with a standalone HANDOFF_COMPLETE line. Return to idle.")
    deadline = time.monotonic() + 150
    while time.monotonic() < deadline:
        text = ""
        try:
            if path.is_file() and not path.is_symlink() and path.stat().st_size <= 32768:
                text = path.read_text(encoding="utf-8").strip()
        except (FileNotFoundError, UnicodeDecodeError):
            pass  # Claude may still be writing the file.
        if len(text) > 30 and text.splitlines()[-1] == "HANDOFF_COMPLETE":
            # The file can be complete while Claude is still finishing its turn.
            # Wait outside transport locks, then revalidate the source at cutover.
            jobs = rt.live_jobs()
            if owner_health(old, jobs)["state"] == "alive" and jobs[old["job_id"]]["status"] == "idle":
                _idle(rt, old)
                return path, text
        time.sleep(1)
    raise TimeoutError(f"No completed handoff for {old['id']}; original owner retained")


def _snapshot(con, owner):
    tasks = {t["id"]: t["status"] for t in store.open_tasks(con) if t["orch_thread"] == owner}
    questions = dict(con.execute("SELECT id,question_state FROM entry_messages WHERE orch_id=? "
                                 "AND kind='question' AND question_state IN ('current','queued')", (owner,)))
    watermark = con.execute("SELECT MAX(id) FROM entry_messages WHERE orch_id=?", (owner,)).fetchone()[0]
    worker = con.execute("SELECT MAX(m.id) FROM messages m JOIN tasks t ON t.id=m.task_id "
                         "WHERE t.orch_thread=?", (owner,)).fetchone()[0]
    intake = con.execute("SELECT MAX(id) FROM intake_notifications WHERE owner_orch=?", (owner,)).fetchone()[0]
    return dict(tasks=tasks, questions=questions, last_entry=watermark, last_worker=worker, last_intake=intake)


def _check(candidate):
    if codex_orch.probe(candidate)["state"] != "idle":
        raise RuntimeError("Candidate failed idle check")


def _cutover(con, rt, old, binding, snapshot, candidate):
    owner = old["id"]
    locks = [*snapshot["tasks"], "entry:" + binding, "intake-owner:" + owner, "interface-owner"]
    # Transports hold their own locks before requesting the Orch lock during a revive.
    with store.task_delivery(con, locks), store.task_delivery(con, ["orch:" + owner]):
        def unchanged():
            if _source(con, owner) != (old, binding) or snapshot != _snapshot(con, owner):
                raise ValueError(f"{owner}: ownership or messages changed during handoff")
        unchanged()
        _check(candidate)
        _idle(rt, old)
        rt.stop_worker(old["job_id"])
        deadline = time.monotonic() + 15
        while not orch_revive.confirmed_gone(rt, old):
            if time.monotonic() >= deadline:
                raise RuntimeError("Claude stop unconfirmed; refusing cutover")
            time.sleep(.5)
        _check(candidate)
        with store.immediate(con):
            unchanged()
            con.execute("UPDATE orchs SET kind='codex',model=?,session_id=?,codex_probe=?,"
                        "socket=NULL,job_id=NULL,first_seen_dead=NULL,last_verified_dead=NULL WHERE id=?",
                        (candidate["model"], candidate["session_id"], candidate["codex_probe"], owner))


def migrate(con, rt, owner, model, *, dry_run=False):
    if config.orch_provider() != "codex":
        raise ValueError("Configure a Codex Orch provider first")
    target = config.orch_model(model)[0]
    old, binding = _source(con, owner)
    if dry_run:
        return dict(id=owner, model=target, status="preview", **_snapshot(con, owner))
    with store.task_delivery(con, ["migration:" + owner], timeout=1):
        if _source(con, owner) != (old, binding):
            raise ValueError("Orch changed during selection")
        if orch_revive.confirmed_gone(rt, old):
            orch_revive.revive(con, rt, owner, expected=old)
            old, binding = _source(con, owner)
            deadline = time.monotonic() + 60
            while True:
                try:
                    _idle(rt, old)
                    break
                except ValueError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(1)
        snapshot = _snapshot(con, owner)
        path, notes = _handoff(rt, old, uuid.uuid4().hex)
        context = dict(owner=owner, token=uuid.uuid4().hex, notes=json.dumps(snapshot) + "\n" + notes)
        candidate = codex_orch.start(con, rt, paths.orch_home(), target, handoff=context)
        try:
            _cutover(con, rt, old, binding, snapshot, candidate)
        except BaseException as error:
            try:
                current = store.get_orch(con, owner)
                if current is None or current["codex_probe"] != candidate["codex_probe"]:
                    codex_orch.stop(candidate)
            except Exception as cleanup_error:
                error.add_note(f"Codex candidate cleanup failed ({type(cleanup_error).__name__})")
            try:
                orch_revive.revive(con, rt, owner, expected=old)
            except Exception as recovery_error:
                error.add_note(f"Claude source recovery failed ({type(recovery_error).__name__})")
            raise
        return dict(id=owner, model=target, status="migrated", handoff=path.name, **snapshot)


def run(con, rt, owner, model, dry_run):
    owners = [owner] if owner else [row[0] for row in con.execute(
        "SELECT DISTINCT o.id FROM orchs o JOIN entries e ON o.id=e.orch_id WHERE o.kind='claude' "
        "AND o.stopped_at IS NULL AND o.archived_at IS NULL AND e.id LIKE 'chat-%' ORDER BY o.id")]
    for selected in owners:
        print(json.dumps(migrate(con, rt, selected, model, dry_run=dry_run)), flush=True)
