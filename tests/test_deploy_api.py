"""Phase 3 loopback deploy API: auth fail-closed, busy 409, async 202 (mocked)."""
import fcntl
import json
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import Mock

from runsub_client import profiles
from runsub_client.deploy_api import (
    DEFAULT_HOST,
    DeployApiConfigError,
    DeployApiServer,
    parse_deploy_body,
    require_secret,
    secret_matches,
)
from runsub_client.state import State
from runsub_client.supervisor import DeployBusy, Supervisor

P = '11111111-1111-4111-8111-111111111111'
IMAGE = 'registry.example/web@sha256:' + 'a' * 64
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


class SecretHelpersTests(unittest.TestCase):
    def test_require_secret_fail_closed(self):
        weak = [
            None,
            '',
            '  ',
            'changeme',
            'CHANGEME',
            'secret',
            'password',
            'deploy',
            'x',
            '1',
            '123456',
            'short',
            '1234567890123456',  # digit-only
            'aaaaaaaaaaaaaaaa',  # low unique alphabet
            'abababababababab',  # only 2 unique chars
        ]
        for value in weak:
            with self.assertRaises(DeployApiConfigError):
                require_secret(value)
        self.assertEqual(require_secret('  good-enough-secret  '), 'good-enough-secret')

    def test_secret_matches_constant_time_shape(self):
        self.assertTrue(secret_matches(SECRET, SECRET))
        self.assertFalse(secret_matches('wrong', SECRET))
        self.assertFalse(secret_matches(None, SECRET))
        self.assertFalse(secret_matches(SECRET + 'x', SECRET))

    def test_parse_deploy_body(self):
        self.assertEqual(parse_deploy_body(b''), {})
        self.assertEqual(parse_deploy_body(b'{}'), {})
        self.assertEqual(
            parse_deploy_body(b'{"names":["web"],"skip":["api"],"pull":true}'),
            {'names': ['web'], 'skip': ['api'], 'pull': True},
        )
        with self.assertRaises(ValueError):
            parse_deploy_body(b'{')
        with self.assertRaises(ValueError):
            parse_deploy_body(b'[]')
        with self.assertRaises(ValueError):
            parse_deploy_body(b'{"names":"web"}')
        with self.assertRaises(ValueError):
            parse_deploy_body(b'{"extra":1}')


class DeployApiServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = State(self.root / 'state.sqlite', P)
        cfg = {
            'project_id': P,
            'project_root': str(self.root),
            'services': [service()],
            'allow_image_pull': True,
        }
        self.supervisor = Supervisor(cfg, self.state, process_env={})
        self.api = DeployApiServer(self.supervisor, SECRET, port=0)
        self.handler = self.api.make_handler()
        self.httpd = None
        self.thread = None

    def tearDown(self):
        if self.httpd is not None:
            self.httpd.shutdown()
            self.thread.join(timeout=5)
            self.httpd.server_close()

    def _start(self):
        from http.server import HTTPServer

        self.httpd = HTTPServer((DEFAULT_HOST, 0), self.handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def _wait_accept_free(self, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.api._accept.acquire(blocking=False):
                self.api._accept.release()
                return
            time.sleep(0.01)
        self.fail('accept lock did not release')

    def _request(self, method, path, body=None, secret=SECRET, headers=None):
        conn = HTTPConnection(DEFAULT_HOST, self.port, timeout=5)
        hdrs = dict(headers or {})
        if secret is not None:
            hdrs['x-deploy-secret'] = secret
        payload = None
        if body is not None:
            payload = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode()
            hdrs.setdefault('Content-Type', 'application/json')
            hdrs['Content-Length'] = str(len(payload))
        conn.request(method, path, body=payload, headers=hdrs)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        try:
            data = json.loads(raw.decode() or 'null')
        except json.JSONDecodeError:
            data = raw
        return response.status, data

    def test_refuse_non_loopback_host(self):
        with self.assertRaises(DeployApiConfigError):
            DeployApiServer(self.supervisor, SECRET, host='0.0.0.0', port=1)

    def test_serve_forever_fail_closed_without_secret(self):
        with self.assertRaises(DeployApiConfigError):
            DeployApiServer(self.supervisor, '', port=1)
        with self.assertRaises(DeployApiConfigError):
            DeployApiServer(self.supervisor, 'x', port=1)

    def test_auth_missing_or_wrong_secret_is_401(self):
        self.api.try_accept_deploy = Mock(return_value='accepted')
        self._start()
        for secret in (None, 'wrong-secret'):
            status, body = self._request('POST', '/v1/deploy', body={}, secret=secret)
            self.assertEqual(status, 401)
            self.assertEqual(body['error'], 'unauthorized')
            status, body = self._request('GET', '/v1/deploy/status', secret=secret)
            self.assertEqual(status, 401)
        self.api.try_accept_deploy.assert_not_called()

    def test_busy_returns_409(self):
        self.api.try_accept_deploy = Mock(return_value='busy')
        self._start()
        status, body = self._request('POST', '/v1/deploy', body={'pull': True})
        self.assertEqual(status, 409)
        self.assertEqual(body['error'], 'deploy_already_running')
        self.assertEqual(body['status'], 'busy')
        self.api.try_accept_deploy.assert_called_once()

    def test_success_returns_202_and_invokes_deploy_project(self):
        started = threading.Event()
        finished = threading.Event()

        def fake_deploy(**kwargs):
            started.set()
            self.assertEqual(kwargs.get('pull'), True)
            self.assertEqual(kwargs.get('names'), ['worker'])
            self.assertIn('lock_handle', kwargs)
            finished.wait(timeout=2)
            return {'ok': True, 'status': 'idle', 'outcomes': [], 'detail': ''}

        self.supervisor.deploy_project = Mock(side_effect=fake_deploy)
        self._start()
        status, body = self._request(
            'POST',
            '/v1/deploy',
            body={'pull': True, 'names': ['worker']},
        )
        self.assertEqual(status, 202)
        self.assertTrue(body['ok'])
        self.assertTrue(body['accepted'])
        self.assertTrue(started.wait(timeout=2))
        # Second POST while first still in flight → 409
        status2, body2 = self._request('POST', '/v1/deploy', body={})
        self.assertEqual(status2, 409)
        finished.set()
        self._wait_accept_free()
        self.supervisor.deploy_project.assert_called()

    def test_accept_holds_lock_before_worker_runs(self):
        started = threading.Event()
        finished = threading.Event()
        held_before_run = []

        def fake_deploy(**kwargs):
            handle = kwargs.get('lock_handle')
            self.assertIsNotNone(handle)
            with open(self.supervisor.deploy_lock_path(), 'w') as other:
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held_before_run.append(False)
                    fcntl.flock(other, fcntl.LOCK_UN)
                except BlockingIOError:
                    held_before_run.append(True)
            started.set()
            finished.wait(timeout=2)
            return {'ok': True, 'status': 'idle', 'outcomes': [], 'detail': ''}

        self.supervisor.deploy_project = Mock(side_effect=fake_deploy)
        outcome = self.api.try_accept_deploy({'pull': True})
        self.assertEqual(outcome, 'accepted')
        self.assertTrue(started.wait(timeout=2))
        self.assertEqual(held_before_run, [True])
        finished.set()
        self._wait_accept_free()

    def test_deploy_busy_after_accept_marks_failed_not_idle_ok(self):
        self.supervisor.deploy_project = Mock(side_effect=DeployBusy('contended'))
        self.assertEqual(self.api.try_accept_deploy({}), 'accepted')
        self._wait_accept_free()
        payload = self.api.status_payload()
        self.assertEqual(payload['status'], 'failed')
        self.assertFalse(payload['ok'])
        self.assertIn('deploy_already_running', payload.get('detail', ''))

    def test_success_after_failure_clears_sticky_last_error(self):
        """P2: GET after a later successful deploy must be idle/ok, not stale failed."""
        self.supervisor.deploy_project = Mock(
            side_effect=[
                DeployBusy('contended'),
                {'ok': True, 'status': 'idle', 'outcomes': [], 'detail': ''},
            ]
        )
        self.assertEqual(self.api.try_accept_deploy({}), 'accepted')
        self._wait_accept_free()
        self.assertEqual(self.api.status_payload()['status'], 'failed')
        self.assertFalse(self.api.status_payload()['ok'])

        # Simulate SQLite idle after the successful second deploy (mock does not write DB).
        self.supervisor._set_deploy_status('idle', '')
        self.assertEqual(self.api.try_accept_deploy({}), 'accepted')
        self._wait_accept_free()
        payload = self.api.status_payload()
        self.assertEqual(payload['status'], 'idle')
        self.assertTrue(payload['ok'])
        self.assertEqual(self.api._last_error, '')

    def test_empty_names_is_400_not_202(self):
        self.supervisor.deploy_project = Mock()
        self._start()
        status, body = self._request('POST', '/v1/deploy', body={'names': []})
        self.assertEqual(status, 400)
        self.assertIn('Empty', body['error'])
        self.supervisor.deploy_project.assert_not_called()
        status, body = self._request('GET', '/v1/deploy/status')
        self.assertEqual(status, 200)
        self.assertEqual(body['status'], 'idle')
        self.assertTrue(body['ok'])

    def test_unknown_names_and_wrap_refuse_are_400(self):
        self.supervisor.deploy_project = Mock()
        self._start()
        status, body = self._request('POST', '/v1/deploy', body={'names': ['nope']})
        self.assertEqual(status, 400)
        self.assertIn('Unknown', body['error'])

        wrap_cfg = {
            'project_id': P,
            'project_root': str(self.root),
            'services': [service()],
            'wrap': {'compose_project': 'demo', 'mutate': False},
        }
        wrap_supervisor = Supervisor(wrap_cfg, self.state, process_env={})
        wrap_api = DeployApiServer(wrap_supervisor, SECRET, port=0)
        with self.assertRaisesRegex(ValueError, 'Wrap observe'):
            wrap_api.validate_options({})

    def test_status_endpoint(self):
        self._start()
        status, body = self._request('GET', '/v1/deploy/status')
        self.assertEqual(status, 200)
        self.assertEqual(body['status'], 'idle')
        self.assertTrue(body['ok'])

    def test_try_accept_busy_when_file_lock_held(self):
        with open(self.supervisor.deploy_lock_path(), 'w') as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.api.try_accept_deploy({}), 'busy')

    def test_try_accept_busy_when_status_busy_and_lock_held(self):
        self.supervisor._set_deploy_status('busy', 'live')
        with open(self.supervisor.deploy_lock_path(), 'w') as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.api.try_accept_deploy({}), 'busy')

    def test_invalid_json_is_400(self):
        self._start()
        status, body = self._request('POST', '/v1/deploy', body=b'{not-json')
        self.assertEqual(status, 400)
        self.assertEqual(body['error'], 'invalid_json')

    def test_unknown_path_and_method(self):
        self._start()
        status, body = self._request('POST', '/hooks/other', body={})
        self.assertEqual(status, 404)
        status, body = self._request('PUT', '/v1/deploy', body={})
        self.assertEqual(status, 405)

    def test_socket_options_still_rejected_unchanged(self):
        with self.assertRaisesRegex(ValueError, 'Docker socket|socket'):
            profiles.validate_service(
                service(docker_socket=True),
                P,
                str(self.root),
            )
        with self.assertRaisesRegex(ValueError, 'Docker socket'):
            profiles.validate_services(
                {
                    'project_id': P,
                    'project_root': str(self.root),
                    'allow_docker_socket': True,
                    'services': [service()],
                }
            )


if __name__ == '__main__':
    unittest.main()
