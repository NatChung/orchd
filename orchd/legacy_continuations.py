"""Operator admission for an existing task whose original dispatch predates receipts.

This records new authority, never fabricates historical request provenance. It
cannot release an existing lease or change the owner, attempt, model or session.
"""
import json
import os
import time
import subprocess
from pathlib import Path

from . import store, task_continuations, task_origins


def operator_only():
    if any(os.environ.get(k) for k in ('ORCHD_TASK_ID', 'ORCHD_WORKTREE', 'ORCHD_ORCH_ID')):
        raise PermissionError('legacy admission requires the trusted Operator entry')


def authorize(con, task_id, *, expected, authorization, route):
    operator_only()
    if set(expected) != set(store.ANSWER_TARGET_FIELDS) or any(not v for v in expected.values()):
        raise ValueError('complete original worker identity required')
    if not isinstance(authorization, str) or not authorization.strip() or not isinstance(route, dict) or not route:
        raise ValueError('explicit Operator authorization and destination required')
    with store.task_delivery(con, [task_id]):
        task = store.get_task(con, task_id)
        if (task['status'] == 'closed' or task['backend'] != 'app-server'
                or any(task[k] != v for k, v in expected.items())):
            raise ValueError('original task/session unavailable or changed')
        grant = dict(task_id=task_id, worker={k:task[k] for k in task_continuations.WORKER_FIELDS},
                     repo=task['repo'], repo_path=task['repo_path'], authorization=authorization, route=route)
        raw = json.dumps(grant, sort_keys=True, ensure_ascii=False)
        con.execute('''CREATE TABLE IF NOT EXISTS legacy_continuation_grants (
            task_id TEXT PRIMARY KEY, grant_json TEXT NOT NULL, digest TEXT NOT NULL,
            enabled INTEGER NOT NULL, created_at REAL NOT NULL)''')
        old = con.execute('SELECT * FROM legacy_continuation_grants WHERE task_id=?', (task_id,)).fetchone()
        if old:
            if old['grant_json'] != raw or not old['enabled']:
                raise ValueError('legacy continuation grant changed or revoked')
            return grant
        # Existing receipts/leases remain under their original authority. Admission
        # is solely for legacy tasks, not a repair or bypass of a held task's guard.
        if task_continuations.get(con, task_id) or task_origins.for_task(con, task_id):
            raise ValueError('existing native continuation authority must be preserved')
        with store.immediate(con):
            con.execute('INSERT INTO legacy_continuation_grants VALUES(?,?,?,1,?)',
                        (task_id, raw, task_origins.digest(grant), time.time()))
            task_continuations.prepare(con, task_id,
                {'origin_digest':task_origins.digest(grant)}, {'owner':task['orch_thread']})
            task_continuations.bind_original_worker(con, task_id, expected=expected)
            store.add_message(con, task_id, 'legacy_continuation_authorized', raw)
        return grant


def check(con, task_id, *, expected, route):
    row = con.execute('SELECT * FROM legacy_continuation_grants WHERE task_id=?', (task_id,)).fetchone()
    if not row or not row['enabled']:
        raise PermissionError('legacy continuation authorization absent or revoked')
    grant = json.loads(row['grant_json'])
    task = store.get_task(con, task_id)
    worker = {k:task[k] for k in task_continuations.WORKER_FIELDS}
    lease = task_continuations.get(con, task_id)
    if (task_origins.digest(grant) != row['digest'] or grant['route'] != route
            or task['status'] == 'closed' or grant['worker'] != worker
            or any(task[k] != v for k,v in expected.items())
            or set(expected) != set(store.ANSWER_TARGET_FIELDS)
            or (grant['repo'],grant['repo_path']) != (task['repo'],task['repo_path'])
            or not lease or lease['state'] != 'held' or lease['origin_digest'] != row['digest']
            or lease['worker'] != worker or lease['worker_digest'] != task_origins.digest(worker)):
        raise PermissionError('original continuation identity or authority changed')
    return task


def record_worker_report(con, task, message_id):
    """Bind a native callback to the active original provider turn, if admitted."""
    exists=con.execute("SELECT 1 FROM sqlite_master WHERE name='legacy_continuation_grants'").fetchone()
    if not exists or not con.execute('SELECT 1 FROM legacy_continuation_grants WHERE task_id=? AND enabled=1',
                                     (task['id'],)).fetchone():
        return
    if task['backend'] != 'app-server' or not task['active_turn']:
        raise ValueError('original worker report requires an active native turn')
    row=con.execute('SELECT * FROM messages WHERE id=? AND task_id=?',(message_id,task['id'])).fetchone()
    con.execute('''CREATE TABLE IF NOT EXISTS legacy_worker_report_receipts (
        message_id INTEGER PRIMARY KEY,task_id TEXT NOT NULL,session_id TEXT NOT NULL,
        generation TEXT NOT NULL,turn_id TEXT NOT NULL,report_digest TEXT NOT NULL)''')
    con.execute('INSERT INTO legacy_worker_report_receipts VALUES(?,?,?,?,?,?)',
        (message_id,task['id'],task['session_id'],task['generation'],task['active_turn'],
         task_origins.digest({k:row[k] for k in ('task_id','kind','body','evidence','created_at')})))


def worker_report(con, rt, task_id, text):
    """Task-scoped native callback, without applying unrelated managed-home upgrades."""
    from . import core
    if not isinstance(text,str) or not text.strip():
        raise ValueError('complete worker report required')
    with store.task_delivery(con,[task_id]):
        row=con.execute('SELECT grant_json FROM legacy_continuation_grants WHERE task_id=?',(task_id,)).fetchone()
        if not row: raise PermissionError('legacy task grant required')
        grant=json.loads(row[0])
        expected={k:grant['worker'][k] for k in store.ANSWER_TARGET_FIELDS}
        task=check(con,task_id,expected=expected,route=grant['route'])
        if (not os.environ.get('ORCHD_WORKTREE') or
                Path(os.environ['ORCHD_WORKTREE']).resolve() != Path(task['worktree']).resolve()):
            raise PermissionError('original worker worktree required')
        if not task['active_turn']:
            raise ValueError('active original native turn required')
        return core.progress(con,rt,task_id,text)


def restore(con, task_id, *, expected, route):
    """Restart only a positively dead controller, retaining the logical attempt.

    A launch with an unrecorded process identity is ambiguous and stays blocked.
    Sending remains the normal native FIFO's job, with its existing journal.
    """
    from . import app_worker
    from .platform_process import background_python, detached_options, make_private
    from .runtime import worker_env
    import tempfile
    operator_only()
    with store.task_delivery(con, [task_id]):
        task = check(con, task_id, expected=expected, route=route)
        if app_worker.health(task) in ('active', 'idle'):
            return dict(restored=False, already_live=True, session_id=task['session_id'])
        # Never signal, take over or assume a stale IPC socket means death.
        if any(app_worker.process(task[k]) is not None for k in ('supervisor_identity','server_identity')):
            raise RuntimeError('original controller not confirmed stopped')
        con.execute('''CREATE TABLE IF NOT EXISTS legacy_controller_recoveries (
            id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, state TEXT NOT NULL,
            directory TEXT NOT NULL, supervisor_identity TEXT, created_at REAL NOT NULL)''')
        old = con.execute('SELECT * FROM legacy_controller_recoveries WHERE task_id=? ORDER BY id DESC LIMIT 1',
                          (task_id,)).fetchone()
        if old and old['state'] == 'launching' and not old['supervisor_identity']:
            raise RuntimeError('prior controller launch uncertain; native inspection required')
        directory = Path(tempfile.mkdtemp(prefix='oa-', dir=None if os.name == 'nt' else '/tmp'))
        make_private(directory)
        spec = dict(resume_session=task['session_id'], model=task['model'])
        (directory/'start.json').write_text(json.dumps(spec), encoding='utf-8')
        (directory/'start.json').chmod(0o600)
        database = con.execute('PRAGMA database_list').fetchone()[2]
        with store.immediate(con):
            rec = con.execute('INSERT INTO legacy_controller_recoveries(task_id,state,directory,created_at) VALUES(?,?,?,?)',
                (task_id,'launching',str(directory),time.time())).lastrowid
            store.update_task(con,task_id,endpoint=str(directory/'app.sock'),
                control_endpoint=str(directory/'control.sock'))
        env = worker_env(task['worktree'])
        env['PYTHONIOENCODING'] = 'utf-8'
        env['PYTHONPATH'] = str(Path(__file__).resolve().parents[1])+os.pathsep+env.get('PYTHONPATH','')
        with (directory/'supervisor.log').open('a') as out:
            child = subprocess.Popen([background_python(),'-P','-m','orchd.app_worker','supervise',
                database,task_id,task['generation']],cwd=task['worktree'],env=env,
                stdin=subprocess.DEVNULL,stdout=out,stderr=out,**detached_options())
        raw = app_worker.identity(child.pid)
        with store.immediate(con):
            con.execute('UPDATE legacy_controller_recoveries SET supervisor_identity=? WHERE id=?',(raw,rec))
            store.update_task(con,task_id,supervisor_identity=raw,job_id=str(child.pid))
        end = time.monotonic()+35
        while time.monotonic()<end:
            current = check(con,task_id,expected=expected,route=route)
            if app_worker.health(current) in ('active','idle'):
                con.execute("UPDATE legacy_controller_recoveries SET state='ready' WHERE id=?",(rec,))
                store.add_message(con,task_id,'legacy_controller_restored',json.dumps(
                    dict(recovery_id=rec,session_id=task['session_id'],generation=task['generation'])))
                return dict(restored=True,session_id=task['session_id'],recovery_id=rec)
            if child.poll() is not None:
                break
            time.sleep(.1)
        raise RuntimeError('same-session controller not ready; inspect '+str(directory/'supervisor.log'))


if __name__ == '__main__':
    import argparse
    from .runtime import Runtime
    parser=argparse.ArgumentParser(description='Task-scoped legacy continuation callback')
    parser.add_argument('verb',choices=['worker-report'])
    parser.add_argument('task_id')
    parser.add_argument('text')
    args=parser.parse_args()
    connection=store.connect()
    try:
        print(json.dumps(dict(notified=worker_report(connection,Runtime(),args.task_id,args.text))))
    finally:
        connection.close()
