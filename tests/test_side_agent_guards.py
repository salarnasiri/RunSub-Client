"""Side-admin mutate boundary: owned allowlist + hard refuse of web/db/nginx."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from runsub_client import profiles
from runsub_client.deploy_api import DeployApiServer
from runsub_client.state import State
from runsub_client.supervisor import Supervisor

P = '11111111-1111-4111-8111-111111111111'
IMAGE = 'registry.example/worker@sha256:' + 'a' * 64
SECRET = 'test-deploy-secret-not-weak-value'


def service(name='worker', **patch):
    base = {
        'name': name,
        'profile': 'service',
        'image': IMAGE,
        'network': 'internal',
        'owned': True,
    }
    base.update(patch)
    return base


class SideAgentGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = State(self.root / 'state.sqlite', P)

    def _supervisor(self, services, **config):
        run = Mock(return_value=SimpleNamespace(returncode=0, stdout=b'[]'))
        cfg = {
            'project_id': P,
            'project_root': str(self.root),
            'services': services,
            'allow_image_pull': True,
            **config,
        }
        return Supervisor(cfg, self.state, run=run, process_env={})

    def test_reserved_names_cannot_be_marked_owned(self):
        for name in ('web', 'db', 'nginx'):
            with self.assertRaisesRegex(ValueError, 'App runtime service'):
                profiles.validate_service(
                    service(name=name, owned=True),
                    P,
                    str(self.root),
                )
            # Observe stubs remain valid when not owned.
            ok = profiles.validate_service(
                service(name=name, owned=False, enabled=False),
                P,
                str(self.root),
            )
            self.assertFalse(ok['owned'])

    def test_validate_deploy_args_refuses_web_db_nginx(self):
        services = [
            service(name='crawler'),
            service(name='web', owned=False, enabled=False),
            service(name='db', owned=False, enabled=False),
            service(name='nginx', owned=False, enabled=False),
        ]
        s = self._supervisor(services)
        for name in ('web', 'db', 'nginx'):
            with self.assertRaisesRegex(ValueError, 'app runtime'):
                s.validate_deploy_args(names=[name])
        with self.assertRaisesRegex(ValueError, 'app runtime'):
            s.validate_deploy_args(names=['crawler', 'web'])

    def test_validate_deploy_args_refuses_non_owned_even_if_labelled(self):
        s = self._supervisor([
            service(name='crawler'),
            service(name='helper', owned=False),
        ])
        with self.assertRaisesRegex(ValueError, 'not an owned side agent'):
            s.validate_deploy_args(names=['helper'])

    def test_omitted_names_fail_closed_without_owned_set(self):
        s = self._supervisor([
            service(name='web', owned=False, enabled=False),
            service(name='helper', owned=False),
        ])
        with self.assertRaisesRegex(ValueError, 'No owned side agents'):
            s.validate_deploy_args()

    def test_omitted_names_select_owned_only_not_app_stubs(self):
        services = [
            service(name='crawler'),
            service(name='web', owned=False, enabled=True),
            service(name='db', owned=False, enabled=True),
        ]
        s = self._supervisor(services)
        s.network_and_volumes = Mock()
        s.image_ready = Mock(return_value=True)
        s.deploy = Mock(return_value=True)
        s._persist_status = Mock()
        result = s.deploy_project()
        self.assertTrue(result['ok'])
        self.assertEqual([call.args[0]['name'] for call in s.deploy.call_args_list], ['crawler'])

    def test_deploy_project_does_not_expand_depends_on_into_app(self):
        services = [
            service(name='crawler', depends_on=['db']),
            service(name='db', owned=False, enabled=True),
        ]
        s = self._supervisor(services)
        s.network_and_volumes = Mock()
        s.image_ready = Mock(return_value=True)
        s.deploy = Mock(return_value=True)
        s._persist_status = Mock()
        result = s.deploy_project(names=['crawler'])
        self.assertTrue(result['ok'])
        self.assertEqual([call.args[0]['name'] for call in s.deploy.call_args_list], ['crawler'])

    def test_start_stop_deploy_refuse_app_runtime(self):
        s = self._supervisor([
            service(name='web', owned=False, enabled=False),
            service(name='crawler'),
        ])
        with self.assertRaisesRegex(ValueError, 'app runtime'):
            s.start(service(name='web', owned=False))
        with self.assertRaisesRegex(ValueError, 'app runtime'):
            s.stop('web')
        with self.assertRaisesRegex(ValueError, 'app runtime'):
            s.deploy(service(name='web', owned=False))
        with self.assertRaisesRegex(ValueError, 'app runtime'):
            s.resume('web')

    def test_reconcile_skips_non_owned_and_app_stubs(self):
        services = [
            service(name='crawler'),
            service(name='web', owned=False),
            service(name='db', owned=False),
        ]
        s = self._supervisor(services)
        s.network_and_volumes = Mock()
        s.observe = Mock(return_value={})
        s.start = Mock(return_value=True)
        s.health_ready = Mock(return_value=True)
        s.command = Mock(return_value=([], {}, 'fp'))
        outcomes = s.reconcile()
        self.assertEqual([item[1] for item in outcomes], ['crawler'])
        self.assertEqual(s.start.call_count, 1)
        self.assertEqual(s.start.call_args.args[0]['name'], 'crawler')

    def test_loopback_api_refuses_web_before_202(self):
        services = [
            service(name='crawler'),
            service(name='web', owned=False, enabled=False),
        ]
        s = self._supervisor(services)
        api = DeployApiServer(s, SECRET, port=0)
        s.deploy_project = Mock()
        with self.assertRaisesRegex(ValueError, 'app runtime'):
            api.validate_options({'names': ['web']})
        s.deploy_project.assert_not_called()

    def test_labels_alone_do_not_grant_deploy(self):
        """Matching runsub.project labels on a non-owned id still refuse at validate."""
        s = self._supervisor([service(name='helper', owned=False)])
        # Pretend a labelled sibling exists; deploy_project must still refuse.
        with self.assertRaisesRegex(ValueError, 'No owned side agents|not an owned'):
            s.deploy_project(names=['helper'])


if __name__ == '__main__':
    unittest.main()
