import json
from unittest.mock import patch

from test_delegated_reviews import DelegatedReviews
from orchd import reviewer_recovery as recovery, delegated_reviews as reviews, orch_revive, store


class ReviewerRecovery(DelegatedReviews):
    def authorize(self):
        with patch.object(recovery, '_history_proof', return_value={'native_messages': 3}):
            return recovery.authorize(self.target, self.grant['grant_id'],
                authorization='explicit-five-ticket-recovery', expected_reviewer=self.reviewer,
                current_reviewer={k: store.get_orch(self.target,self.reviewer['id'])[k] for k in self.reviewer},
                orch_home=str(self.target_path.parent))

    def resume(self):
        self.rt.start_orch=lambda *a,**kw: ('/fixture/new.sock','new-job','new-session')
        return orch_revive.revive(self.target,self.rt,self.reviewer['id'],seen_job=self.reviewer['job_id'])

    def test_native_resume_preserves_full_report_and_approval_and_no_repeat_notification(self):
        self.authorize(); self.resume()
        review_id=self.offer()
        self.assertEqual(self.offer(),review_id)
        self.rt.send_uds.assert_called_once()
        with self.reviewer_context():
            value=reviews.read(self.target,review_id,rt=self.rt)
            self.assertEqual(value['full_report'],'Complete handoff with all pending questions.')
            reviews.approve(self.target,review_id,version=value['version'],body='All details retained.',rt=self.rt)
        self.assertEqual(reviews.decision(self.con,self.rt,self.binding,self.request)['text'],'All details retained.')
        self.assertEqual({k:store.get_task(self.con,self.id)[k] for k in self.expected},self.expected)

    def test_unlogged_session_replacement_still_rejected(self):
        self.authorize()
        self.target.execute("UPDATE orchs SET session_id='impostor',job_id='impostor' WHERE id=?",(self.reviewer['id'],))
        with self.assertRaises(PermissionError):self.offer()

    def test_existing_approved_receipt_survives_native_resume_unchanged(self):
        review_id=self.offer()
        with self.reviewer_context():
            read=reviews.read(self.target,review_id,rt=self.rt)
            reviews.approve(self.target,review_id,version=read['version'],body='Approved before sleep.',rt=self.rt)
        before=dict(self.target.execute('SELECT * FROM delegated_review_requests').fetchone())
        self.authorize();self.resume()
        self.assertEqual(reviews.decision(self.con,self.rt,self.binding,self.request)['text'],'Approved before sleep.')
        self.assertEqual(dict(self.target.execute('SELECT * FROM delegated_review_requests').fetchone()),before)
        self.offer();self.rt.send_uds.assert_called_once()

    def test_recovery_requires_operator_and_exact_authority_and_history(self):
        with self.reviewer_context(),self.assertRaises(PermissionError):self.authorize()
        with patch.object(recovery,'_history_proof',side_effect=PermissionError('history missing')):
            with self.assertRaises(PermissionError):
                recovery.authorize(self.target,self.grant['grant_id'],authorization='explicit',
                    expected_reviewer=self.reviewer,current_reviewer=self.reviewer,orch_home=str(self.target_path.parent))
        with patch.object(recovery,'_history_proof',return_value={}):
            with self.assertRaises(PermissionError):
                recovery.authorize(self.target,self.grant['grant_id'],authorization='explicit',
                    expected_reviewer=dict(self.reviewer,session_id='wrong'),current_reviewer=self.reviewer,
                    orch_home=str(self.target_path.parent))

    def test_revoked_grant_stays_revoked_after_resume(self):
        self.authorize();reviews.revoke(self.target,self.grant['grant_id'],reason='Stop review')
        self.resume()
        with self.assertRaises(PermissionError):self.offer()

    def test_audit_failure_rolls_back_row_and_stops_new_job(self):
        before=dict(store.get_orch(self.target,self.reviewer['id']))
        with patch.object(recovery,'record_resume',side_effect=RuntimeError('audit failed')):
            with self.assertRaisesRegex(RuntimeError,'audit failed'):self.resume()
        self.assertEqual(dict(store.get_orch(self.target,self.reviewer['id'])),before)
        self.assertIn('new-job',self.rt.stopped)

    def test_tampered_lineage_and_stopped_owner_refused(self):
        self.authorize();self.resume()
        self.target.execute("UPDATE orch_resume_events SET digest='forged'")
        with self.assertRaises(PermissionError):self.offer()
        store.stop_orch(self.target,self.reviewer['id'])
        with self.assertRaises(ValueError):self.resume()

    def test_unread_notification_uncertainty_still_not_replayed_after_resume(self):
        self.authorize()
        self.rt.send_uds.side_effect=TimeoutError('unknown delivery')
        with self.assertRaises(TimeoutError):self.offer()
        self.rt.send_uds.side_effect=None
        self.resume();self.offer()
        self.rt.send_uds.assert_called_once()

    def test_read_before_sleep_must_be_read_again_by_current_reviewer(self):
        self.authorize();review_id=self.offer()
        with self.reviewer_context():old=reviews.read(self.target,review_id,rt=self.rt)
        self.resume()
        with self.reviewer_context():
            with self.assertRaises(PermissionError):
                reviews.approve(self.target,review_id,version=old['version'],body='Not reread.',rt=self.rt)
            new=reviews.read(self.target,review_id,rt=self.rt)
            self.assertNotEqual(old['reviewer'],new['reviewer'])
            reviews.approve(self.target,review_id,version=new['version'],body='Reread full details.',rt=self.rt)
        self.assertEqual(reviews.decision(self.con,self.rt,self.binding,self.request)['text'],'Reread full details.')

    def test_native_message_payload_continuity_not_just_uuid(self):
        from pathlib import Path
        import tempfile,os,re
        with tempfile.TemporaryDirectory() as home:
            cwd=Path(home).resolve();key=re.sub(r'[^a-zA-Z0-9]','-',str(cwd))
            p=cwd/'.claude/projects'/key;p.mkdir(parents=True)
            payload={'type':'user','uuid':'native-message','message':{'role':'user','content':'original'}}
            (p/'old.jsonl').write_text(json.dumps(payload)+'\n')
            (p/'new.jsonl').write_text(json.dumps(payload)+'\n')
            with patch('pathlib.Path.home',return_value=cwd),patch.dict(os.environ,{'ORCHD_ORCH_HOME':str(cwd)}):
                self.assertEqual(recovery._history_proof(cwd,{'session_id':'old'},{'session_id':'new'})['native_messages'],1)
                payload['message']['content']='different'
                (p/'new.jsonl').write_text(json.dumps(payload)+'\n')
                with self.assertRaises(PermissionError):recovery._history_proof(cwd,{'session_id':'old'},{'session_id':'new'})

    def test_ensure_uses_exact_private_target_profile_and_native_resume(self):
        import os,sys
        from pathlib import Path
        auth=self.authorize()
        profile=json.loads(self.profile.read_text())
        env={k:'/fixture' for k in ('ORCHD_ROOT','ORCHD_HOME','ORCHD_ORCH_HOME','ORCHD_CONFIG_DIR',
             'ORCHD_CONFIG_FILE','ORCHD_EXECUTABLE','ORCHD_INTERFACE_HOME','ORCHD_CHANNEL_HOME','ORCHD_PROJECTS')}
        env.update(ORCHD_HOME=str(self.target_path.parent),ORCHD_ORCH_HOME=str(self.target_path.parent),
                   ORCHD_EXECUTABLE=str(Path(sys.executable).absolute().parent/'orchd'))
        profile['reviewer_recovery']=dict(environment=env,recovery_digest=auth['recovery_digest'])
        self.profile.write_text(json.dumps(profile))
        self.rt.socket_listening=lambda sock:sock=='/fixture/new.sock'
        self.rt.live_jobs=lambda:{}
        self.rt.start_orch=lambda *a,**kw:('/fixture/new.sock','new-job','new-session')
        with patch('orchd.runtime.Runtime',return_value=self.rt),patch.dict(os.environ,dict(os.environ)):
            current=recovery.ensure(str(self.profile))
            self.assertEqual(current['session_id'],'new-session')
            self.assertEqual(os.environ['ORCHD_HOME'],str(self.target_path.parent))
            self.assertEqual(recovery.ensure(str(self.profile)),current)
        self.assertEqual(self.target.execute('SELECT count(*) FROM orch_resume_events').fetchone()[0],1)
