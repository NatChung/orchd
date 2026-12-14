"""Operator routing for legacy tasks and explicitly retained interface workers.

This records new authority, never fabricates historical request provenance. It
cannot release an existing lease or change the owner, attempt, model or session.
"""
import hashlib
import json
import os
import time
import subprocess
from pathlib import Path

from . import store, task_continuations, task_origins


def operator_only():
    if any(os.environ.get(k) for k in ('ORCHD_TASK_ID', 'ORCHD_WORKTREE', 'ORCHD_ORCH_ID')):
        raise PermissionError('legacy admission requires the trusted Operator entry')


def _ensure_grants(con):
    con.execute("""CREATE TABLE IF NOT EXISTS legacy_continuation_grants (
        task_id TEXT PRIMARY KEY, grant_json TEXT NOT NULL, digest TEXT NOT NULL,
        enabled INTEGER NOT NULL, created_at REAL NOT NULL)""")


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
        _ensure_grants(con)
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


def _retained_source(con, task, lease, native):
    """Authenticate an existing interface receipt without changing custody."""
    row = con.execute('SELECT * FROM task_origins WHERE task_id=?', (task['id'],)).fetchone()
    if (not row or type(row['request_id']) is not int or not lease
            or lease['state'] != 'held' or lease['id'] != native['lease_id']
            or lease['owner'] != native['owner']
            or lease['origin_digest'] != native['origin_digest']
            or row['origin_digest'] != native['origin_digest']):
        raise PermissionError('retained interface authority changed')
    request = con.execute("""SELECT r.* FROM interface_requests r
        JOIN interfaces i ON i.id=r.interface_id AND i.orch_id=r.orch_id
        WHERE r.id=? AND i.disabled=0 AND r.orch_id=?""",
        (row['request_id'], task['orch_thread'])).fetchone()
    if not request:
        raise PermissionError('retained interface unavailable')
    original = dict(source='interface_request', request_id=request['id'],
                    interface_id=request['interface_id'], conversation=request['conversation'],
                    request_key=request['request_key'], repositories={task['repo']: task['repo_path']},
                    request_body_sha256=hashlib.sha256(request['body'].encode()).hexdigest())
    if json.loads(row['origin']) != original or task_origins.digest(original) != native['origin_digest']:
        raise PermissionError('retained interface receipt changed')


def authorize_retained(con, task_id, *, expected, authorization, route, lease_id, origin_digest, owner):
    """Bind one reviewed route to an idle retained author. Never dispatch or wake it."""
    operator_only()
    if (not isinstance(expected, dict) or set(expected) != set(store.ANSWER_TARGET_FIELDS)
            or not isinstance(route, dict)
            or set(route) != {'account', 'workspace', 'channel', 'thread', 'project', 'repo'}
            or not all(isinstance(v, str) and v.strip() for v in
                       (*expected.values(), *route.values(), authorization, lease_id, origin_digest, owner))):
        raise ValueError('complete retained worker, authority and destination required')
    with store.task_delivery(con, [task_id]), store.immediate(con):
        task = store.get_task(con, task_id)
        native = dict(lease_id=lease_id, origin_digest=origin_digest, owner=owner)
        grant = dict(task_id=task_id, worker={k: task[k] for k in task_continuations.WORKER_FIELDS},
                     repo=task['repo'], repo_path=task['repo_path'], authorization=authorization,
                     route=route, retained=native)
        _ensure_grants(con)
        old = con.execute('SELECT * FROM legacy_continuation_grants WHERE task_id=?', (task_id,)).fetchone()
        if old:
            if not old['enabled'] or json.loads(old['grant_json']) != grant:
                raise PermissionError('retained route changed or revoked')
        else:
            if (task['active_turn'] or task['turn_state'] != 'completed'
                    or store.pending_answer_count(con, task_id)
                    or con.execute("""SELECT 1 FROM worker_deliveries WHERE task_id=?
                        AND state IN ('sending','uncertain')""", (task_id,)).fetchone()):
                raise ValueError('retained worker has unfinished delivery')
            raw = json.dumps(grant, sort_keys=True, ensure_ascii=False)
            con.execute('INSERT INTO legacy_continuation_grants VALUES(?,?,?,1,?)',
                        (task_id, raw, task_origins.digest(grant), time.time()))
            store.add_message(con, task_id, 'retained_route_authorized', raw)
        # Validate inside the transaction so any mismatch rolls back the entire admission.
        _check_source(con, task_id, expected=expected, route=route)
        return grant


def check(con, task_id, *, expected, route):
    task, grant = _check_source(con, task_id, expected=expected, route=route)
    if 'retained' in grant:
        from . import delegated_reviews
        delegated_reviews.require_destination(con, task_id, task_origins.digest(grant))
    return task


def _check_source(con, task_id, *, expected, route):
    row = con.execute('SELECT * FROM legacy_continuation_grants WHERE task_id=?', (task_id,)).fetchone()
    if not row or not row['enabled']:
        raise PermissionError('legacy continuation authorization absent or revoked')
    grant = json.loads(row['grant_json'])
    task = store.get_task(con, task_id)
    worker = {k:task[k] for k in task_continuations.WORKER_FIELDS}
    lease = task_continuations.get(con, task_id)
    if 'retained' in grant:
        if task['backend'] != 'app-server' or route.get('repo') != task['repo']:
            raise PermissionError('retained worker or repository changed')
        _retained_source(con, task, lease, grant['retained'])
    elif not lease or lease['origin_digest'] != row['digest']:
        raise PermissionError('original continuation identity or authority changed')
    if (grant['task_id'] != task_id or task_origins.digest(grant) != row['digest'] or grant['route'] != route
            or task['status'] == 'closed' or grant['worker'] != worker
            or any(task[k] != v for k,v in expected.items())
            or set(expected) != set(store.ANSWER_TARGET_FIELDS)
            or (grant['repo'],grant['repo_path']) != (task['repo'],task['repo_path'])
            or not lease or lease['state'] != 'held'
            or lease['worker'] != worker or lease['worker_digest'] != task_origins.digest(worker)):
        raise PermissionError('original continuation identity or authority changed')
    return task, grant


def report_turn(con, task, request_key):
    acceptance=task_continuations.followup_for_key(con,task['id'],request_key,
        expected={k:task[k] for k in store.ANSWER_TARGET_FIELDS})
    if not acceptance:
        raise ValueError('original callback request key required')
    matches=[]
    for delivery in con.execute("SELECT * FROM worker_deliveries WHERE task_id=? AND generation=? AND thread_id=? AND state='delivered'",
                                (task['id'],task['generation'],task['session_id'])):
        ids=json.loads(delivery['message_ids'])
        if any((row:=con.execute('SELECT evidence FROM messages WHERE id=? AND task_id=?',(mid,task['id'])).fetchone())
               and json.loads(row['evidence'] or '{}').get('followup_id')==acceptance['acceptance_id'] for mid in ids):
            matches.append(delivery)
    if len(matches)!=1 or not matches[0]['turn_id'] or matches[0]['turn_id']!=task['active_turn']:
        raise ValueError('callback does not belong to the active original request turn')
    return acceptance['acceptance_id'],matches[0]['turn_id']


def sandbox_policy(con, task):
    """An admitted worker can write its worktree/state, never the shared owner home."""
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='legacy_continuation_grants'").fetchone():
        return {'type':'dangerFullAccess'}
    row=con.execute('SELECT grant_json FROM legacy_continuation_grants WHERE task_id=?',(task['id'],)).fetchone()
    if not row:return {'type':'dangerFullAccess'}
    grant=json.loads(row[0])
    check(con,task['id'],expected={k:grant['worker'][k] for k in store.ANSWER_TARGET_FIELDS},route=grant['route'])
    database=con.execute('PRAGMA database_list').fetchone()[2]
    return dict(type='workspaceWrite',writableRoots=[str(Path(task['worktree']).resolve()),
        str(Path(database).resolve().parent)],networkAccess=True,excludeTmpdirEnvVar=True,excludeSlashTmp=True)


def worker_report(con, rt, task_id, text, *, request_key):
    """Bind a callback to its immutable request; notify only after releasing the lock."""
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
        acceptance_id,turn_id=report_turn(con,task,request_key)
        con.execute('''CREATE TABLE IF NOT EXISTS legacy_worker_report_receipts (
            message_id INTEGER PRIMARY KEY,task_id TEXT NOT NULL,session_id TEXT NOT NULL,
            generation TEXT NOT NULL,turn_id TEXT NOT NULL,report_digest TEXT NOT NULL,
            request_key TEXT NOT NULL,acceptance_id INTEGER NOT NULL,UNIQUE(task_id,request_key))''')
        old=con.execute('SELECT * FROM legacy_worker_report_receipts WHERE task_id=? AND request_key=?',
                        (task_id,request_key)).fetchone()
        with store.immediate(con):
            if old:
                mid=old['message_id']
                report=con.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone()
                if not report or report['body']!=text or old['turn_id']!=turn_id:
                    raise ValueError('original callback receipt conflict')
            else:
                mid=store.add_message(con,task_id,'progress',text)
                report=con.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone()
                con.execute('INSERT INTO legacy_worker_report_receipts VALUES(?,?,?,?,?,?,?,?)',
                    (mid,task_id,task['session_id'],task['generation'],turn_id,
                     task_origins.digest({k:report[k] for k in ('task_id','kind','body','evidence','created_at')}),
                     request_key,acceptance_id))
    from . import delegated_reviews
    if 'retained' in grant or delegated_reviews.active(con, task_id):
        # The destination reviewer consumes the complete native report after
        # provider completion. Never fall back to the historical owner.
        return True
    # Ordinary _wake may revive a retired owner. Legacy admission grants no
    # authority to replace that controller or disturb its other held tasks.
    try:
        with store.task_delivery(con,[task_id,'orch:'+task['orch_thread']]):
            owner=store.get_orch(con,task['orch_thread'])
            if not owner or owner['kind']!='claude' or owner['stopped_at'] is not None:
                raise RuntimeError('original owner unavailable; revival is not authorized')
            con.execute('UPDATE messages SET recipient_orch=? WHERE id=?',(task['orch_thread'],mid))
            rt.send_uds(owner['socket'],owner['session_id'],core.wake_text(task,'progress: '+core._short(text.splitlines()[0])))
        return True
    except Exception as exc:
        con.execute('UPDATE messages SET wake_error=? WHERE id=?',(type(exc).__name__+': original owner notification held; no revival',mid))
        return False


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
    parser.add_argument('--request-key',required=True)
    args=parser.parse_args()
    connection=store.connect()
    try:
        print(json.dumps(dict(notified=worker_report(connection,Runtime(),args.task_id,args.text,request_key=args.request_key))))
    finally:
        connection.close()
