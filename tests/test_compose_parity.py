import json
import tempfile
import unittest
from pathlib import Path

try:
    import yaml  # noqa: F401
    HAS_YAML = True
except ImportError:
    HAS_YAML = False

from runsub_client.compose_parity import gap_dict, load_parity, run_parity

COMPOSE = """
name: demo
services:
  db:
    image: postgres:16-alpine
    volumes: [pgdata:/var/lib/postgresql/data]
    healthcheck: {test: [CMD-SHELL, "pg_isready -U x"], interval: 5s, retries: 5}
  runner:
    image: ghcr.io/o/runner:${TAG:-latest}
    container_name: demo-runner
    cpus: "2.0"
    mem_limit: 3g
    env_file: [.env.vars, .env.secrets]
    environment:
      TOKEN: ${TOKEN:?set TOKEN}
      MODE: ${MODE:-fast}
    volumes: [".:/app", "node_modules:/app/node_modules"]
    depends_on: {db: {condition: service_healthy}}
    restart: unless-stopped
  deploy:
    image: ghcr.io/o/deploy:latest
    volumes:
      - ${HOST_REPO:-/srv/demo}:${HOST_REPO:-/srv/demo}
      - /var/run/docker.sock:/var/run/docker.sock
    ports: ["127.0.0.1:9787:9787"]
  odd:
    image: x:1
    privileged: true
volumes:
  pgdata: {}
  node_modules: {}
networks:
  internal: {}
"""
DIGEST = 'sha256:' + 'd' * 64


@unittest.skipUnless(HAS_YAML, 'PyYAML optional dev dependency not installed')
class ComposeParityTests(unittest.TestCase):
    def _prepare(self, root: Path, *, secrets_value: str = 'SECRET_SENTINEL'):
        (root / 'docker-compose.yml').write_text(COMPOSE, encoding='utf-8')
        (root / '.env.vars').write_text('TAG=1.2\n', encoding='utf-8')
        (root / '.env.secrets').write_text('TOKEN=%s\n' % secrets_value, encoding='utf-8')
        digests = {
            name: DIGEST
            for name in ['postgres:16-alpine', 'ghcr.io/o/runner:1.2', 'ghcr.io/o/deploy:latest', 'x:1']
        }
        (root / 'digests.json').write_text(json.dumps(digests), encoding='utf-8')
        return digests

    def test_translation_field_coverage_and_socket_omitted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._prepare(root)
            result = load_parity(
                root / 'docker-compose.yml',
                digests_path=root / 'digests.json',
                env_files=['.env.vars', '.env.secrets'],
            )
            config = result['config']
            services = {item['name']: item for item in config['services']}
            self.assertGreaterEqual(result['blockers'], 1)
            self.assertEqual(set(services), {'db', 'runner', 'odd'})
            self.assertNotIn('deploy', services)
            self.assertNotIn('allow_docker_socket', config)
            self.assertFalse(any(item.get('docker_socket') for item in config['services']))
            self.assertEqual(services['runner']['image'], 'ghcr.io/o/runner@' + DIGEST)
            self.assertEqual(services['runner']['network'], 'internal')
            self.assertEqual(services['db']['network'], 'internal')
            self.assertEqual(
                services['runner']['volumes'][1],
                {'type': 'volume', 'name': 'node_modules', 'dst': '/app/node_modules', 'readonly': False},
            )
            self.assertEqual(services['runner']['volumes'][0]['src'], str(root.resolve()))
            self.assertEqual(services['runner']['env_files'], ['.env.vars', '.env.secrets'])
            self.assertEqual(services['runner']['env']['TOKEN'], '${TOKEN:?set TOKEN}')
            self.assertEqual(services['runner']['depends_on'], ['db'])
            self.assertEqual(services['runner']['cpus'], 2.0)
            self.assertEqual(services['runner']['memory'], '3g')
            self.assertEqual(services['db']['healthcheck']['command'], ['sh', '-c', 'pg_isready -U x'])
            messages = [(item['service'], item['severity'], item['message']) for item in result['findings']]
            self.assertTrue(any(m[0] == 'odd' and m[1] == 'blocker' and 'privileged' in m[2] for m in messages))
            self.assertTrue(any(m[0] == 'deploy' and m[1] == 'blocker' and 'socket' in m[2].lower() for m in messages))
            self.assertTrue(
                any(m[0] == 'runner' and m[1] == 'note' and 'depends_on' in m[2] for m in messages),
            )
            gap = gap_dict(result)
            self.assertNotIn('services', gap)
            self.assertIn('findings', gap)

    def test_secrets_never_reach_report_or_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._prepare(root, secrets_value='SECRET_SENTINEL')
            result = run_parity(
                root / 'docker-compose.yml',
                env_files=[root / '.env.vars', root / '.env.secrets'],
                digests=json.loads((root / 'digests.json').read_text(encoding='utf-8')),
            )
            raw = json.dumps(result['config'])
            gap_raw = json.dumps(gap_dict(result))
            self.assertNotIn('SECRET_SENTINEL', raw)
            self.assertNotIn('SECRET_SENTINEL', gap_raw)
            self.assertNotIn('SECRET_SENTINEL', json.dumps(result['findings']))
            # Environment stays as Compose references, not resolved secret values.
            runner = next(item for item in result['config']['services'] if item['name'] == 'runner')
            self.assertEqual(runner['env']['TOKEN'], '${TOKEN:?set TOKEN}')

    def test_missing_required_variable_is_a_blocker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'docker-compose.yml').write_text(COMPOSE, encoding='utf-8')
            (root / '.env.vars').write_text('TAG=1.2\n', encoding='utf-8')
            result = load_parity(root / 'docker-compose.yml', env_files=['.env.vars'])
            self.assertTrue(
                any(
                    'TOKEN' in item['message'] and item['severity'] == 'blocker'
                    for item in result['findings']
                ),
            )

    def test_init_full_omits_socket_services(self):
        from runsub_client.compose_bootstrap import init_from_compose

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._prepare(root)
            out = root / 'drafts'
            result = init_from_compose(
                root / 'docker-compose.yml',
                out_dir=out,
                digests_path=root / 'digests.json',
                full=True,
            )
            services = {item['name'] for item in result['services_json']['services']}
            self.assertNotIn('deploy', services)
            self.assertIn('runner', services)
            gap = json.loads((out / 'compose-gap.json').read_text(encoding='utf-8'))
            self.assertNotIn('SECRET_SENTINEL', json.dumps(gap))
            self.assertTrue(any('socket' in item['message'].lower() for item in gap['findings']))


if __name__ == '__main__':
    unittest.main()
