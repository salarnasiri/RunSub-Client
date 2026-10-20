import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import importlib.util

spec=importlib.util.spec_from_file_location('installer',Path(__file__).resolve().parents[1]/'install.py')
installer=importlib.util.module_from_spec(spec);spec.loader.exec_module(installer)

class InstallTests(unittest.TestCase):
    def test_generated_stack_is_project_local(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'installation';repo=Path(tmp)/'repository';repo.mkdir()
            image='registry.example/python@sha256:'+'a'*64
            args=['install.py','--project-id','11111111-1111-4111-8111-111111111111','--repository',str(repo),'--directory',str(root),'--python-image',image,'--docker-cli-image',image,'--engine-image',image]
            class Archive:
                stdout=io.BytesIO()
                def __enter__(self):return self
                def __exit__(self,*args):pass
                def wait(self):return 0
            with patch.object(sys,'argv',args),patch.object(installer.getpass,'getpass',return_value='22222222-2222-4222-8222-222222222222.'+'b'*64),patch.object(installer,'preflight'),patch.object(installer.Control,'post',return_value={'projectId':'11111111-1111-4111-8111-111111111111','type':'client'}),patch.object(installer,'run'),patch.object(installer.subprocess,'check_output',return_value='sha256:'+'c'*64),patch.object(installer.subprocess,'Popen',return_value=Archive()):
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

if __name__=='__main__':unittest.main()
