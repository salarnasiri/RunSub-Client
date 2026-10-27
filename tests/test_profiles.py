import tempfile
import unittest
from pathlib import Path
from runsub_client import profiles

P = '11111111-1111-4111-8111-111111111111'
IMAGE = 'registry.example/worker@sha256:' + 'a' * 64


def service(**patch):
    return {'name': 'worker', 'profile': 'agent', 'image': IMAGE, 'network': 'internal', **patch}


class ProfileValidationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_digest_pin_and_profile_constraints(self):
        with self.assertRaisesRegex(ValueError, 'digest'):
            profiles.validate_service(service(image='python:latest'), P, str(self.root))
        with self.assertRaises(ValueError):
            profiles.validate_service(service(profile='strict'), P, str(self.root))
        with self.assertRaises(ValueError):
            profiles.validate_service(service(network='bridge'), P, str(self.root))
        with self.assertRaises(ValueError):
            profiles.validate_service(service(cpus=0), P, str(self.root))
        with self.assertRaises(ValueError):
            profiles.validate_service(service(memory='512'), P, str(self.root))
        with self.assertRaises(ValueError):
            profiles.validate_service(service(pids_limit=0), P, str(self.root))
        with self.assertRaises(ValueError):
            profiles.validate_service(service(restart='always'), P, str(self.root))
        ok = profiles.validate_service(service(), P, str(self.root))
        self.assertEqual(ok['user'], '65532:65532')
        self.assertTrue(ok['read_only'])

    def test_loopback_ports_only_and_agent_no_ports(self):
        with self.assertRaisesRegex(ValueError, '127.0.0.1'):
            profiles.validate_service(service(profile='deploy', ports=['0.0.0.0:80:80']), P, str(self.root))
        with self.assertRaisesRegex(ValueError, '127.0.0.1'):
            profiles.validate_service(service(profile='deploy', ports=['8080:80']), P, str(self.root))
        with self.assertRaisesRegex(ValueError, 'ports'):
            profiles.validate_service(service(ports=['127.0.0.1:8080:80']), P, str(self.root))
        deploy = profiles.validate_service(
            service(profile='deploy', ports=['127.0.0.1:8080:80']), P, str(self.root))
        self.assertEqual(deploy['ports'], ['127.0.0.1:8080:80'])

    def test_egress_duplicate_cycle_and_healthcheck(self):
        with self.assertRaisesRegex(ValueError, 'egress'):
            profiles.validate_services({
                'project_id': P, 'project_root': str(self.root),
                'services': [service(network='egress')],
            })
        profiles.validate_services({
            'project_id': P, 'project_root': str(self.root), 'allow_egress': True,
            'services': [service(network='egress')],
        })
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            profiles.validate_services({
                'project_id': P, 'project_root': str(self.root),
                'services': [service(), service(name='worker', profile='service')],
            })
        with self.assertRaisesRegex(ValueError, 'cycle|Unknown'):
            profiles.validate_services({
                'project_id': P, 'project_root': str(self.root),
                'services': [
                    service(name='a', depends_on=['b']),
                    service(name='b', profile='service', depends_on=['a']),
                ],
            })
        with self.assertRaises(ValueError):
            profiles.validate_service(service(healthcheck={'command': ['true'], 'interval': '5x'}), P, str(self.root))
        with self.assertRaises(ValueError):
            profiles.validate_service(service(healthcheck={'command': ['true'], 'retries': 0}), P, str(self.root))
        with self.assertRaises(ValueError):
            profiles.validate_service(service(stop_timeout=0), P, str(self.root))
        with self.assertRaises(ValueError):
            profiles.validate_service(service(name='Bad Name'), P, str(self.root))

    def test_bind_volume_inside_project_and_named_volume(self):
        nested = self.root / 'data'
        nested.mkdir()
        mount = profiles.validate_service(
            service(volumes=[{'type': 'bind', 'src': str(nested), 'dst': '/data', 'readonly': True}]),
            P, str(self.root))
        self.assertTrue(any('readonly' in item for item in mount['volumes']))
        named = profiles.validate_service(
            service(volumes=[{'type': 'volume', 'name': 'cache', 'dst': '/cache'}]),
            P, str(self.root))
        self.assertTrue(any('runsub-' + P + '-cache' in item for item in named['volumes']))

    def test_owned_defaults_false_and_reserves_app_runtime(self):
        ok = profiles.validate_service(service(), P, str(self.root))
        self.assertFalse(ok['owned'])
        owned = profiles.validate_service(service(owned=True), P, str(self.root))
        self.assertTrue(owned['owned'])
        with self.assertRaisesRegex(ValueError, 'owned flag'):
            profiles.validate_service(service(owned='yes'), P, str(self.root))
        for name in profiles.RESERVED_APP_RUNTIME_NAMES:
            with self.assertRaisesRegex(ValueError, 'App runtime service'):
                profiles.validate_service(service(name=name, owned=True), P, str(self.root))


if __name__ == '__main__':
    unittest.main()
