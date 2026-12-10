"""The ordinary CLI must wait for its newly started Orch before binding."""
import contextlib
import io
import json
import os
import sqlite3
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from orchd import cli, entry, orch_restart, store
from tests.test_entry import EntryRuntime


class StartupRuntime(EntryRuntime):
    def __init__(self, snapshots):
        super().__init__()
        self.snapshots = snapshots
        self.starts = []
        self.probes = 0

    def start_orch(self, orch_id, model, home, resume=None):
        self.starts.append(orch_id)
        return super().start_orch(orch_id, model, home, resume)

    def live_jobs(self, timeout=None):
        if not self.starts:
            return self.jobs
        snapshot = self.snapshots[min(self.probes, len(self.snapshots) - 1)]
        self.probes += 1
        return snapshot


LIVE = {'orchjob': {'pid': 4242, 'status': 'idle'}}
RETIRED = {'orchjob': {'pid': None, 'status': None}}
UNVERIFIED = {'orchjob': {'pid': 4242}}


class BindingStartupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        interface = self.root / 'interface'
        (interface / '.codex').mkdir(parents=True)
        (interface / '.codex/config.toml').write_text('')
        env = {'ORCHD_ROOT': str(self.root), 'ORCHD_HOME': str(self.root / 'state'),
               'ORCHD_INTERFACE_HOME': str(interface), 'ORCHD_ORCH_HOME': str(self.root / 'home'),
               'ORCHD_CONFIG_DIR': str(self.root / 'config'),
               'ORCHD_CONFIG_FILE': str(self.root / 'config/config.toml')}
        self.env = patch.dict(os.environ, env)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.con = store.connect()
        self.addCleanup(self.con.close)
        self.clock = 0.0

    def run_cli(self, rt, *args):
        out, err = io.StringIO(), io.StringIO()
        def sleep(seconds):
            self.clock += seconds
        with patch.object(cli, 'Runtime', return_value=rt), \
                patch.object(store, 'connect', return_value=self.con), \
                patch.object(orch_restart.time, 'monotonic', side_effect=lambda: self.clock), \
                patch.object(orch_restart.time, 'sleep', side_effect=sleep), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(['binding', *args])
        return code, out.getvalue(), err.getvalue()

    def test_fresh_binding_waits_for_complete_process_evidence(self):
        rt = StartupRuntime([RETIRED, UNVERIFIED, LIVE])
        code, out, err = self.run_cli(rt)
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertEqual(result['orch_health'], {'state': 'alive', 'reason': 'job_present'})
        self.assertEqual(len(rt.starts), 1)
        self.assertEqual(entry.get_entry(self.con, 'desktop')['orch_id'], rt.starts[0])
        self.assertEqual(store.get_orch(self.con, rt.starts[0])['session_id'], 'orchsession')
        self.assertFalse(rt.stopped)
        self.assertEqual(self.clock, 2)

    def test_runtime_unavailable_during_startup_is_retried(self):
        rt = StartupRuntime([None, LIVE])
        code, out, err = self.run_cli(rt)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)['orch_health']['state'], 'alive')
        self.assertEqual(self.clock, 1)

    def test_permanently_retired_job_times_out_without_binding(self):
        rt = StartupRuntime([RETIRED])
        code, _, err = self.run_cli(rt)
        self.assertEqual(code, 1)
        self.assertIn('job_retired', err)
        self.assertIn('after waiting 30s', err)
        self.assertEqual(self.clock, 30)
        self.assertIsNone(self.con.execute("SELECT * FROM entries WHERE id='desktop'").fetchone())
        self.assertEqual(rt.stopped, ['orchjob'])
        self.assertIsNotNone(store.get_orch(self.con, rt.starts[0])['stopped_at'])

    def test_explicit_startup_failure_is_not_waited_away(self):
        rt = StartupRuntime([{'orchjob': {'state': 'failed'}}])
        code, _, err = self.run_cli(rt)
        self.assertEqual(code, 1)
        self.assertIn('job_failed', err)
        self.assertEqual(self.clock, 0)
        self.assertIsNone(self.con.execute("SELECT * FROM entries WHERE id='desktop'").fetchone())
        self.assertEqual(rt.stopped, ['orchjob'])

    def test_failed_new_binding_preserves_the_old_binding_and_job(self):
        rt = StartupRuntime([RETIRED])
        store.register_orch(self.con, 'old', 'claude', model='claude-opus-5-5',
                            socket='/fixture/old.sock', session_id='old-session', job_id='old-job')
        rt.jobs['old-job'] = {'pid': 4243, 'status': 'idle'}
        entry.bind(self.con, rt, 'old')
        code, _, err = self.run_cli(rt, '--new')
        self.assertEqual(code, 1, err)
        self.assertEqual(entry.get_entry(self.con, 'desktop')['orch_id'], 'old')
        self.assertIsNone(store.get_orch(self.con, 'old')['stopped_at'])
        self.assertEqual(rt.stopped, ['orchjob'])

    def test_existing_live_binding_does_not_start_or_wait(self):
        rt = StartupRuntime([RETIRED])
        store.register_orch(self.con, 'old', 'claude', model='claude-opus-5-5',
                            socket='/fixture/old.sock', session_id='old-session', job_id='old-job')
        rt.jobs['old-job'] = {'pid': 4243, 'status': 'idle'}
        entry.bind(self.con, rt, 'old')
        with patch.object(orch_restart, 'wait_alive', side_effect=AssertionError('must not wait')):
            code, out, err = self.run_cli(rt)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)['orch_id'], 'old')
        self.assertEqual(rt.starts, [])

    def test_cleanup_failure_keeps_the_original_startup_error_visible(self):
        rt = StartupRuntime([RETIRED])
        with patch.object(rt, 'stop_worker', side_effect=OSError('stop failed')):
            code, _, err = self.run_cli(rt)
        self.assertEqual(code, 1)
        self.assertIn('job_retired', err)
        self.assertIn('cleanup', err)
        self.assertIn(rt.starts[0], err)
        self.assertIn('process may still be running', err)
        self.assertIsNotNone(store.get_orch(self.con, rt.starts[0])['stopped_at'])
        self.assertIsNone(self.con.execute("SELECT * FROM entries WHERE id='desktop'").fetchone())

    def test_cleanup_cannot_stop_an_orch_bound_during_the_stop(self):
        rt = StartupRuntime([RETIRED])
        stopped = rt.stop_worker
        attempts = []
        def bind_before_external_stop(job):
            rt.snapshots = [None]
            path = self.con.execute('PRAGMA database_list').fetchone()['file']
            with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as other:
                other.row_factory = sqlite3.Row
                # Inventory may have been sampled before cleanup reserved the controller.
                with patch.object(entry, 'reachability', return_value={'state': 'unknown', 'reason': 'runtime_unavailable'}):
                    try:
                        entry.bind(other, rt, rt.starts[0])
                    except ValueError:
                        attempts.append('refused')
                    else:
                        attempts.append('bound')
            stopped(job)
        with patch.object(rt, 'stop_worker', side_effect=bind_before_external_stop):
            code, _, err = self.run_cli(rt)
        self.assertEqual(code, 1, err)
        self.assertEqual(attempts, ['refused'])
        self.assertIsNone(self.con.execute("SELECT * FROM entries WHERE id='desktop'").fetchone())

    def test_cleanup_leaves_an_already_bound_new_orch_running(self):
        rt = StartupRuntime([None])
        def bind_then_fail(con, runtime, oid):
            entry.bind(con, runtime, oid)
            raise ValueError('startup readiness failed')
        with patch.object(orch_restart, 'wait_alive', side_effect=bind_then_fail):
            code, _, err = self.run_cli(rt)
        self.assertEqual(code, 1, err)
        self.assertEqual(entry.get_entry(self.con, 'desktop')['orch_id'], rt.starts[0])
        self.assertIsNone(store.get_orch(self.con, rt.starts[0])['stopped_at'])
        self.assertEqual(rt.stopped, [])
