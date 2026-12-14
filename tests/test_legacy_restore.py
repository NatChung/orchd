import os
from unittest.mock import patch

from orchd import app_worker, core, legacy_continuations as legacy, store
from tests.test_app_supervisor_isolation import IsolationBase


class LegacyRestoreTest(IsolationBase):
    def setUp(self):
        super().setUp()
        self.idle()
        store.update_task(self.con,self.id,branch='original-branch',session_id='thr')
        self.expected={k:store.get_task(self.con,self.id)[k] for k in store.ANSWER_TARGET_FIELDS}
        self.route={'channel':'new', 'thread':'123.000001'}
        self.operator=patch.dict(os.environ, {k:'' for k in ('ORCHD_TASK_ID','ORCHD_WORKTREE','ORCHD_ORCH_ID')})
        self.operator.start()
        self.addCleanup(self.operator.stop)
        legacy.authorize(self.con,self.id,expected=self.expected,authorization='test-operator',route=self.route)

    def restore(self):
        return legacy.restore(self.con,self.id,expected=self.expected,route=self.route)

    def test_restart_keeps_session_and_does_not_send_initial_work(self):
        first=self.restore()
        self.assertTrue(first['restored'])
        self.assertEqual([x for x in self.logged() if x['event']=='turn/start'],[])
        self.assertTrue(self.restore()['already_live'])
        original=store.get_task(self.con,self.id)
        app_worker.stop(self.con,original)
        self.assertTrue(self.restore()['restored'])
        current=store.get_task(self.con,self.id)
        self.assertEqual({k:current[k] for k in self.expected},self.expected)
        self.assertNotEqual(current['job_id'],original['job_id'])
        self.assertEqual([x for x in self.logged() if x['event']=='turn/start'],[])
        self.assertEqual(self.con.execute('SELECT COUNT(*) FROM tasks').fetchone()[0],1)

    def test_followup_replay_after_restart_does_not_create_another_turn(self):
        self.restore()
        first=core.followup(self.con,self.rt,self.id,'new channel detail',expected=self.expected,idempotency_key='one')
        app_worker.stop(self.con,store.get_task(self.con,self.id))
        self.restore()
        second=core.followup(self.con,self.rt,self.id,'new channel detail',expected=self.expected,idempotency_key='one')
        self.assertEqual(first['acceptance_id'],second['acceptance_id'])
        self.assertEqual(len([x for x in self.logged() if x['event']=='turn/start']),1)

    def test_uncertain_launch_does_not_spawn(self):
        self.restore()
        app_worker.stop(self.con,store.get_task(self.con,self.id))
        self.con.execute("UPDATE legacy_controller_recoveries SET state='launching',supervisor_identity=NULL")
        with self.assertRaisesRegex(RuntimeError,'uncertain'):
            self.restore()
        self.assertEqual(self.con.execute('SELECT COUNT(*) FROM legacy_controller_recoveries').fetchone()[0],1)

    def test_live_process_without_native_health_is_not_taken_over(self):
        self.restore()
        with patch.object(app_worker,'health',return_value='unknown'):
            with self.assertRaisesRegex(RuntimeError,'not confirmed stopped'):
                self.restore()
