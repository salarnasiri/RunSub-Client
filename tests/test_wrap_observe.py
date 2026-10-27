"""Phase 0 wrap: map external Compose containers for status; never mutate them."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from runsub_client import profiles
from runsub_client.state import State
from runsub_client.supervisor import Supervisor

P = '11111111-1111-4111-8111-111111111111'
IMAGE = 'registry.example/worker@sha256:' + 'a' * 64


def service(**patch):
    return {'name': 'web', 'profile': 'agent', 'image': IMAGE, 'network': 'internal', 'enabled': False, **patch}


def ok(stdout=b''):
    return SimpleNamespace(returncode=0, stdout=stdout)


def inspect_item(name, *, project=None, compose_service=None, runsub_project=None, runsub_service=None,
                 status='running', health='healthy', fingerprint=None):
    labels = {}
    if project is not None:
        labels['com.docker.compose.project'] = project
    if compose_service is not None:
        labels['com.docker.compose.service'] = compose_service
    if runsub_project is not None:
        labels['runsub.project'] = runsub_project
    if runsub_service is not None:
        labels['runsub.service'] = runsub_service
    if fingerprint is not None:
        labels['runsub.fingerprint'] = fingerprint
    state = {'Status': status}
    if health is not None:
        state['Health'] = {'Status': health}
    return {'Name': '/' + name, 'Config': {'Labels': labels}, 'State': state}


class WrapObserveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = State(self.root / 'state.sqlite', P)

    def _supervisor(self, wrap, run, process_env=None, services=None):
        config = {
            'project_id': P,
            'project_root': str(self.root),
            'services': services or [service()],
            'wrap': wrap,
        }
        return Supervisor(config, self.state, run=run, process_env=process_env or {})

    def test_validate_wrap_requires_project_or_prefix(self):
        with self.assertRaisesRegex(ValueError, 'compose_project or name_prefix'):
            profiles.validate_wrap({})
        with self.assertRaisesRegex(ValueError, 'docker_host'):
            profiles.validate_wrap({'compose_project': 'demo', 'docker_host': '/var/run/docker.sock'})
        ok_wrap = profiles.validate_wrap({
            'compose_project': 'demo',
            'docker_host': 'unix:///run/host-docker.sock',
        })
        self.assertFalse(ok_wrap['mutate'])
        profiles.validate_services({
            'project_id': P,
            'project_root': str(self.root),
            'wrap': {'name_prefix': 'demo-'},
            'services': [service()],
        })

    def test_compose_label_mapping_reports_health(self):
        calls = []

        def run(argv, env=None):
            calls.append((argv, env))
            if argv[:3] == ['docker', 'ps', '--all'] and any('com.docker.compose.project=demo' in part for part in argv):
                return ok(b'demo-web-1\n')
            if argv[:2] == ['docker', 'inspect']:
                return ok(json.dumps([
                    inspect_item('demo-web-1', project='demo', compose_service='web'),
                ]).encode())
            if argv[:3] == ['docker', 'ps', '--all'] and any('runsub.project=' + P in part for part in argv):
                return ok(b'')
            return ok(b'')

        s = self._supervisor({'compose_project': 'demo', 'docker_host': 'unix:///run/host-docker.sock'}, run)
        observed = s.observe()
        self.assertEqual(observed['web']['status'], 'running')
        self.assertEqual(observed['web']['health'], 'healthy')
        self.assertEqual(observed['web']['source'], 'wrap')
        status = s.status()
        self.assertEqual(status['web']['status'], 'running')
        self.assertFalse(status['web']['enabled'])
        # Observe docker host is used for wrap listing/inspect only.
        wrap_envs = [env for argv, env in calls if env and env.get('DOCKER_HOST') == 'unix:///run/host-docker.sock']
        self.assertTrue(wrap_envs)
        owned_calls = [argv for argv, env in calls if any('runsub.project=' + P in part for part in argv)]
        for argv in owned_calls:
            env = next(env for a, env in calls if a is argv)
            self.assertNotEqual((env or {}).get('DOCKER_HOST'), 'unix:///run/host-docker.sock')

    def test_name_prefix_mapping(self):
        def run(argv, env=None):
            if argv == ['docker', 'ps', '--all', '--format', '{{.Names}}']:
                return ok(b'demo-web\ndemo-db-1\nother\n')
            if argv[:2] == ['docker', 'inspect']:
                items = []
                for name in argv[2:]:
                    if name == 'demo-web':
                        items.append(inspect_item(name, compose_service='web', status='running', health='none'))
                    if name == 'demo-db-1':
                        items.append(inspect_item(name, compose_service='db', status='running', health='healthy'))
                return ok(json.dumps(items).encode())
            if argv[:3] == ['docker', 'ps', '--all'] and any('runsub.project=' in part for part in argv):
                return ok(b'')
            return ok(b'')

        s = self._supervisor(
            {'name_prefix': 'demo-'},
            run,
            process_env={'RUNSUB_OBSERVE_DOCKER_HOST': 'tcp://127.0.0.1:2376'},
            services=[service(), service(name='db', profile='service')],
        )
        self.assertEqual(s.observe_docker_host, 'tcp://127.0.0.1:2376')
        observed = s.observe()
        self.assertEqual(observed['web']['health'], 'none')
        self.assertEqual(observed['db']['health'], 'healthy')

    def test_reconcile_never_mutates_foreign_containers(self):
        mutate_verbs = []

        def run(argv, env=None):
            if len(argv) >= 2 and argv[1] in {'stop', 'start', 'rm', 'restart', 'kill', 'run', 'create'}:
                mutate_verbs.append(argv)
            if argv[:3] == ['docker', 'ps', '--all'] and any('com.docker.compose.project=' in part for part in argv):
                return ok(b'foreign-web\n')
            if argv[:2] == ['docker', 'inspect']:
                return ok(json.dumps([
                    inspect_item('foreign-web', project='demo', compose_service='web'),
                ]).encode())
            if argv[:3] == ['docker', 'ps', '--all'] and any('runsub.project=' in part for part in argv):
                return ok(b'')
            return ok(b'')

        s = self._supervisor({'compose_project': 'demo'}, run)
        outcomes = s.reconcile()
        self.assertEqual(outcomes, [])
        self.assertEqual(mutate_verbs, [])
        with self.state.db() as db:
            row = db.execute('SELECT status,health FROM service_status WHERE name=?', ('web',)).fetchone()
        self.assertEqual(tuple(row), ('running', 'healthy'))

    def test_stop_and_deploy_refuse_wrap_mutate_false(self):
        run = Mock(side_effect=lambda argv, env=None: ok(b''))
        s = self._supervisor({'compose_project': 'demo'}, run)
        self.assertTrue(s.stop('web'))
        self.assertFalse(s.enabled('web'))
        self.assertFalse(any(c.args and c.args[0][1] == 'stop' for c in run.call_args_list))
        with self.assertRaisesRegex(ValueError, 'refuses to deploy'):
            s.deploy(service(enabled=True))
        with self.assertRaisesRegex(ValueError, 'refuses to create'):
            s.start(service(enabled=True))

    def test_owned_containers_still_preferred_over_wrap(self):
        def run(argv, env=None):
            if any('runsub.project=' + P in part for part in argv) and argv[:2] == ['docker', 'ps']:
                return ok(('runsub-' + P + '-web\n').encode())
            if any('com.docker.compose.project=demo' in part for part in argv) and argv[:2] == ['docker', 'ps']:
                return ok(b'demo-web\n')
            if argv[:2] == ['docker', 'inspect']:
                names = argv[2:]
                items = []
                for name in names:
                    if name.startswith('runsub-'):
                        items.append(inspect_item(
                            name, runsub_project=P, runsub_service='web',
                            status='running', health='healthy', fingerprint='owned-fp',
                        ))
                    else:
                        items.append(inspect_item(
                            name, project='demo', compose_service='web',
                            status='exited', health='none',
                        ))
                return ok(json.dumps(items).encode())
            return ok(b'')

        s = self._supervisor({'compose_project': 'demo'}, run)
        observed = s.observe()
        self.assertEqual(observed['web']['source'], 'owned')
        self.assertEqual(observed['web']['fingerprint'], 'owned-fp')
        self.assertEqual(observed['web']['health'], 'healthy')

    def test_observe_docker_host_never_used_for_network_create(self):
        envs = []

        def run(argv, env=None):
            envs.append((argv, env))
            if argv[:3] == ['docker', 'network', 'inspect']:
                return SimpleNamespace(returncode=1, stdout=b'')
            return ok(b'')

        s = self._supervisor({'compose_project': 'demo', 'docker_host': 'unix:///run/host-docker.sock', 'mutate': True}, run)
        s.network_and_volumes()
        for argv, env in envs:
            if argv[1] in {'network', 'volume'}:
                self.assertNotEqual((env or {}).get('DOCKER_HOST'), 'unix:///run/host-docker.sock')

    def test_workload_docker_host_cannot_redirect_mutate_cli(self):
        """P1: service env DOCKER_HOST must not steer docker run/network/stop off DinD."""
        dind = 'tcp://engine:2375'
        observe = 'unix:///run/host-docker.sock'
        recorded = []

        def run(argv, env=None):
            recorded.append((list(argv), dict(env or {})))
            if argv[:3] == ['docker', 'image', 'inspect']:
                return ok(b'')
            if argv[:3] == ['docker', 'network', 'inspect']:
                return ok(json.dumps([{'Labels': {'runsub.project': P}}]).encode())
            if argv[:2] == ['docker', 'ps']:
                if any('com.docker.compose.project=' in part for part in argv):
                    return ok(b'')
                return ok(b'')
            if argv[:2] == ['docker', 'inspect']:
                return ok(b'[]')
            return ok(b'')

        process_env = {
            'DOCKER_HOST': dind,
            'RUNSUB_OBSERVE_DOCKER_HOST': observe,
            'PATH': '/usr/bin',
            'HOME': self.root.as_posix(),
        }
        svc = service(
            name='worker',
            owned=True,
            enabled=True,
            env={'DOCKER_HOST': '${RUNSUB_OBSERVE_DOCKER_HOST}', 'APP': '1'},
        )
        s = self._supervisor(
            {'compose_project': 'demo', 'mutate': True},
            run,
            process_env=process_env,
            services=[svc],
        )

        args, environment, _ = s.command(svc)
        self.assertEqual(environment.get('DOCKER_HOST'), dind)
        self.assertNotEqual(environment.get('DOCKER_HOST'), observe)
        self.assertIn('DOCKER_HOST=' + observe, args)
        self.assertEqual(environment.get('APP'), '1')

        s.health_ready = lambda *a, **k: True
        self.assertTrue(s.start(svc))
        s.network_and_volumes()
        self.assertTrue(s.stop('worker'))
        s.observe()

        mutate_hosts = []
        observe_hosts = []
        for argv, env in recorded:
            host = env.get('DOCKER_HOST')
            if len(argv) >= 2 and argv[1] == 'ps' and any('com.docker.compose.project=' in part for part in argv):
                observe_hosts.append(host)
                continue
            if len(argv) >= 2 and argv[1] in {'run', 'network', 'volume', 'image', 'stop', 'rm', 'start', 'restart'}:
                mutate_hosts.append((argv[1], host))

        self.assertTrue(mutate_hosts)
        for verb, host in mutate_hosts:
            self.assertEqual(host, dind, msg='mutate %s used %r' % (verb, host))
        self.assertTrue(observe_hosts)
        self.assertTrue(all(host == observe for host in observe_hosts))

    def _assert_no_proxy_on_mutate(self, *, svc, process_env, proxy_key, proxy_value):
        dind = process_env['DOCKER_HOST']
        recorded = []

        def run(argv, env=None):
            recorded.append((list(argv), dict(env or {})))
            if argv[:3] == ['docker', 'image', 'inspect']:
                return ok(b'')
            if argv[:3] == ['docker', 'network', 'inspect']:
                return ok(json.dumps([{'Labels': {'runsub.project': P}}]).encode())
            if argv[:2] == ['docker', 'ps']:
                return ok(b'')
            return ok(b'')

        s = self._supervisor(
            {'compose_project': 'demo', 'mutate': True},
            run,
            process_env=process_env,
            services=[svc],
        )
        args, environment, _ = s.command(svc)
        self.assertEqual(environment.get('DOCKER_HOST'), dind)
        self.assertNotIn(proxy_key, environment)
        self.assertNotIn(proxy_key.lower(), environment)
        self.assertNotIn(proxy_key.upper(), {k for k in environment if k.lower() == proxy_key.lower()})
        # Container still receives the declared proxy via explicit --env.
        self.assertTrue(
            any(item == proxy_key + '=' + proxy_value or item.endswith('=' + proxy_value) and item.startswith(proxy_key + '=')
                for item in args),
            msg='expected --env %s=%s in %r' % (proxy_key, proxy_value, args),
        )
        for key in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY',
                    'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy'):
            self.assertNotIn(key, environment)

        s.health_ready = lambda *a, **k: True
        self.assertTrue(s.start(svc))
        s.network_and_volumes()
        self.assertTrue(s.stop(svc['name']))

        for argv, env in recorded:
            if len(argv) < 2 or argv[1] not in {'run', 'network', 'volume', 'image', 'stop', 'rm', 'start', 'restart'}:
                continue
            self.assertEqual(env.get('DOCKER_HOST'), dind, msg=argv)
            for key in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY',
                        'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy'):
                self.assertNotIn(key, env, msg='%s present on mutate %s' % (key, argv[1]))

    def test_workload_http_proxy_env_cannot_redirect_mutate_cli(self):
        """P1 re-judge: inline env HTTP_PROXY must not ride on docker CLI transport."""
        dind = 'tcp://engine:2375'
        proxy = 'http://127.0.0.1:2376'
        process_env = {
            'DOCKER_HOST': dind,
            'RUNSUB_OBSERVE_DOCKER_HOST': 'unix:///run/host-docker.sock',
            'PATH': '/usr/bin',
            'HOME': self.root.as_posix(),
        }
        svc = service(
            name='worker',
            owned=True,
            enabled=True,
            env={'HTTP_PROXY': proxy, 'https_proxy': proxy, 'APP': '1'},
        )
        self._assert_no_proxy_on_mutate(svc=svc, process_env=process_env, proxy_key='HTTP_PROXY', proxy_value=proxy)

    def test_workload_http_proxy_env_file_cannot_redirect_mutate_cli(self):
        """P1 re-judge: env_files proxy settings must not ride on docker CLI transport."""
        dind = 'tcp://engine:2375'
        proxy = 'http://observe-proxy.example:3128'
        env_path = self.root / 'svc.env'
        env_path.write_text(
            'HTTP_PROXY=%s\nHTTPS_PROXY=%s\nALL_PROXY=%s\nNO_PROXY=localhost\nAPP=from-file\n' % (proxy, proxy, proxy),
            encoding='utf-8',
        )
        process_env = {
            'DOCKER_HOST': dind,
            'PATH': '/usr/bin',
            'HOME': self.root.as_posix(),
        }
        svc = service(name='worker', owned=True, enabled=True, env_files=[str(env_path)])
        self._assert_no_proxy_on_mutate(svc=svc, process_env=process_env, proxy_key='HTTP_PROXY', proxy_value=proxy)


if __name__ == '__main__':
    unittest.main()
