import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from runsub_client import profiles,envfile
from runsub_client.state import State
from runsub_client.supervisor import Supervisor

P='11111111-1111-4111-8111-111111111111'
Q='22222222-2222-4222-8222-222222222222'
IMAGE='registry.example/worker@sha256:'+'a'*64

def service(**patch):
    return {'name':'worker','profile':'agent','image':IMAGE,'network':'internal','owned':True,**patch}

class ServicesTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.state=State(self.root/'state.sqlite',P)

    def test_names_resources_network_and_secret_boundary(self):
        (self.root/'vars').write_text('A=1\nTOPIC=${A}-two\nLITERAL=\'${A}\'\n')
        (self.root/'secrets').write_text('PASSWORD=SECRET_SENTINEL\nA=override\n')
        spec=service(env_files=['vars','secrets'],env={'URL':'db://${PASSWORD:?required}@db'})
        argv,values=profiles.service_command(spec,P,str(self.root),base=self.root,process_env={})
        self.assertEqual(values['TOPIC'],'override-two');self.assertEqual(values['LITERAL'],'${A}')
        self.assertNotIn('SECRET_SENTINEL',' '.join(argv));self.assertIn('--memory-swap',argv)
        self.assertIn('runsub-'+P+'-internal',argv);self.assertIn('runsub.project='+P,argv)
        self.assertNotEqual(profiles.service_container_name(spec,P),profiles.service_container_name(spec,Q))
        self.assertEqual(argv[argv.index('--network-alias')+1],'worker')
        for flag in ['--cpus','--memory','--pids-limit','--read-only','--user']:self.assertIn(flag,argv)

    def test_socket_system_binds_and_project_escape_rejected(self):
        for patch in [{'docker_socket':True},{'network':'host'},{'cap_add':['SYS_ADMIN']},{'volumes':[{'type':'bind','src':'/etc','dst':'/etc'}]}]:
            with self.assertRaises(ValueError):profiles.validate_service(service(**patch),P,str(self.root))
        with self.assertRaisesRegex(ValueError, 'Docker socket'):
            profiles.validate_service(service(volumes=[{'type':'bind','src':'/var/run/docker.sock','dst':'/var/run/docker.sock'}]),P,str(self.root))
        with self.assertRaisesRegex(ValueError, 'Docker socket'):
            profiles.validate_services({'project_id':P,'project_root':str(self.root),'allow_docker_socket':True,'services':[service()]})
        (self.root/'escape').symlink_to('/etc')
        with self.assertRaises(ValueError):profiles.validate_service(service(volumes=[{'type':'bind','src':str(self.root/'escape'),'dst':'/x'}]),P,str(self.root))
        with self.assertRaises(ValueError):profiles.validate_services({'project_id':P,'project_root':str(self.root),'services':[service(depends_on=['worker'])]})

    def test_stop_persists_and_engine_queries_are_scoped(self):
        calls=[]
        owned=json.dumps([{'Config':{'Labels':{'runsub.project':P,'runsub.service':'worker'}}}]).encode()
        def run(argv,env=None):
            calls.append(argv)
            if argv[:2]==['docker','inspect']:
                return SimpleNamespace(returncode=0,stdout=owned)
            return SimpleNamespace(returncode=0,stdout=b'')
        config={'project_id':P,'project_root':str(self.root),'services':[service()]}
        s=Supervisor(config,self.state,run=run,process_env={});s.stop('worker')
        reopened=Supervisor(config,State(self.state.path,P),run=run,process_env={})
        self.assertFalse(reopened.enabled('worker'));reopened.observe()
        self.assertTrue(any('label=runsub.project='+P in argv for argv in calls))
        self.assertFalse(any('--force' in argv for argv in calls))

    def test_existing_foreign_network_is_never_reused(self):
        run=Mock(return_value=SimpleNamespace(returncode=0,stdout=json.dumps([{'Labels':{'runsub.project':Q}}]).encode()))
        s=Supervisor({'project_id':P,'services':[service()]},self.state,run=run,process_env={})
        with self.assertRaises(ValueError):s.network_and_volumes()
        self.assertEqual(run.call_count,1)

    def test_failed_deploy_restores_last_healthy_image(self):
        config={'project_id':P,'services':[service()]}
        owned=json.dumps([{'Config':{'Labels':{'runsub.project':P,'runsub.service':'worker'}}}]).encode()
        calls=[]
        def run(argv,env=None):
            calls.append(argv)
            if argv[:2]==['docker','inspect']:
                return SimpleNamespace(returncode=0,stdout=owned)
            return SimpleNamespace(returncode=0,stdout=b'')
        s=Supervisor(config,self.state,run=run,process_env={})
        old=service(image='registry.example/worker@sha256:'+'b'*64)
        with self.state.db() as db:db.execute('INSERT INTO service_good VALUES(?,?)',('worker',json.dumps(old)))
        s.start=Mock(side_effect=[False,True]);s.image_ready=Mock(return_value=True)
        self.assertFalse(s.deploy(service()))
        self.assertEqual(s.start.call_args.args[0]['image'],old['image'])
        self.assertTrue(any(argv[:2]==['docker','stop'] for argv in calls))
        self.assertFalse(any('--force' in argv for argv in calls))

    def test_dependencies_are_started_before_dependants(self):
        services=[
            service(name='frontend',depends_on=['data']),
            service(name='data',profile='service'),
        ]
        s=Supervisor({'project_id':P,'services':services},self.state,run=Mock(),process_env={})
        s.network_and_volumes=Mock();s.observe=Mock(return_value={});s.health_ready=Mock(return_value=True)
        s.command=Mock(return_value=([],{},'fingerprint'));s.start=Mock(return_value=True)
        s.reconcile()
        self.assertEqual(
            [call.args[0]['name'] for call in s.start.call_args_list],
            ['data','frontend'],
        )

if __name__=='__main__':unittest.main()
