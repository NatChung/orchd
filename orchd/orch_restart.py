"""Operator-only restart sequence. Never infers death from registry bookkeeping."""
import re
import time

from . import config, core, entry, intake, interface, inventory, store
from .orch_health import owner_health
from .runtime import ORCH_MODELS

# Startup window (ADR-0004): how long a freshly started Orch may stay without pid/status before restart gives up.
STARTUP_WAIT_SECONDS = 30.0
STARTUP_POLL_SECONDS = 1.0
# Per-probe cap; each probe is further limited to the budget left before the deadline.
PROBE_TIMEOUT_SECONDS = 15
# Reasons that can still be a job that has not published a pid/status yet. Anything else is real death.
STARTUP_REASONS = ("job_retired", "job_unverified")


def wait_alive(con, rt, orch_id, timeout=None, poll=None):
    """Poll the new Orch until owner_health says alive; bounded. Only the startup-ambiguous reasons are retried."""
    timeout = STARTUP_WAIT_SECONDS if timeout is None else timeout
    poll = STARTUP_POLL_SECONDS if poll is None else poll
    deadline = time.monotonic() + timeout
    health = None
    while True:
        # The probe gets only the remaining budget, so a slow query cannot carry the wait past the deadline.
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError(f"orch {orch_id} is {health['state']} ({health['reason']}) after waiting {timeout:g}s "
                             "for its job to publish a pid/status")
        try:
            jobs = rt.live_jobs(timeout=min(remaining, PROBE_TIMEOUT_SECONDS))
        except Exception:
            jobs = None
        health = owner_health(store.get_orch(con, orch_id), jobs)
        # A probe that finished after the deadline is too late to count, alive or not.
        expired = time.monotonic() >= deadline
        if health["state"] == "alive" and not expired:
            return health
        if not expired and health["reason"] not in STARTUP_REASONS and health["reason"] != "runtime_unavailable":
            raise ValueError(f"orch {orch_id} is {health['state']} ({health['reason']})")
        if expired:
            raise ValueError(f"orch {orch_id} is {health['state']} ({health['reason']}) after waiting {timeout:g}s "
                             "for its job to publish a pid/status")
        time.sleep(min(poll, max(deadline - time.monotonic(), 0)))


def continue_work(con, rt, old_id, new_id):
    """Wake the replacement after ownership and routing have moved."""
    relative = f"groups/{old_id}.md"
    notes = None
    text = (
        f"[orchd restart] You replaced Orch {old_id}. Continue its previously authorized work. "
        "Read groups/env-facts.md and the handoff notes, then check inbox and list_open for the tasks now owned by you. "
        "If Desktop is bound to you, use entry_inbox for pending Operator messages. "
        "Use the live task and question state to reconcile the notes. Continue existing workers where applicable "
        "and leave decisions that still require Operator input pending."
    )
    if re.fullmatch(r"[A-Za-z0-9_-]+", old_id):
        try:
            path = core.orch_home() / relative
            if path.is_file() and not path.is_symlink():
                with path.open(encoding="utf-8") as stream:
                    offset = max((i for i, line in enumerate(stream, 1) if line.startswith("## Restart handoff ")),
                                 default=None)
                notes = relative
                text += f" Read {notes}, starting with its latest restart handoff if present."
                if offset is not None:
                    text += f" The latest restart handoff starts at line {offset}."
        except (OSError, UnicodeError):
            pass  # An unreadable note does not prevent using the live inbox.
    try:
        replacement = store.get_orch(con, new_id)
        rt.send_uds(replacement["socket"], replacement["session_id"], text)
    except Exception as error:
        return {"status": "unconfirmed", "notes": notes, "error": f"{type(error).__name__}: {error}"[:500],
                "recovery": f"orchd orch attach {new_id}; prompt: 盤點上次"}
    return {"status": "sent", "notes": notes}


def restart(con, rt, old_id=None, model=None, dry_run=False):
    result = dict(status="failed", step="select", old_orch=old_id, new_orch=None, steps=[])
    remedy = "orchd orch list --all; orchd orch restart OLD_ID --dry-run"
    try:
        bound = con.execute("SELECT orch_id FROM entries WHERE id='desktop'").fetchone()
        if old_id is None:
            if bound is None or store.get_orch(con, bound["orch_id"]) is None:
                result["candidates"] = inventory.list_orchs(con, rt, observe=False)
                raise ValueError("Desktop binding has no registered Orch; choose an explicit OLD_ID")
            old_id = bound["orch_id"]
        result["old_orch"] = old_id
        old = store.get_orch(con, old_id)
        if old is None or old["kind"] != "claude" or not old["job_id"]:
            raise ValueError("OLD_ID must identify a registered Claude Orch with a job")
        if config.orch_provider() != "claude":
            raise ValueError("Claude restart requires a Claude Orch profile. Start a new Codex chat separately.")
        if model is None:
            model = next((k for k, v in ORCH_MODELS.items() if v == old["model"]), old["model"])
            try:
                config.check_orch_model(model, "saved Orch model")
            except ValueError as error:
                raise ValueError("old model is unsupported; specify --model explicitly") from error
        else:
            config.check_orch_model(model, "--model")
        rebind = bound is not None and bound["orch_id"] == old_id
        tasks = [t["id"] for t in store.open_tasks(con) if t["orch_thread"] == old_id]
        receipts = intake.received_of(con, [old_id])
        result.update(model=model, open_tasks=tasks, intake_receipts=receipts, rebind_desktop=rebind)
        from . import task_continuations
        if any(lease['task_id'] in tasks for lease in task_continuations.list_pending(con)):
            result['step'] = 'continuation-preflight'
            raise ValueError('retained continuation forbids controller replacement; old Orch was not stopped')
        if dry_run:
            result.update(status="dry-run", step="plan", plan=[
                f"orchd orch stop {old_id}",
                "confirm old job is dead with a fresh runtime and socket probe; stop if uncertain",
                f"orchd orch start --model {model} --no-attach",
                f"orchd adopt NEW_ID --from {old_id}; check committed and notification errors"
                if tasks or receipts else "skip adopt if there are still no open tasks or received intake receipts",
                "migrate all interfaces and unanswered requests to NEW_ID (preserve tokens and reply routes)",
                "orchd binding --to NEW_ID; orchd binding --status" if rebind else "leave Desktop binding alone",
                "prompt the replacement to read the handoff notes and resume its adopted work",
            ])
            return result

        result["step"] = "stop"
        remedy = f"orchd orch list --all; orchd orch stop {old_id}"
        core.stop_orch(con, rt, old_id)
        result["steps"].append(dict(step="stop", status="requested"))

        result["step"] = "confirm-dead"
        stopped = store.get_orch(con, old_id)
        health = owner_health(stopped, rt.live_jobs())
        result["old_health"] = health
        if health["state"] != "dead":
            raise ValueError("old Orch is not confirmed dead; no replacement was started")
        if stopped["socket"]:
            listening = rt.socket_listening(stopped["socket"])
            result["old_socket_listening"] = listening
            if listening is not False:
                raise ValueError("old socket is listening or unverified; no replacement was started")
        result["steps"].append(dict(step="confirm-dead", status="dead"))

        result["step"] = "start"
        remedy = f"orchd orch list --all; orchd orch start --model {model} --no-attach"
        new = core.start_orch(con, rt, model)
        new_id = new["id"]
        result["new_orch"] = new_id
        result["steps"].append(dict(step="start", orch_id=new_id))

        result["step"] = "wait-alive"
        remedy = f"orchd list; orchd adopt {new_id} --from {old_id}"
        result["new_health"] = wait_alive(con, rt, new_id)
        result["steps"].append(dict(step="wait-alive", status="alive"))

        result["step"] = "adopt"
        # Re-read after stopping/starting: workers may have reported meanwhile.
        tasks = [t["id"] for t in store.open_tasks(con) if t["orch_thread"] == old_id]
        receipts = intake.received_of(con, [old_id])
        result["open_tasks"] = tasks
        result["intake_receipts"] = receipts
        if tasks or receipts:
            adoption = core.adopt(con, rt, new_id, from_orch=old_id)
            result["adopt"] = adoption
            if adoption.get("committed") is not True:
                raise ValueError("adopt did not confirm its commit")
            if (adoption.get("notification_errors") or adoption.get("new_owner_error")
                    or adoption.get("error_recording_failures") or adoption.get("superseded")
                    or set(adoption.get("adopted", [])) != set(tasks)
                    or not set(receipts) <= set(adoption.get("intake_receipts", []))):
                remedy = (f"orchd list; orchd orch attach {new_id}; tell the new Orch to read inbox; "
                          "check current task owners before retrying adopt (the move already committed)")
                raise ValueError("adopt committed with notification errors or changed task ownership")
        else:
            result["adopt"] = dict(skipped=True, reason="no open tasks or received intake receipts")
        result["steps"].append(dict(step="adopt", **result["adopt"]))

        # Serialize ownership changes with wakes, without holding SQLite's write
        # lock across transport. Submits serialize with the migration transaction.
        migrated = 0

        def migrate(c):
            nonlocal migrated
            if rebind:
                current = c.execute("SELECT orch_id FROM entries WHERE id='desktop'").fetchone()
                if current is None or current["orch_id"] != old_id:
                    raise ValueError("Desktop binding changed during restart; inspect it before rebinding")
            migrated = interface.migrate_owner(c, old_id, new_id)
            from . import workflow_runs
            workflow_runs.migrate_owner(c, old_id, new_id)
            c.execute("UPDATE interface_orch_successors SET current_orch=? WHERE current_orch=?", (new_id, old_id))
            c.execute("INSERT INTO interface_orch_successors(old_orch,current_orch) VALUES(?,?)", (old_id, new_id))

        with store.task_delivery(con, ["interface-owner"]):
            if rebind:
                result["step"] = "binding"
                remedy = f"orchd binding --status; orchd binding --to {new_id}; orchd binding --status"
                current = con.execute("SELECT orch_id FROM entries WHERE id='desktop'").fetchone()
                if current is None or current["orch_id"] != old_id:
                    raise ValueError("Desktop binding changed during restart; inspect it before rebinding")
                result["binding"] = entry.bind(con, rt, new_id, force=True, in_transaction=migrate)
                result["interfaces_migrated"] = migrated
                result["step"] = "binding-status"
                result["binding_status"] = entry.snapshot(con, rt)
                if result["binding_status"]["orch_id"] != new_id:
                    raise ValueError("Desktop binding read-back does not match the new Orch")
                if result["binding"].get("notice") != "sent":
                    result["continuation"] = continue_work(con, rt, old_id, new_id)
                    raise ValueError("binding committed but the new Orch's binding notice failed")
                result["steps"].append(dict(step="binding", **result["binding_status"]))
            else:
                result["step"] = "interfaces"
                with store.immediate(con):
                    migrate(con)
                result["interfaces_migrated"] = migrated
        # The durable sweep also recovers interruption before this best-effort wake.
        result["interface_wakes"] = interface.sweep(con, rt)
        from . import workflow_runs
        result["workflow_runner"] = workflow_runs.ensure_runner(con, rt)
        result["continuation"] = continue_work(con, rt, old_id, new_id)
        result.update(status="done", step="done", first_prompt="盤點上次")
    except Exception as error:
        result.update(error=f"{type(error).__name__}: {error}", manual_recovery=remedy)
    return result
