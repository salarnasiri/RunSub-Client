import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import importlib.util

spec=importlib.util.spec_from_file_location('installer',Path(__file__).resolve().parents[1]/'install.py')
installer=importlib.util.module_from_spec(spec);spec.loader.exec_module(installer)
engine_profile_required=installer.engine_profile_required  # unpatched, for its own test

P='11111111-1111-4111-8111-111111111111'
IMAGE='registry.example/python@sha256:'+'a'*64

class Archive:
    stdout=io.BytesIO()
    def __enter__(self):return self
    def __exit__(self,*args):pass
    def wait(self):return 0

class InstallTests(unittest.TestCase):
    def setUp(self):
        # Host-independent by default; AppArmor behaviour is covered by its own tests.
        patcher=patch.object(installer,'engine_profile_required',return_value=False)
        patcher.start();self.addCleanup(patcher.stop)

    def _install_args(self,repo,root,*extra):
        return ['install.py','--project-id',P,'--repository',str(repo),'--directory',str(root),
                '--python-image',IMAGE,'--docker-cli-image',IMAGE,'--engine-image',IMAGE,*extra]

    def test_generated_stack_is_project_local(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'installation';repo=Path(tmp)/'repository';repo.mkdir()
            args=self._install_args(repo,root)
            with patch.object(sys,'argv',args),patch.object(installer.getpass,'getpass',return_value='22222222-2222-4222-8222-222222222222.'+'b'*64),patch.object(installer,'preflight'),patch.object(installer.Control,'post',return_value={'projectId':P,'type':'client'}),patch.object(installer,'run'),patch.object(installer.subprocess,'check_output',return_value='sha256:'+'c'*64),patch.object(installer.subprocess,'Popen',return_value=Archive()):
                installer.main()
            stack=json.loads((root/'compose.json').read_text())
            self.assertNotIn('secrets',stack['services']['worker'])
            self.assertNotIn('environment',stack['services']['sync'])
            self.assertEqual(stack['services']['sync']['networks'],['control'])
            self.assertEqual(stack['services']['worker']['networks'],['engine'])
            self.assertTrue(stack['networks']['engine']['internal'])
            self.assertNotIn('ports',stack['services']['engine'])
            self.assertNotIn('docker.sock',json.dumps(stack))
            self.assertEqual((root/'token').stat().st_mode&0o777,0o600)
            config=json.loads((root/'client.json').read_text())
            self.assertEqual(config['project_repositories'],{config['project_id']:'/project'})

    def test_worker_reads_services_json_for_manifest_alignment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'installation';repo=Path(tmp)/'repository';repo.mkdir()
            services=Path(tmp)/'services.json';services.write_text(json.dumps({'services':[]}))
            args=self._install_args(repo,root,'--standalone','--services',str(services))
            with patch.object(sys,'argv',args),patch.object(installer,'preflight'),patch.object(installer,'run'),patch.object(installer.subprocess,'check_output',return_value='sha256:'+'c'*64),patch.object(installer.subprocess,'Popen',return_value=Archive()):
                installer.main()
            stack=json.loads((root/'compose.json').read_text())
            mount=str(root/'services.json')+':/config/services.json:ro'
            self.assertIn(mount,stack['services']['worker']['volumes'])
            self.assertIn(str(repo)+':/project:ro',stack['services']['worker']['volumes'])

    def test_job_paths_are_remapped_together(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'installation'
            repo = Path(tmp) / 'repository'
            repo.mkdir()
            secret = repo / 'worker.env'
            secret.write_text('PROVIDER_KEY=example-value\n')
            secret.chmod(0o600)
            lock = repo / 'worker.lock'
            lock.touch()
            service = {'name': 'worker', 'profile': 'job', 'image': IMAGE,
                       'command': ['worker-once'], 'network': 'internal', 'timeout': 60,
                       'lock_file': str(lock), 'env_files': [str(secret), 'relative.env'],
                       'volumes': [{'type': 'bind', 'src': str(repo), 'dst': '/workspace'}]}
            services = Path(tmp) / 'services.json'
            services.write_text(json.dumps({'services': [service]}))
            args = self._install_args(repo, root, '--standalone', '--services', str(services))
            with patch.object(sys, 'argv', args), patch.object(installer, 'preflight'), \
                    patch.object(installer, 'run'), \
                    patch.object(installer.subprocess, 'check_output', return_value='sha256:' + 'c' * 64), \
                    patch.object(installer.subprocess, 'Popen', return_value=Archive()):
                installer.main()
            definitions = json.loads((root / 'services.json').read_text())
            self.assertEqual(definitions['project_root'], '/project')
            job = definitions['services'][0]
            self.assertEqual(job['lock_file'], '/project/worker.lock')
            self.assertEqual(job['env_files'], ['/project/worker.env', 'relative.env'])
            self.assertEqual(job['volumes'][0]['src'], '/project')
            from runsub_client.profiles import validate_services
            validate_services(definitions)

    def test_standalone_omits_sync_and_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'installation';repo=Path(tmp)/'repository';repo.mkdir()
            args=self._install_args(repo,root,'--standalone')
            with patch.object(sys,'argv',args),patch.object(installer,'preflight'),patch.object(installer,'run'),patch.object(installer.subprocess,'check_output',return_value='sha256:'+'c'*64),patch.object(installer.subprocess,'Popen',return_value=Archive()):
                installer.main()
            stack=json.loads((root/'compose.json').read_text())
            self.assertNotIn('sync',stack['services'])
            self.assertNotIn('secrets',stack)
            self.assertFalse((root/'token').exists())

    def test_idempotent_restart_and_project_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'installation';root.mkdir()
            (root/'client.json').write_text(json.dumps({'project_id':P}))
            (root/'compose.json').write_text('{}')
            calls=[]
            def fake_run(*args,**options):
                calls.append(args)
                return SimpleNamespace(returncode=0)
            with patch.object(sys,'argv',['install.py','--project-id',P,'--directory',str(root)]),patch.object(installer,'run',side_effect=fake_run):
                installer.main()
            self.assertTrue(any(args[1]=='compose' and 'up' in args for args in calls))
            with patch.object(sys,'argv',['install.py','--project-id','44444444-4444-4444-8444-444444444444','--directory',str(root)]):
                with self.assertRaises(SystemExit):
                    installer.main()

    def test_uninstall_requires_existing_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing=Path(tmp)/'missing'
            with patch.object(sys,'argv',['install.py','--project-id',P,'--directory',str(missing),'--uninstall']):
                with self.assertRaises(SystemExit):
                    installer.main()
            root=Path(tmp)/'installation';root.mkdir()
            (root/'client.json').write_text(json.dumps({'project_id':P}))
            (root/'compose.json').write_text('{}')
            with patch.object(sys,'argv',['install.py','--project-id',P,'--directory',str(root),'--uninstall']),patch.object(installer,'run') as run:
                installer.main()
            self.assertEqual(run.call_args.args[1],'compose')
            self.assertIn('down',run.call_args.args)

    def test_preflight_rejects_unsupported_arch_and_old_docker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(installer.platform,'machine',return_value='mips'):
                with self.assertRaisesRegex(ValueError,'architectures'):
                    installer.preflight(root)
            with patch.object(installer.platform,'machine',return_value='x86_64'), \
                    patch.object(installer.Path,'exists',return_value=True), \
                    patch.object(installer.shutil,'disk_usage',return_value=SimpleNamespace(free=3*1024**3)), \
                    patch.object(installer.subprocess,'check_output',return_value='20.10.0\n'), \
                    patch.object(installer,'run'):
                with self.assertRaisesRegex(ValueError,'Docker Engine 23'):
                    installer.preflight(root)

    def test_bootstrap_images_must_be_digest_pinned(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'installation';repo=Path(tmp)/'repository';repo.mkdir()
            args=['install.py','--project-id',P,'--repository',str(repo),'--directory',str(root),
                  '--python-image','python:3.12','--docker-cli-image',IMAGE,'--engine-image',IMAGE]
            with patch.object(sys,'argv',args),patch.object(installer,'preflight'):
                with self.assertRaises(SystemExit):
                    installer.main()

    def test_engine_runs_under_named_apparmor_profile_when_host_needs_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'installation';repo=Path(tmp)/'repository';repo.mkdir()
            args=self._install_args(repo,root,'--standalone')
            probes=[]
            def fake_probe(command,**options):
                probes.append(command);return SimpleNamespace(returncode=0,stderr='')
            with patch.object(sys,'argv',args),patch.object(installer,'engine_profile_required',return_value=True),patch.object(installer.subprocess,'run',side_effect=fake_probe),patch.object(installer,'preflight'),patch.object(installer,'run'),patch.object(installer.subprocess,'check_output',return_value='sha256:'+'c'*64),patch.object(installer.subprocess,'Popen',return_value=Archive()):
                installer.main()
            engine=json.loads((root/'compose.json').read_text())['services']['engine']
            self.assertEqual(engine['security_opt'],['apparmor=runsub-engine'])
            self.assertEqual(len(probes),1)
            for flag in ['apparmor=runsub-engine','--network','none','--pull','missing',IMAGE]:
                self.assertIn(flag,probes[0])

    def _failed_install(self,stderr_text):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'installation';repo=Path(tmp)/'repository';repo.mkdir()
            args=self._install_args(repo,root,'--standalone')
            failed=SimpleNamespace(returncode=125,stderr=stderr_text)
            stderr=io.StringIO()
            with patch.object(sys,'argv',args),patch.object(sys,'stderr',stderr),patch.object(installer,'engine_profile_required',return_value=True),patch.object(installer.subprocess,'run',return_value=failed),patch.object(installer,'preflight'),patch.object(installer,'run') as run:
                with self.assertRaises(SystemExit):
                    installer.main()
            self.assertFalse(root.exists())
            run.assert_not_called()
            return stderr.getvalue()

    def test_missing_apparmor_profile_stops_install_before_any_change(self):
        message=self._failed_install('docker: Error response from daemon: AppArmor enabled on system but the runsub-engine profile could not be loaded')
        self.assertIn('apparmor_parser -r /etc/apparmor.d/runsub-engine',message)

    def test_image_pull_failure_is_not_reported_as_missing_profile(self):
        message=self._failed_install('docker: Error response from daemon: manifest unknown')
        self.assertIn('manifest unknown',message)
        self.assertNotIn('apparmor_parser',message)

    def test_profile_required_only_on_restricted_hosts_whose_docker_uses_apparmor(self):
        def check(sysctl,security_options):
            def read_text(path):
                if sysctl is None:raise FileNotFoundError(path)
                return sysctl
            with patch.object(installer.Path,'read_text',read_text),patch.object(installer.subprocess,'check_output',return_value=security_options) as info:
                return engine_profile_required(),info.called
        apparmor='["name=apparmor","name=seccomp,profile=builtin"]'
        self.assertEqual(check('1\n',apparmor),(True,True))
        self.assertEqual(check('0\n',apparmor),(False,False))  # Ubuntu with the restriction off
        self.assertEqual(check(None,apparmor),(False,False))    # AppArmor 3 hosts: Debian 12, Ubuntu 22.04
        self.assertEqual(check('1\n','["name=seccomp,profile=builtin"]')[0],False)  # Docker without AppArmor

    def test_engine_has_no_apparmor_option_when_host_does_not_need_it(self):
        with patch.object(installer.subprocess,'run') as probe:
            self.assertEqual(installer.engine_security_opt(IMAGE),[])
        probe.assert_not_called()

    def test_rerun_upgrades_existing_engine_to_the_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'installation';root.mkdir()
            (root/'client.json').write_text(json.dumps({'project_id':P}))
            compose={'services':{'engine':{'image':IMAGE,'privileged':True,'security_opt':['apparmor:unconfined','seccomp:unconfined']},'worker':{'image':IMAGE}}}
            (root/'compose.json').write_text(json.dumps(compose))
            ok=SimpleNamespace(returncode=0,stderr='')
            with patch.object(sys,'argv',['install.py','--project-id',P,'--directory',str(root)]),patch('builtins.print'),patch.object(installer,'engine_profile_required',return_value=True),patch.object(installer.subprocess,'run',return_value=ok),patch.object(installer,'run') as run:
                installer.main()
                installer.main()  # idempotent
            updated=json.loads((root/'compose.json').read_text())
            self.assertEqual(updated['services']['engine']['security_opt'],['seccomp:unconfined','apparmor=runsub-engine'])
            self.assertEqual(updated['services']['worker'],compose['services']['worker'])
            self.assertIn('up',run.call_args.args)

    def test_shipped_apparmor_profile_allows_userns(self):
        profile=(Path(__file__).resolve().parents[1]/'apparmor'/'runsub-engine').read_text()
        self.assertRegex(profile,r'profile runsub-engine flags=\(unconfined\)')
        self.assertRegex(profile,r'(?m)^\s*userns,')

if __name__=='__main__':unittest.main()
