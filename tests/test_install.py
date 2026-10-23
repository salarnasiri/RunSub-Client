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

P='11111111-1111-4111-8111-111111111111'
IMAGE='registry.example/python@sha256:'+'a'*64

class Archive:
    stdout=io.BytesIO()
    def __enter__(self):return self
    def __exit__(self,*args):pass
    def wait(self):return 0

class InstallTests(unittest.TestCase):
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

if __name__=='__main__':unittest.main()
