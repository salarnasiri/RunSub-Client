import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock
from runsub_client.state import State
from runsub_client.daemon import work_once, sync_once
from runsub_client.executor import docker_command

P='11111111-1111-4111-8111-111111111111'
OTHER='33333333-3333-4333-8333-333333333333'
J={'taskId':'22222222-2222-4222-8222-222222222222','projectId':P,'kind':'content','operation':'content_brief','topic':'Gardening','leaseToken':'a'*64}

class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'state.sqlite'
        self.state=State(self.path,P)
        self.config={'project_id':P,'image':'sha256:'+'b'*64,'environment_type':'client'}

    def test_project_state_cannot_be_reused(self):
        with self.assertRaises(ValueError): State(self.path,OTHER)
        with self.assertRaises(ValueError): self.state.accept_cloud({**J,'projectId':OTHER})
        with self.assertRaises(ValueError): docker_command(self.config,{**J,'projectId':OTHER},'test')

    def test_offline_schedule_workflow_survives_restart(self):
        self.state.configure('daily',{'steps':[{'kind':'content','topic':'Local'},{'kind':'maintenance'}]})
        self.state.schedule('daily','daily',60,now=0)
        self.state.tick(now=601)
        self.state.tick(now=601)
        with self.state.db() as db:self.assertEqual(db.execute('select count(*) from jobs').fetchone()[0],1)
        executor=Mock(return_value=('passed',{'checks':1},None))
        reopened=State(self.path,P)
        # Avoid ticking real time during deterministic execution.
        reopened.tick=lambda:None
        self.assertTrue(work_once(self.config,reopened,executor))
        self.assertEqual(executor.call_count,2)
        with reopened.db() as db:
            job=db.execute('select * from jobs').fetchone()
            self.assertEqual(job['status'],'passed');self.assertEqual(job['step'],2)
        self.assertEqual(reopened.result(job['id'])['metrics']['checks'],2)

    def test_cloud_outage_does_not_stop_local_job(self):
        self.state.accept_cloud(J)
        offline=Mock();offline.post.side_effect=OSError('offline')
        with self.assertRaises(OSError):sync_once(self.state,offline)
        executor=Mock(return_value=('findings',{'checks':3},None))
        self.assertTrue(work_once(self.config,self.state,executor))
        self.state.accept_cloud({**J,'leaseToken':'b'*64})
        self.assertFalse(work_once(self.config,self.state,executor))
        self.assertEqual(executor.call_count,1)
        online=Mock();online.post.return_value={'accepted':True}
        self.assertTrue(sync_once(self.state,online))
        self.assertEqual(online.post.call_args.args[0],'complete')
        self.assertEqual(online.post.call_args.args[1]['leaseToken'],'b'*64)
        with self.state.db() as db:self.assertEqual(db.execute('select count(*) from cloud_leases').fetchone()[0],0)

    def test_expired_lease_resumes_without_execution(self):
        self.state.accept_cloud(J)
        work_once(self.config,self.state,Mock(return_value=('passed',{},None)))
        control=Mock();control.post.side_effect=[urllib.error.HTTPError('url',409,'expired',{},None),{'job':{**J,'leaseToken':'c'*64}}]
        sync_once(self.state,control)
        self.assertEqual(control.post.call_args.args[0],'resume')
        self.assertFalse(work_once(self.config,self.state,Mock()))

    def test_restart_marks_in_flight_interrupted(self):
        self.state.accept_cloud(J)
        self.state.next_job()
        State(self.path,P).recover()
        self.assertEqual(self.state.result(J['taskId'])['errorCode'],'interrupted')
        self.assertIsNone(self.state.next_job())

    def test_remote_identity_cannot_change_definition(self):
        self.state.accept_cloud(J)
        with self.assertRaises(ValueError):self.state.accept_cloud({**J,'topic':'Changed'})

    def test_untrusted_commands_and_images_rejected(self):
        for definition in [{'steps':[{'kind':'shell','command':'anything'}]},{'steps':[{'kind':'maintenance','topic':'code'}]},{'steps':[]},{'steps':[{'kind':'content','topic':'x','image':'bad'}]}]:
            with self.assertRaises(ValueError):self.state.configure('invalid',definition)

    def test_plan_revision_does_not_reset_local_schedule(self):
        plan={'revision':1,'plan':{'workflows':[{'id':'audit','steps':[{'kind':'maintenance'}]}],'schedules':[{'id':'daily','workflowId':'audit','intervalSeconds':60,'enabled':True}]}}
        self.state.apply_plan(plan)
        with self.state.db() as db: before=db.execute('SELECT next_at FROM schedules').fetchone()[0]
        self.assertFalse(self.state.apply_plan(plan))
        with self.state.db() as db: self.assertEqual(db.execute('SELECT next_at FROM schedules').fetchone()[0],before)
        plan['revision']=2;plan['plan']['schedules'][0]['enabled']=False
        self.state.apply_plan(plan)
        with self.state.db() as db:self.assertEqual(db.execute('SELECT enabled FROM schedules').fetchone()[0],0)
        self.assertFalse(self.state.apply_plan({'revision':1,'plan':{'workflows':[],'schedules':[]}}))

if __name__=='__main__':unittest.main()
