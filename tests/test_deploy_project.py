"""Phase 3 project-scoped deploy: order, busy lock, rollback, isolation."""
import fcntl
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from runsub_client import profiles
from runsub_client.state import State
from runsub_client.supervisor import DeployBusy, Supervisor

P = '11111111-1111-4111-8111-111111111111'
Q = '22222222-2222-4222-8222-222222222222'
IMAGE_A = 'registry.example/db@sha256:' + 'a' * 64
IMAGE_B = 'registry.example/web@sha256:' + 'b' * 64
IMAGE_C = 'registry.example/web@sha256:' + 'c' * 64


def service(name='worker', **patch):
    base = {
        'name': name,
        'profile': 'service',
        'image': IMAGE_A if name == 'data' else IMAGE_B,
        'network': 'internal',
        'owned': True,
    }
    base.update(patch)
    return base


class DeployProjectTests(unittest.TestCase):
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
        return Supervisor(cfg, self.state, run=run, process_env={}), run

    def test_deploy_order_follows_depends_on(self):
        services = [
            service(name='frontend', depends_on=['data'], image=IMAGE_B),
            service(name='data', image=IMAGE_A),
        ]
        s, _ = self._supervisor(services)
        s.network_and_volumes = Mock()
        s.image_ready = Mock(return_value=True)
        s.deploy = Mock(return_value=True)
        s._persist_status = Mock()
        result = s.deploy_project()
        self.assertTrue(result['ok'])
        self.assertEqual(result['status'], 'idle')
        self.assertEqual(
            [call.args[0]['name'] for call in s.deploy.call_args_list],
            ['data', 'frontend'],
        )
        self.assertEqual(s.deploy_status()['status'], 'idle')

    def test_busy_lock_rejects_concurrent_deploy(self):
        s, _ = self._supervisor([service(name='data')])
        with open(s.deploy_lock_path(), 'w') as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(DeployBusy):
                s.deploy_project()
            self.assertEqual(s.deploy_status()['status'], 'idle')

    def test_stale_busy_cleared_when_lock_free(self):
        s, _ = self._supervisor([service(name='data')])
        s._set_deploy_status('busy', 'crashed')
        s.network_and_volumes = Mock()
        s.image_ready = Mock(return_value=True)
        s.deploy = Mock(return_value=True)
        s._persist_status = Mock()
        result = s.deploy_project()
        self.assertTrue(result['ok'])
        self.assertEqual(result['status'], 'idle')

    def test_mid_batch_failure_rolls_back_switched_siblings(self):
        services = [
            service(name='frontend', depends_on=['data'], image=IMAGE_C),
            service(name='data', image=IMAGE_A),
        ]
        s, _ = self._supervisor(services)
        old_data = service(name='data', image=IMAGE_A)
        old_frontend = service(name='frontend', depends_on=['data'], image=IMAGE_B)
        with self.state.db() as db:
            db.execute('INSERT INTO service_good VALUES(?,?)', ('data', json.dumps(old_data)))
            db.execute(
                'INSERT INTO service_good VALUES(?,?)',
                ('frontend', json.dumps(old_frontend)),
            )
        s.network_and_volumes = Mock()
        s.image_ready = Mock(return_value=True)
        s.deploy = Mock(side_effect=[True, False])
        s._restore_service_good = Mock(return_value=True)
        s._persist_status = Mock()
        result = s.deploy_project()
        self.assertFalse(result['ok'])
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(
            [call.args[0]['name'] for call in s.deploy.call_args_list],
            ['data', 'frontend'],
        )
        s._restore_service_good.assert_called_once_with(old_data)
        self.assertIn(('rollback', 'data', True), result['outcomes'])
        self.assertEqual(s.deploy_status()['status'], 'failed')

    def test_wrap_observe_refuses_project_deploy(self):
        s, _ = self._supervisor(
            [service(name='data', enabled=False)],
            wrap={'compose_project': 'demo'},
        )
        with self.assertRaisesRegex(ValueError, 'Wrap observe'):
            s.deploy_project()

    def test_skip_and_names_filter(self):
        services = [
            service(name='api', image=IMAGE_B),
            service(name='frontend', depends_on=['data'], image=IMAGE_B),
            service(name='data', image=IMAGE_A),
        ]
        s, _ = self._supervisor(services)
        s.network_and_volumes = Mock()
        s.image_ready = Mock(return_value=True)
        s.deploy = Mock(return_value=True)
        s._persist_status = Mock()
        result = s.deploy_project(names=['data', 'frontend', 'api'], skip=['api'])
        self.assertTrue(result['ok'])
        self.assertEqual(
            [call.args[0]['name'] for call in s.deploy.call_args_list],
            ['data', 'frontend'],
        )

    def test_pull_by_digest_required_before_recreate(self):
        s, run = self._supervisor([service(name='data')], allow_image_pull=False)
        s.network_and_volumes = Mock()
        s.deploy = Mock(return_value=True)
        s._persist_status = Mock()

        def run_docker(argv, env=None):
            if argv[:3] == ['docker', 'image', 'inspect']:
                return SimpleNamespace(returncode=1, stdout=b'')
            if argv[:2] == ['docker', 'pull']:
                return SimpleNamespace(returncode=0, stdout=b'')
            return SimpleNamespace(returncode=0, stdout=b'[]')

        s.run = run_docker
        result = s.deploy_project(pull=False)
        self.assertFalse(result['ok'])
        self.assertEqual(result['status'], 'failed')
        s.deploy.assert_not_called()

        s._set_deploy_status('idle', '')
        result = s.deploy_project(pull=True)
        self.assertTrue(result['ok'])
        s.deploy.assert_called_once()

    def test_tag_only_image_refused(self):
        s, _ = self._supervisor([service(name='data')])
        with self.assertRaisesRegex(ValueError, 'digest-pinned'):
            s.image_ready('registry.example/db:latest')

    def test_socket_and_allow_docker_socket_still_rejected(self):
        with self.assertRaisesRegex(ValueError, 'Docker socket'):
            profiles.validate_service(
                service(name='data', docker_socket=True),
                P,
                str(self.root),
            )
        with self.assertRaisesRegex(ValueError, 'Docker socket'):
            profiles.validate_services({
                'project_id': P,
                'project_root': str(self.root),
                'allow_docker_socket': True,
                'services': [service(name='data')],
            })

    def test_foreign_project_identity_mismatch(self):
        with self.assertRaisesRegex(ValueError, 'Project identity'):
            Supervisor(
                {
                    'project_id': Q,
                    'project_root': str(self.root),
                    'services': [service(name='data')],
                },
                self.state,
                run=Mock(),
                process_env={},
            )

    def test_disabled_services_skipped(self):
        services = [
            service(name='data', enabled=False),
            service(name='frontend', depends_on=['data'], image=IMAGE_B),
        ]
        s, _ = self._supervisor(services)
        s.network_and_volumes = Mock()
        s.image_ready = Mock(return_value=True)
        s.deploy = Mock(return_value=True)
        s._persist_status = Mock()
        # frontend depends on data; data disabled so only frontend is selected
        result = s.deploy_project()
        self.assertTrue(result['ok'])
        self.assertEqual(
            [call.args[0]['name'] for call in s.deploy.call_args_list],
            ['frontend'],
        )

    def test_stop_rm_refuses_foreign_project_labels(self):
        """P1: same expected name with foreign runsub.project must not be deleted."""
        s, _ = self._supervisor([service(name='data')])
        foreign = json.dumps([{
            'Config': {'Labels': {'runsub.project': Q, 'runsub.service': 'data'}},
        }]).encode()
        calls = []

        def run_docker(argv, env=None):
            calls.append(argv)
            if argv[:2] == ['docker', 'inspect']:
                return SimpleNamespace(returncode=0, stdout=foreign)
            return SimpleNamespace(returncode=0, stdout=b'[]')

        s.run = run_docker
        s.image_ready = Mock(return_value=True)
        with self.assertRaisesRegex(ValueError, 'another project'):
            s.deploy(service(name='data'))
        self.assertFalse(any(argv[:2] == ['docker', 'stop'] for argv in calls))
        self.assertFalse(any(argv[:2] == ['docker', 'rm'] for argv in calls))

    def test_mid_batch_exception_rolls_back_switched_siblings(self):
        """P1: exception after partial switch still restores service_good snapshots."""
        services = [
            service(name='frontend', depends_on=['data'], image=IMAGE_C),
            service(name='data', image=IMAGE_A),
        ]
        s, _ = self._supervisor(services)
        old_data = service(name='data', image=IMAGE_A)
        with self.state.db() as db:
            db.execute('INSERT INTO service_good VALUES(?,?)', ('data', json.dumps(old_data)))
        s.network_and_volumes = Mock()
        s.image_ready = Mock(return_value=True)
        s.deploy = Mock(side_effect=[True, RuntimeError('docker timeout')])
        s._restore_service_good = Mock(return_value=True)
        s._persist_status = Mock()
        with self.assertRaisesRegex(RuntimeError, 'docker timeout'):
            s.deploy_project()
        # data switched successfully; frontend raised — roll back frontend then data
        self.assertEqual(
            [call.args[0] for call in s._restore_service_good.call_args_list],
            [None, old_data],
        )
        self.assertEqual(s.deploy_status()['status'], 'failed')

    def test_reconcile_skips_mutate_while_deploy_lock_held(self):
        """P1: reconcile must not create/deploy while deploy lock is held."""
        s, _ = self._supervisor([service(name='data')])
        s.network_and_volumes = Mock()
        s.observe = Mock(return_value={})
        s.start = Mock(return_value=True)
        with open(s.deploy_lock_path(), 'w') as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            outcomes = s.reconcile()
            self.assertEqual(outcomes, [])
            s.start.assert_not_called()
            s.network_and_volumes.assert_not_called()

    def test_deploy_status_recovers_stale_busy_when_lock_free(self):
        """P2: CLI/status read must not report busy when the lock is free."""
        s, _ = self._supervisor([service(name='data')])
        s._set_deploy_status('busy', 'crashed mid-deploy')
        status = s.deploy_status()
        self.assertEqual(status['status'], 'failed')
        self.assertIn('stale busy', status['detail'])
        self.assertEqual(s.deploy_status()['status'], 'failed')

    def test_deploy_status_does_not_overwrite_live_busy(self):
        """P2: lock held by live deploy → report busy; do not write failed."""
        s, _ = self._supervisor([service(name='data')])
        s._set_deploy_status('busy', 'live-deploy')
        with open(s.deploy_lock_path(), 'w') as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            status = s.deploy_status()
            self.assertEqual(status['status'], 'busy')
            self.assertEqual(status['detail'], 'live-deploy')
        with self.state.db() as db:
            row = db.execute('SELECT status,detail FROM deploy_state WHERE id=1').fetchone()
        self.assertEqual(row[0], 'busy')
        self.assertEqual(row[1], 'live-deploy')

    def test_rollback_continues_after_one_restore_exception(self):
        """P1: one restore raise must not skip remaining siblings; status → failed."""
        services = [
            service(name='frontend', depends_on=['api'], image=IMAGE_C),
            service(name='api', depends_on=['data'], image=IMAGE_B),
            service(name='data', image=IMAGE_A),
        ]
        s, _ = self._supervisor(services)
        old_data = service(name='data', image=IMAGE_A)
        old_api = service(name='api', depends_on=['data'], image=IMAGE_B)
        with self.state.db() as db:
            db.execute('INSERT INTO service_good VALUES(?,?)', ('data', json.dumps(old_data)))
            db.execute('INSERT INTO service_good VALUES(?,?)', ('api', json.dumps(old_api)))
        s.network_and_volumes = Mock()
        s.image_ready = Mock(return_value=True)
        s.deploy = Mock(side_effect=[True, True, False])
        attempted = []

        def restore(definition):
            name = definition['name'] if definition else None
            attempted.append(name)
            if name == 'api':
                raise ValueError('foreign labels on restore')
            return True

        s._restore_service_good = restore
        s._persist_status = Mock()
        result = s.deploy_project()
        self.assertFalse(result['ok'])
        self.assertEqual(attempted, ['api', 'data'])
        self.assertIn(('rollback', 'api', False), result['outcomes'])
        self.assertIn(('rollback', 'data', True), result['outcomes'])
        self.assertEqual(s.deploy_status()['status'], 'failed')

    def test_exception_path_sets_failed_even_if_rollback_raises(self):
        """P1: SQLite must not stay busy when rollback itself explodes."""
        services = [
            service(name='frontend', depends_on=['data'], image=IMAGE_C),
            service(name='data', image=IMAGE_A),
        ]
        s, _ = self._supervisor(services)
        old_data = service(name='data', image=IMAGE_A)
        with self.state.db() as db:
            db.execute('INSERT INTO service_good VALUES(?,?)', ('data', json.dumps(old_data)))
        s.network_and_volumes = Mock()
        s.image_ready = Mock(return_value=True)
        s.deploy = Mock(side_effect=[True, RuntimeError('docker timeout')])
        # Bypass per-sibling catch to force outer finally to clear busy.
        s._rollback_switched = Mock(side_effect=RuntimeError('rollback boom'))
        s._persist_status = Mock()
        with self.assertRaisesRegex(RuntimeError, 'docker timeout'):
            s.deploy_project()
        self.assertEqual(s.deploy_status()['status'], 'failed')


if __name__ == '__main__':
    unittest.main()
