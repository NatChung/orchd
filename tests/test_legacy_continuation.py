"""Explicit legacy admission and same-session recovery; never a replacement dispatch."""
import os
from unittest.mock import patch

from orchd import app_worker, store
from tests.app_support import AppBase


class LegacyContinuationTest(AppBase):
    def setUp(self):
        super().setUp()
        store.update_task(self.con, self.id, branch='original-branch')
        self.task = store.get_task(self.con, self.id)

    def test_dead_original_can_be_prepared_without_replacing_identity(self):
        from orchd import legacy_continuations as legacy
        self.idle()
        before = dict(store.get_task(self.con, self.id))
        expected = {k: before[k] for k in store.ANSWER_TARGET_FIELDS}
        with patch.dict(os.environ, {}, clear=True):
            result = legacy.authorize(self.con, self.id, expected=expected,
                authorization='operator-confirmation-1', route={'channel':'new', 'thread':'123.000001'})
        self.assertEqual(dict(store.get_task(self.con, self.id)), before)
        self.assertEqual(result['worker'], {**expected, 'backend':'app-server'})
        self.assertIsNone(self.con.execute('SELECT * FROM task_origins WHERE task_id=?', (self.id,)).fetchone())

    def test_changed_scope_and_worker_refused(self):
        from orchd import legacy_continuations as legacy
        self.idle()
        expected = {k: self.task[k] for k in store.ANSWER_TARGET_FIELDS}
        with patch.dict(os.environ, {}, clear=True):
            legacy.authorize(self.con, self.id, expected=expected,
                authorization='operator-1', route={'channel':'new', 'thread':'123.000001'})
            with self.assertRaises(ValueError):
                legacy.authorize(self.con, self.id, expected=expected,
                    authorization='operator-1', route={'channel':'other', 'thread':'123.000001'})
            store.update_task(self.con, self.id, session_id='replacement')
            with self.assertRaises(ValueError):
                legacy.authorize(self.con, self.id, expected=expected,
                    authorization='operator-1', route={'channel':'new', 'thread':'123.000001'})

    def test_worker_cannot_authorize_its_own_continuation(self):
        from orchd import legacy_continuations as legacy
        with patch.dict(os.environ, {'ORCHD_TASK_ID':self.id}):
            with self.assertRaises(PermissionError):
                legacy.authorize(self.con, self.id, expected={}, authorization='x', route={})

    def test_resume_never_starts_a_new_thread_or_initial_prompt(self):
        self.idle()
        self.supervisor.rpc.call = lambda method, params, **kw: (
            {'thread':{'id':'thread'}} if method == 'thread/resume' else
            {'data':[], 'nextCursor':None} if method == 'thread/turns/list' else
            self.fail('unexpected RPC '+method))
        self.supervisor.resume_original()
        self.assertEqual(store.get_task(self.con, self.id)['session_id'], 'thread')

    def test_resume_identity_mismatch_stops(self):
        self.idle()
        self.supervisor.rpc.call = lambda *a, **kw: {'thread':{'id':'other'}}
        with self.assertRaisesRegex(ValueError, 'session'):
            self.supervisor.resume_original()

    def test_callback_records_exact_native_turn_and_full_report(self):
        from orchd import legacy_continuations as legacy,task_origins
        self.idle()
        task=store.get_task(self.con,self.id)
        expected={k:task[k] for k in store.ANSWER_TARGET_FIELDS}
        with patch.dict(os.environ,{k:'' for k in ('ORCHD_TASK_ID','ORCHD_WORKTREE','ORCHD_ORCH_ID')}):
            legacy.authorize(self.con,self.id,expected=expected,authorization='operator',route={'thread':'1'})
        store.update_task(self.con,self.id,active_turn='native-original-turn')
        with patch.dict(os.environ,{'ORCHD_WORKTREE':task['worktree']}):
            legacy.worker_report(self.con,self.rt,self.id,'Full pending questions and draft status')
        proof=self.con.execute('SELECT * FROM legacy_worker_report_receipts').fetchone()
        report=self.con.execute('SELECT * FROM messages WHERE id=?',(proof['message_id'],)).fetchone()
        self.assertEqual(proof['session_id'],expected['session_id'])
        self.assertEqual(proof['turn_id'],'native-original-turn')
        self.assertEqual(proof['report_digest'],task_origins.digest({k:report[k] for k in ('task_id','kind','body','evidence','created_at')}))
        with patch.dict(os.environ,{'ORCHD_WORKTREE':'/different/worker'}):
            with self.assertRaises(PermissionError):legacy.worker_report(self.con,self.rt,self.id,'Other worker')
