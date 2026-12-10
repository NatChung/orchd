"""Opt-in, single-grant authority following audited native Orch resumes."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

from . import legacy_continuations as legacy, store


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def _sha(value):
    return hashlib.sha256(value.encode()).hexdigest()


def identity(row):
    return {k: row[k] for k in ('id', 'session_id', 'job_id')}


def record_resume(con, before, after):
    """Called in the native revive CAS transaction; never changes review authority."""
    con.execute('''CREATE TABLE IF NOT EXISTS orch_resume_events (
        orch_id TEXT NOT NULL, from_session TEXT NOT NULL, from_job TEXT NOT NULL,
        event_json TEXT NOT NULL, digest TEXT NOT NULL, created_at REAL NOT NULL,
        PRIMARY KEY(orch_id,from_session,from_job))''')
    raw = _json(dict(before=identity(before), after=identity(after)))
    con.execute('INSERT INTO orch_resume_events VALUES(?,?,?,?,?,?)',
                (before['id'], before['session_id'], before['job_id'], raw, _sha(raw), time.time()))


def _history_proof(home, previous, current):
    """Bootstrap only: explicit Operator authority plus native message continuity."""
    from . import paths
    if Path(home).resolve() != paths.orch_home().resolve():
        raise PermissionError('exact target Orch home required')
    key = re.sub(r'[^a-zA-Z0-9]', '-', str(Path(home).resolve()))
    base = Path.home() / '.claude' / 'projects' / key
    def messages(session):
        if not re.fullmatch(r'[a-zA-Z0-9-]+', session):
            raise PermissionError('invalid native session id')
        path = base / (session + '.jsonl')
        if not path.is_file() or path.is_symlink():
            raise PermissionError('native controller history missing')
        rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]
        # Compare the full native message payload, not just an ID copied into unrelated history.
        return {r['uuid']: _sha(_json(r['message'])) for r in rows
                if r.get('type') in ('user', 'assistant') and r.get('uuid') and r.get('message')}
    old, new = messages(previous['session_id']), messages(current['session_id'])
    if not old or any(new.get(k) != v for k, v in old.items()):
        raise PermissionError('native original controller history continuity required')
    return dict(native_messages=len(old), history_digest=_sha(_json(old)))


def authorize(con, grant_id, *, authorization, expected_reviewer, current_reviewer, orch_home):
    """Explicit per-grant opt-in; immutable original grant and receipts are retained."""
    from . import delegated_reviews as reviews
    legacy.operator_only()
    row = con.execute('SELECT * FROM delegated_review_grants WHERE grant_id=?', (grant_id,)).fetchone()
    if (not row or not row['enabled'] or row['digest'] != _sha(row['grant_json'])
            or grant_id != 'drg_' + _sha(row['grant_json'])):
        raise PermissionError('exact active native grant required')
    grant = json.loads(row['grant_json'])
    owner = store.get_orch(con, expected_reviewer['id'])
    if (not isinstance(authorization, str) or not authorization.strip()
            or grant['reviewer'] != expected_reviewer or not owner
            or owner['kind'] != 'claude' or owner['stopped_at'] is not None
            or identity(owner) != current_reviewer or current_reviewer['id'] != expected_reviewer['id']
            or grant['target_database'] != reviews._path(con)):
        raise PermissionError('exact original grant and same registered Orch required')
    proof = _history_proof(orch_home, expected_reviewer, current_reviewer)
    raw = _json(dict(grant_id=grant_id, authorization=authorization, original=expected_reviewer,
                     anchor=current_reviewer, orch_home=str(Path(orch_home).resolve()), proof=proof))
    con.execute('''CREATE TABLE IF NOT EXISTS delegated_reviewer_recovery (
        grant_id TEXT PRIMARY KEY, authority_json TEXT NOT NULL, digest TEXT NOT NULL, created_at REAL NOT NULL)''')
    with store.immediate(con):
        current = con.execute('SELECT * FROM delegated_review_grants WHERE grant_id=?', (grant_id,)).fetchone()
        if dict(current) != dict(row) or identity(store.get_orch(con, owner['id'])) != current_reviewer:
            raise PermissionError('reviewer authority changed during recovery authorization')
        con.execute('INSERT OR IGNORE INTO delegated_reviewer_recovery VALUES(?,?,?,?)',
                    (grant_id, raw, _sha(raw), time.time()))
        old = con.execute('SELECT * FROM delegated_reviewer_recovery WHERE grant_id=?', (grant_id,)).fetchone()
        if old['authority_json'] != raw or old['digest'] != _sha(raw):
            raise PermissionError('recovery authority is immutable')
    return dict(grant_id=grant_id, recovery_digest=_sha(raw))


def epochs(con, grant):
    original = grant['reviewer']
    result = [original]
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='delegated_reviewer_recovery'").fetchone():
        return result
    grant_id = 'drg_' + _sha(_json(grant))
    row = con.execute('SELECT * FROM delegated_reviewer_recovery WHERE grant_id=?', (grant_id,)).fetchone()
    if not row:
        return result
    value = json.loads(row['authority_json'])
    if (row['digest'] != _sha(row['authority_json']) or value['grant_id'] != grant_id
            or value['original'] != original or value['anchor']['id'] != original['id']):
        raise PermissionError('native reviewer recovery authority changed')
    point = value['anchor']
    if point != original:
        result.append(point)
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='orch_resume_events'").fetchone():
        return result
    for _ in range(1024):
        event = con.execute('SELECT * FROM orch_resume_events WHERE orch_id=? AND from_session=? AND from_job=?',
                            (point['id'], point['session_id'], point['job_id'])).fetchone()
        if not event:
            return result
        edge = json.loads(event['event_json'])
        if (event['digest'] != _sha(event['event_json']) or edge['before'] != point
                or edge['after']['id'] != original['id'] or edge['after'] in result):
            raise PermissionError('native reviewer resume lineage changed or cyclic')
        point = edge['after']
        result.append(point)
    raise PermissionError('native reviewer resume lineage exceeds limit')


def ensure(profile_path):
    """Runs only in a separate Operator process with the trusted target profile."""
    from . import delegated_reviews as reviews, orch_revive, paths
    from .runtime import Runtime
    legacy.operator_only()
    path = Path(profile_path)
    if path.is_symlink() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise PermissionError('private Operator profile required')
    profile = json.loads(path.read_text(encoding='utf-8'))
    recovery = profile['reviewer_recovery']
    authority = profile['delegated_review']
    env = recovery['environment']
    if set(env) != {'ORCHD_ROOT','ORCHD_HOME','ORCHD_ORCH_HOME','ORCHD_CONFIG_DIR','ORCHD_CONFIG_FILE',
                    'ORCHD_EXECUTABLE','ORCHD_INTERFACE_HOME','ORCHD_CHANNEL_HOME','ORCHD_PROJECTS'}:
        raise PermissionError('exact reviewer runtime profile required')
    os.environ.update(env)
    if (Path(authority['reviewer_db']).resolve() != (Path(env['ORCHD_HOME']) / 'orchd.db').resolve()
            or Path(env['ORCHD_EXECUTABLE']).resolve() != (Path(sys.executable).absolute().parent / 'orchd').resolve()):
        raise PermissionError('reviewer runtime and database must match pinned SDK')
    with reviews._open(authority['reviewer_db']) as con:
        grant = reviews._grant(con, authority['grant_id'])
        if (grant['task_id'] != profile['task_id'] or grant['reviewer'] != authority['reviewer']
                or _sha(_json(grant)) != authority['grant_digest']):
            raise PermissionError('exact private reviewer authority required')
        row = con.execute('SELECT digest FROM delegated_reviewer_recovery WHERE grant_id=?', (authority['grant_id'],)).fetchone()
        if not row or row['digest'] != recovery['recovery_digest']:
            raise PermissionError('pinned per-grant recovery authority required')
        rt = Runtime()
        owner = reviews._owner(con, grant)
        if not rt.socket_listening(owner['socket']):
            if rt.live_jobs() is None:
                raise PermissionError('native controller inventory unavailable; hold recovery')
            owner = orch_revive.revive(con, rt, owner['id'], seen_job=owner['job_id'])
        reviews._owner(con, grant)
        if not rt.socket_listening(owner['socket']):
            raise RuntimeError('native reviewer receiver is not listening')
        return identity(owner)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('profile')
    args = parser.parse_args()
    print(_json(ensure(args.profile)))


if __name__ == '__main__':
    main()
