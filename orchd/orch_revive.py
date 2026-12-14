"""Bring back a Claude Orch that Claude Code's daemon retired for idling (#72).

The daemon retires a background session after about an hour at an idle prompt, and its socket goes with it.
Retired is not stopped: `stopped_at` is set only by `orchd orch stop`, and a stopped Orch is never revived.
A revive resumes the same conversation (`claude --bg --resume`). Claude runs it as a new job and session, so
the row's job_id and session_id change; the orch_id, socket path and Desktop binding stay.
"""
from pathlib import Path

from . import codex_orch, paths, store
from .orch_health import owner_health

REVIVABLE = ("job_absent", "job_failed", "job_retired")  # owner_health reasons that mean the job ended, not that we cannot tell
GONE = (FileNotFoundError, ConnectionRefusedError)  # what connecting to a retired Orch's socket raises


def revivable(orch):
    return (orch is not None and orch["kind"] == "claude" and orch["stopped_at"] is None
            and bool(orch["session_id"]))


def retired(rt, orch, health):
    """The job a revive should replace, or None. `claude agents` keeps listing a retired job (no pid, no status)
    so an alive verdict is also checked against the socket."""
    if not revivable(orch):
        return None
    if health["state"] == "dead":
        return orch["job_id"] if health["reason"] in REVIVABLE else None
    if health["state"] == "alive" and orch["socket"] and not rt.socket_listening(orch["socket"]):
        return orch["job_id"]
    return None


def confirmed_gone(rt, orch):
    """Migration needs both a dead job verdict and a closed socket, with no identity conflict."""
    jobs = rt.live_jobs()
    health = owner_health(orch, jobs)
    if health["state"] != "dead" or health["reason"] not in REVIVABLE:
        return False
    job = jobs.get(orch["job_id"], {})
    cwd = job.get("cwd")
    if job.get("sessionId") not in (None, orch["session_id"]) or (
            cwd is not None and (not isinstance(cwd, str) or not cwd
                                 or Path(cwd).resolve() != paths.orch_home().resolve())):
        return False
    return rt.socket_listening(orch["socket"]) is False


def revive(con, rt, orch_id, seen_job=None, *, expected=None, follow_migration=False):
    """Resume a retired Orch and return its row.

    Without `seen_job` it revives only when `claude agents` confirms the job ended. With `seen_job` (the job a
    send just failed to reach) the refused socket is the proof: `claude agents` can still list a retired job.
    With `expected`, require the unchanged migration source and confirm both runtime and socket evidence.
    The orch lock serializes revives and cutover; a waiting sender can follow a completed migration.
    """
    with store.task_delivery(con, [f"orch:{orch_id}"]):
        orch = store.get_orch(con, orch_id)
        if expected is not None and (orch is None or dict(orch) != expected or not confirmed_gone(rt, orch)):
            return orch
        if follow_migration and orch is not None and orch["kind"] == "codex":
            return orch
        if not revivable(orch):
            why = ("is not registered" if orch is None else "was stopped with `orchd orch stop`"
                   if orch["stopped_at"] is not None else "is not a Claude Orch with a session")
            raise ValueError(f"orch {orch_id} {why}; it is not revived")
        if seen_job is not None:
            if orch["job_id"] != seen_job:
                return orch
        elif expected is None:
            health = owner_health(orch, rt.live_jobs())
            if health["state"] != "dead" or health["reason"] not in REVIVABLE:
                return orch
        # Spawn under the flock only, never inside a SQLite write transaction.
        sock, job, session = rt.start_orch(orch_id, orch["model"], paths.orch_home(), resume=orch["session_id"])
        with store.immediate(con):
            changed = con.execute(
                "UPDATE orchs SET socket=?, job_id=?, session_id=? "
                "WHERE id=? AND job_id IS ? AND session_id IS ? AND stopped_at IS NULL",
                (sock, job, session, orch_id, orch["job_id"], orch["session_id"])).rowcount
        if changed != 1:
            rt.stop_worker(job)
            raise RuntimeError(f"orch {orch_id} changed while reviving it; stopped the resumed job {job}")
        return store.get_orch(con, orch_id)


def send(con, rt, orch_id, text):
    """Deliver to a Claude Orch, reviving it or following a concurrent cutover after a refused connection."""
    orch = store.get_orch(con, orch_id)
    if orch is not None and orch["kind"] == "codex":
        codex_orch.send(orch, text)
        return orch
    try:
        rt.send_uds(orch["socket"], orch["session_id"], text)
        return orch
    except GONE:
        if not revivable(orch):
            raise
        orch = revive(con, rt, orch_id, seen_job=orch["job_id"], follow_migration=True)
    if orch["kind"] == "codex":
        codex_orch.send(orch, text)
    else:
        rt.send_uds(orch["socket"], orch["session_id"], text)
    return orch
