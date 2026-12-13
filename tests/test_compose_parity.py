import json
import tempfile
import unittest
from pathlib import Path

try:
    import yaml  # noqa: F401
    HAS_YAML = True
except ImportError:
    HAS_YAML = False

from runsub_client.compose_import import ComposeImportError
from runsub_client.compose_parity import (
    gap_dict,
    gap_repr,
    load_parity,
    run_parity,
    scrub_secrets,
)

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

    def test_secret_interpolated_into_image_never_leaks(self):
        """P1: image: example:${TOKEN} with TOKEN in .env.secrets must not emit the sentinel."""
        compose = """
services:
  web:
    image: example:${TOKEN}
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            (root / '.env.secrets').write_text('TOKEN=SECRET_SENTINEL\n', encoding='utf-8')
            result = run_parity(
                root / 'compose.yml',
                env_files=[root / '.env.secrets'],
            )
            blob = json.dumps(result['config']) + json.dumps(gap_dict(result)) + json.dumps(result['findings'])
            self.assertNotIn('SECRET_SENTINEL', blob)
            web = result['config']['services'][0]
            self.assertIn('${TOKEN}', web['image'])
            self.assertTrue(
                any(
                    item['severity'] == 'blocker' and 'secret-backed' in item['message']
                    for item in result['findings']
                    if item['service'] == 'web'
                ),
            )

    def test_literal_environment_secret_redacted(self):
        """P1: literal Compose environment values are not copied into services.json."""
        compose = """
services:
  web:
    image: nginx:1.27@sha256:%s
    environment:
      TOKEN: SECRET_SENTINEL
""" % ('a' * 64)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            result = run_parity(root / 'compose.yml')
            web = result['config']['services'][0]
            self.assertEqual(web['env']['TOKEN'], '${TOKEN}')
            self.assertNotIn('SECRET_SENTINEL', json.dumps(result['config']))
            self.assertNotIn('SECRET_SENTINEL', json.dumps(result['findings']))
            self.assertTrue(
                any('redacted' in item['message'] for item in result['findings'] if item['service'] == 'web'),
            )

    def test_literal_env_backslash_registers_for_volume_scrub(self):
        """P1: literal env TOKEN seeds scrub so volume/port/command gaps cannot leak it.

        Covers API + load_parity + init --full (both CLI routes).
        """
        secret = 'SECRET_SENTINEL\\suffix'
        compose = """
services:
  web:
    image: nginx:1@sha256:%s
    environment:
      TOKEN: '%s'
    volumes: [%s]
    ports:
      - target: %s
    command: [%s]
    healthcheck:
      test: [%s]
""" % ('b' * 64, secret, json.dumps(secret), json.dumps(secret), json.dumps(secret), json.dumps(secret))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(compose, encoding='utf-8')

            result = run_parity(root / 'compose.yml')
            blob = (
                json.dumps(result['config'])
                + json.dumps(gap_dict(result))
                + json.dumps(result['findings'])
            )
            self.assertNotIn('SECRET_SENTINEL', blob)
            self.assertEqual(result['config']['services'][0]['env']['TOKEN'], '${TOKEN}')
            self.assertTrue(
                any('malformed volume' in item['message'] for item in result['findings']),
            )

            loaded = load_parity(root / 'compose.yml')
            self.assertNotIn('SECRET_SENTINEL', json.dumps(loaded['findings']) + json.dumps(gap_dict(loaded)))
            self.assertNotIn('SECRET_SENTINEL', json.dumps(loaded['config']))

            from runsub_client.compose_bootstrap import init_from_compose

            out = root / 'drafts'
            drafted = init_from_compose(root / 'compose.yml', out_dir=out, full=True)
            self.assertNotIn('SECRET_SENTINEL', (out / 'compose-gap.json').read_text(encoding='utf-8'))
            self.assertNotIn('SECRET_SENTINEL', (out / 'services.json').read_text(encoding='utf-8'))
            self.assertNotIn('SECRET_SENTINEL', json.dumps(drafted))

    def test_yaml_parse_error_does_not_echo_secret_source(self):
        """P1: YAML ParserError/ScannerError become ComposeImportError without source secrets."""
        bad = "services:\n  web:\n    environment: [TOKEN=SECRET_SENTINEL\\suffix\n"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(bad, encoding='utf-8')
            with self.assertRaises(ComposeImportError) as raised:
                run_parity(root / 'compose.yml')
            message = str(raised.exception)
            self.assertNotIn('SECRET_SENTINEL', message)
            self.assertIn('YAML syntax error', message)
            # Both CLI routes share load_parity / load_compose_yaml.
            with self.assertRaises(ComposeImportError) as raised_load:
                load_parity(root / 'compose.yml')
            self.assertNotIn('SECRET_SENTINEL', str(raised_load.exception))

            from runsub_client.compose_bootstrap import init_from_compose
            from runsub_client.compose_import import load_compose_gap

            with self.assertRaises(ComposeImportError) as raised_gap:
                load_compose_gap(root / 'compose.yml')
            self.assertNotIn('SECRET_SENTINEL', str(raised_gap.exception))
            with self.assertRaises(ComposeImportError) as raised_init:
                init_from_compose(root / 'compose.yml', full=True)
            self.assertNotIn('SECRET_SENTINEL', str(raised_init.exception))

    def test_invalid_services_list_and_env_file_are_blockers(self):
        """P2: services: [web] and env_file without path → blockers, not AttributeError/KeyError."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'list-services.yml').write_text('services: [web]\n', encoding='utf-8')
            listed = run_parity(root / 'list-services.yml')
            self.assertEqual(listed['config']['services'], [])
            self.assertTrue(
                any(
                    item['severity'] == 'blocker' and 'services must be a mapping' in item['message']
                    for item in listed['findings']
                ),
            )

            compose = """
services:
  web:
    image: nginx:1@sha256:%s
    env_file:
      - required: false
""" % ('d' * 64)
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            result = run_parity(root / 'compose.yml')
            self.assertTrue(
                any(
                    item['severity'] == 'blocker' and 'env_file' in item['message'] and 'path' in item['message']
                    for item in result['findings']
                    if item['service'] == 'web'
                ),
            )
            # CLI routes
            loaded = load_parity(root / 'compose.yml')
            self.assertTrue(any('env_file' in item['message'] for item in loaded['findings']))
            from runsub_client.compose_bootstrap import init_from_compose

            drafted = init_from_compose(root / 'list-services.yml', full=True)
            self.assertTrue(
                any('services must be a mapping' in item['message'] for item in drafted['gap']['findings']),
            )

    def test_scrub_does_not_corrupt_severity_or_network_enums(self):
        """P1: secret literals equal to blocker/internal must not rewrite severity or network."""
        digest = 'b' * 64
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'blocker.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    environment:
      TOKEN: blocker
    ports: ["0.0.0.0:80:80"]
""" % digest,
                encoding='utf-8',
            )
            blocked = run_parity(root / 'blocker.yml')
            self.assertGreaterEqual(blocked['blockers'], 1)
            self.assertTrue(all(
                item['severity'] in ('blocker', 'deviation', 'note')
                for item in blocked['findings']
            ))
            self.assertTrue(any(
                item['severity'] == 'blocker' and '127.0.0.1' in item['message']
                for item in blocked['findings']
            ))

            (root / 'internal.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    environment:
      TOKEN: internal
""" % digest,
                encoding='utf-8',
            )
            networked = load_parity(root / 'internal.yml')
            self.assertEqual(networked['config']['services'][0]['network'], 'internal')
            from runsub_client.profiles import validate_service

            validate_service(
                {**networked['config']['services'][0], 'docker_socket': False},
                networked['config']['project_id'],
                str(root),
            )

            from runsub_client.compose_bootstrap import init_from_compose

            drafted = init_from_compose(root / 'blocker.yml', out_dir=root / 'out', full=True)
            self.assertGreaterEqual(drafted['blockers'], 1)
            gap = json.loads((root / 'out' / 'compose-gap.json').read_text(encoding='utf-8'))
            self.assertTrue(all(
                item['severity'] in ('blocker', 'deviation', 'note') for item in gap['findings']
            ))

    def test_project_name_scrubbed_after_late_secret_defaults(self):
        """P1: project name matching a late ${:-} default must not survive in gap/return."""
        digest = 'b' * 64
        sentinel = 'secret-sentinel-123'
        compose = """
name: %s
services:
  web:
    image: nginx:1@sha256:%s
    command: ["echo", "${TOKEN:-%s}"]
""" % (sentinel, digest, sentinel)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            result = run_parity(root / 'compose.yml')
            blob = (
                result['project']
                + json.dumps(gap_dict(result))
                + json.dumps(result['findings'])
                + json.dumps(result['config'])
            )
            self.assertNotIn(sentinel, blob)
            self.assertIn('${REDACTED}', result['project'])

            loaded = load_parity(root / 'compose.yml')
            self.assertNotIn(sentinel, loaded['project'] + json.dumps(gap_dict(loaded)))

            from runsub_client.compose_bootstrap import init_from_compose

            out = root / 'drafts'
            init_from_compose(root / 'compose.yml', out_dir=out, full=True)
            for name in ('compose-gap.json', 'runsub.yaml', 'services.json'):
                self.assertNotIn(sentinel, (out / name).read_text(encoding='utf-8'))

    def test_symlink_to_docker_sock_omits_service(self):
        """P1: bind source resolving via symlink to docker.sock must omit like a direct mount."""
        digest = 'e' * 64
        compose = """
services:
  eng:
    image: x:1@sha256:%s
    volumes: ["./alias.sock:/engine.sock"]
""" % digest
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'docker.sock').write_text('', encoding='utf-8')
            (root / 'alias.sock').symlink_to(root / 'docker.sock')
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            result = run_parity(root / 'compose.yml')
            self.assertEqual(result['config']['services'], [])
            self.assertTrue(any('socket' in item['message'].lower() for item in result['findings']))

            loaded = load_parity(root / 'compose.yml')
            self.assertEqual(loaded['config']['services'], [])

            from runsub_client.compose_bootstrap import init_from_compose

            drafted = init_from_compose(root / 'compose.yml', full=True)
            self.assertEqual(drafted['services_json']['services'], [])
            self.assertTrue(any('socket' in item['message'].lower() for item in drafted['gap']['findings']))

    def test_dangling_symlink_to_docker_sock_omits_service(self):
        """P1: dangling alias.sock→docker.sock must omit (resolve without requiring target)."""
        digest = 'e' * 64
        compose = """
services:
  eng:
    image: x:1@sha256:%s
    volumes: ["./alias.sock:/engine.sock"]
""" % digest
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'alias.sock').symlink_to('docker.sock')
            self.assertFalse((root / 'docker.sock').exists())
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            result = run_parity(root / 'compose.yml')
            self.assertEqual(result['config']['services'], [])
            self.assertGreaterEqual(result['blockers'], 1)
            self.assertTrue(any('socket' in item['message'].lower() for item in result['findings']))

            from runsub_client.compose_bootstrap import init_from_compose

            drafted = init_from_compose(root / 'compose.yml', full=True)
            self.assertEqual(drafted['services_json']['services'], [])
            self.assertGreaterEqual(drafted['blockers'], 1)

    def test_out_of_project_docker_sock_omits_before_containment(self):
        """P1: out-of-tree docker.sock source omits service even when dest is not docker.sock."""
        digest = 'e' * 64
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'proj'
            root.mkdir()
            outside = Path(tmp) / 'outside'
            outside.mkdir()
            sock = outside / 'docker.sock'
            sock.write_text('', encoding='utf-8')
            (root / 'compose.yml').write_text(
                """
services:
  eng:
    image: x:1@sha256:%s
    volumes: ["%s:/engine.sock"]
""" % (digest, sock),
                encoding='utf-8',
            )
            result = run_parity(root / 'compose.yml')
            self.assertEqual(result['config']['services'], [])
            self.assertTrue(any('socket' in item['message'].lower() for item in result['findings']))
            loaded = load_parity(root / 'compose.yml')
            self.assertEqual(loaded['config']['services'], [])

    def test_restart_late_secret_is_scrubbed(self):
        """P1: restart holding a late-registered ${:-} secret must redact (not enum-exempt)."""
        digest = 'b' * 64
        sentinel = 'secret-sentinel-123'
        compose = """
services:
  web:
    image: nginx:1@sha256:%s
    restart: %s
    volumes:
      - type: volume
        source: data
        target: /app/${TOKEN:-%s}
volumes:
  data: {}
""" % (digest, sentinel, sentinel)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            result = run_parity(root / 'compose.yml')
            blob = json.dumps(result['config']) + json.dumps(gap_dict(result))
            self.assertNotIn(sentinel, blob)
            self.assertEqual(result['config']['services'][0]['restart'], '${REDACTED}')
            loaded = load_parity(root / 'compose.yml')
            self.assertNotIn(sentinel, json.dumps(loaded['config']))

            from runsub_client.compose_bootstrap import init_from_compose

            out = root / 'drafts'
            init_from_compose(root / 'compose.yml', out_dir=out, full=True)
            self.assertNotIn(sentinel, (out / 'services.json').read_text(encoding='utf-8'))

    def test_compose_declared_env_secrets_file_seeds_redaction(self):
        """P1: env_file: .env.secrets seeds scrub without CLI --env-file."""
        digest = 'b' * 64
        sentinel = 'secret-sentinel-123'
        compose = """
services:
  web:
    image: nginx:1@sha256:%s
    env_file: .env.secrets
    command: ["echo", "%s"]
""" % (digest, sentinel)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '.env.secrets').write_text('TOKEN=%s\n' % sentinel, encoding='utf-8')
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            result = run_parity(root / 'compose.yml')
            blob = json.dumps(result['config']) + json.dumps(result['findings']) + json.dumps(gap_dict(result))
            self.assertNotIn(sentinel, blob)
            self.assertGreaterEqual(result['blockers'], 1)

            loaded = load_parity(root / 'compose.yml')
            self.assertNotIn(sentinel, json.dumps(loaded['config']) + json.dumps(loaded['findings']))

            from runsub_client.compose_bootstrap import init_from_compose

            out = root / 'drafts'
            drafted = init_from_compose(root / 'compose.yml', out_dir=out, full=True)
            self.assertNotIn(sentinel, (out / 'services.json').read_text(encoding='utf-8'))
            self.assertGreaterEqual(drafted['blockers'], 1)

    def test_cap_add_not_scrubbed_when_secret_matches_capability(self):
        """P1: generated cap_add tokens (e.g. CHOWN) must survive scrub of matching literals."""
        digest = 'b' * 64
        compose = """
services:
  web:
    image: nginx:1@sha256:%s
    environment:
      TOKEN: CHOWN
""" % digest
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            result = run_parity(root / 'compose.yml', process_env={'TOKEN': 'CHOWN'})
            caps = result['config']['services'][0]['cap_add']
            self.assertIn('CHOWN', caps)
            self.assertNotIn('${REDACTED}', caps)
            from runsub_client.profiles import validate_service

            validate_service(
                {**result['config']['services'][0], 'docker_socket': False},
                result['config']['project_id'],
                str(root),
            )
            loaded = load_parity(root / 'compose.yml')
            self.assertIn('CHOWN', loaded['config']['services'][0]['cap_add'])

    def test_nested_networks_and_bad_shapes_are_blockers(self):
        """P2: networks:[[]], env_file path bool, healthcheck scalar, profiles:[1] → blockers."""
        digest = 'd' * 64
        cases = [
            ('networks: [[]]', 'network'),
            ('networks: [{}]', 'network'),
            ('env_file:\n      - path: true', 'env_file'),
            ('healthcheck: true', 'healthcheck'),
            ('profiles: [1]', 'profiles'),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for body, needle in cases:
                (root / 'compose.yml').write_text(
                    """
services:
  web:
    image: nginx:1@sha256:%s
    %s
""" % (digest, body),
                    encoding='utf-8',
                )
                result = run_parity(root / 'compose.yml')
                self.assertGreaterEqual(result['blockers'], 1, msg=body)
                self.assertTrue(
                    any(needle in item['message'] for item in result['findings']),
                    msg=body,
                )
            from runsub_client.compose_bootstrap import init_from_compose

            (root / 'compose.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    networks: [[]]
""" % digest,
                encoding='utf-8',
            )
            drafted = init_from_compose(root / 'compose.yml', full=True)
            self.assertGreaterEqual(drafted['blockers'], 1)

    def test_empty_profiles_keeps_service(self):
        """P2: profiles: [] must not silently omit the service (Compose retains it)."""
        digest = 'd' * 64
        compose = """
services:
  web:
    image: nginx:1@sha256:%s
    profiles: []
""" % digest
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            result = run_parity(root / 'compose.yml')
            self.assertEqual([item['name'] for item in result['config']['services']], ['web'])
            self.assertEqual(result['blockers'], 0)
            loaded = load_parity(root / 'compose.yml')
            self.assertEqual(loaded['services_translated'], ['web'])
            from runsub_client.compose_bootstrap import init_from_compose

            drafted = init_from_compose(root / 'compose.yml', full=True)
            self.assertEqual([item['name'] for item in drafted['services_json']['services']], ['web'])

    def test_yaml_bool_env_key_and_network_true_are_safe(self):
        """P2: environment ON key stays a string; networks default: true → blocker (no TypeError)."""
        digest = 'b' * 64
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'on.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    environment:
      ON: public
""" % digest,
                encoding='utf-8',
            )
            result = run_parity(root / 'on.yml')
            self.assertIn('ON', result['config']['services'][0]['env'])
            self.assertEqual(result['config']['services'][0]['env']['ON'], '${ON}')
            loaded = load_parity(root / 'on.yml')
            self.assertIn('ON', loaded['config']['services'][0]['env'])

            (root / 'net.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    networks:
      default: true
""" % digest,
                encoding='utf-8',
            )
            networked = run_parity(root / 'net.yml')
            self.assertGreaterEqual(networked['blockers'], 1)
            self.assertTrue(
                any('network' in item['message'] and 'mapping' in item['message'] for item in networked['findings']),
            )
            from runsub_client.compose_bootstrap import init_from_compose

            drafted = init_from_compose(root / 'net.yml', full=True)
            self.assertGreaterEqual(drafted['blockers'], 1)

    def test_declared_secret_file_bad_lines_are_blockers(self):
        """P2: bare KEY → sanitized blocker; unclosed quote → blocker without echoing interiors."""
        digest = 'b' * 64
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    env_file: .env.secrets
""" % digest,
                encoding='utf-8',
            )
            (root / '.env.secrets').write_text('TOKEN\n', encoding='utf-8')
            bare = run_parity(root / 'compose.yml')
            self.assertEqual(bare['config']['services'][0]['env_files'], ['.env.secrets'])
            self.assertGreaterEqual(bare['blockers'], 1)
            self.assertTrue(any('bare key' in item['message'] for item in bare['findings']))

            (root / '.env.secrets').write_text('TOKEN="line1\nline2\n', encoding='utf-8')
            bad = run_parity(root / 'compose.yml')
            self.assertGreaterEqual(bad['blockers'], 1)
            self.assertTrue(any('could not be parsed' in item['message'] for item in bad['findings']))
            self.assertNotIn('line1', json.dumps(bad['findings']))

            loaded = load_parity(root / 'compose.yml', env_files=['.env.secrets'])
            self.assertGreaterEqual(loaded['blockers'], 1)
            from runsub_client.compose_bootstrap import init_from_compose

            drafted = init_from_compose(root / 'compose.yml', full=True)
            self.assertGreaterEqual(drafted['blockers'], 1)

    def test_secret_parse_fail_closed_keeps_prior_canary_for_scrub(self):
        """P1: TOKEN=canary then bad multiline must still redact canary from command/restart."""
        digest = 'b' * 64
        canary = 'CANARY_SECRET_714982'
        compose = """
services:
  web:
    image: nginx:1@sha256:%s
    env_file: .env.secrets
    command: ["echo", "%s"]
    restart: %s
""" % (digest, canary, canary)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '.env.secrets').write_text(
                'TOKEN=%s\nBAD="line1\nline2"\n' % canary,
                encoding='utf-8',
            )
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            result = run_parity(root / 'compose.yml')
            blob = (
                json.dumps(result['config'])
                + json.dumps(gap_dict(result))
                + json.dumps(result['findings'])
            )
            self.assertNotIn(canary, blob)
            self.assertGreaterEqual(result['blockers'], 1)
            web = result['config']['services'][0]
            self.assertEqual(web['command'], ['echo', '${REDACTED}'])
            self.assertEqual(web['restart'], '${REDACTED}')

            loaded = load_parity(root / 'compose.yml', env_files=['.env.secrets'])
            self.assertNotIn(canary, json.dumps(loaded['config']) + json.dumps(loaded['findings']))
            from runsub_client.compose_bootstrap import init_from_compose

            out = root / 'drafts'
            drafted = init_from_compose(root / 'compose.yml', out_dir=out, full=True)
            self.assertNotIn(canary, (out / 'services.json').read_text(encoding='utf-8'))
            self.assertGreaterEqual(drafted['blockers'], 1)

    def test_read_only_false_and_healthcheck_disable_false_preserved(self):
        """P2: real YAML booleans - read_only:false must emit False; disable:false keeps health."""
        digest = 'b' * 64
        compose = """
services:
  web:
    image: nginx:1@sha256:%s
    read_only: false
    healthcheck:
      disable: false
      test: ["CMD", "true"]
""" % digest
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            result = run_parity(root / 'compose.yml')
            web = result['config']['services'][0]
            self.assertIs(web.get('read_only'), False)
            self.assertIn('healthcheck', web)
            self.assertEqual(web['healthcheck']['command'], ['true'])
            loaded = load_parity(root / 'compose.yml')
            self.assertIs(loaded['config']['services'][0].get('read_only'), False)
            self.assertIn('healthcheck', loaded['config']['services'][0])
            from runsub_client.compose_bootstrap import init_from_compose

            drafted = init_from_compose(root / 'compose.yml', full=True)
            self.assertIs(drafted['services_json']['services'][0].get('read_only'), False)

    def test_numeric_service_key_and_malformed_shapes_are_blockers(self):
        """P2: numeric keys / scalar depends_on / top-level networks true → blockers, not crash."""
        digest = 'b' * 64
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'num.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    123: public
""" % digest,
                encoding='utf-8',
            )
            numbered = run_parity(root / 'num.yml')
            self.assertGreaterEqual(numbered['blockers'], 1)
            self.assertTrue(any('123' in item['message'] for item in numbered['findings']))

            (root / 'dep.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    depends_on: missing
""" % digest,
                encoding='utf-8',
            )
            dep = run_parity(root / 'dep.yml')
            self.assertGreaterEqual(dep['blockers'], 1)
            self.assertTrue(any('depends_on' in item['message'] for item in dep['findings']))

            (root / 'net.yml').write_text(
                """
networks:
  default: true
services:
  web:
    image: nginx:1@sha256:%s
""" % digest,
                encoding='utf-8',
            )
            nets = run_parity(root / 'net.yml')
            self.assertGreaterEqual(nets['blockers'], 1)
            self.assertTrue(any('network' in item['message'] for item in nets['findings']))

            from runsub_client.compose_bootstrap import init_from_compose

            drafted = init_from_compose(root / 'num.yml', full=True)
            self.assertGreaterEqual(drafted['blockers'], 1)

    def test_depends_on_missing_and_cycle_are_blockers(self):
        """P2: missing/cyclic depends_on fail at import with blockers (not deferred validate_services)."""
        digest = 'b' * 64
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'missing.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    depends_on: [missing]
""" % digest,
                encoding='utf-8',
            )
            missing = run_parity(root / 'missing.yml')
            self.assertGreaterEqual(missing['blockers'], 1)
            self.assertTrue(any('Unknown dependency' in item['message'] for item in missing['findings']))

            (root / 'cycle.yml').write_text(
                """
services:
  a:
    image: nginx:1@sha256:%s
    depends_on: [b]
  b:
    image: nginx:1@sha256:%s
    depends_on: [a]
""" % (digest, digest),
                encoding='utf-8',
            )
            cycle = run_parity(root / 'cycle.yml')
            self.assertGreaterEqual(cycle['blockers'], 1)
            self.assertTrue(any('Dependency cycle' in item['message'] for item in cycle['findings']))

            loaded = load_parity(root / 'cycle.yml')
            self.assertGreaterEqual(loaded['blockers'], 1)
            from runsub_client.compose_bootstrap import init_from_compose

            drafted = init_from_compose(root / 'missing.yml', full=True)
            self.assertGreaterEqual(drafted['blockers'], 1)
            self.assertTrue(
                any('Unknown dependency' in item['message'] for item in drafted['gap']['findings']),
            )

    def test_scalar_env_file_volumes_ports_networks_are_blockers(self):
        """P2: env_file/volumes/ports/networks scalars and profiles:[1] → blockers, not TypeError."""
        digest = 'd' * 64
        cases = [
            ('env_file: true', 'env_file'),
            ('env_file: 42', 'env_file'),
            ('volumes: true', 'volumes'),
            ('ports: 8080', 'ports'),
            ('networks: true', 'networks'),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for body, needle in cases:
                compose = """
services:
  web:
    image: nginx:1@sha256:%s
    %s
""" % (digest, body)
                (root / 'compose.yml').write_text(compose, encoding='utf-8')
                result = run_parity(root / 'compose.yml')
                self.assertTrue(
                    any(
                        item['severity'] == 'blocker' and needle in item['message']
                        for item in result['findings']
                        if item['service'] == 'web'
                    ),
                    msg=body,
                )
                loaded = load_parity(root / 'compose.yml')
                self.assertTrue(any(needle in item['message'] for item in loaded['findings']))

            (root / 'profiles.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    profiles: [1]
""" % digest,
                encoding='utf-8',
            )
            profiled = run_parity(root / 'profiles.yml')
            self.assertEqual(profiled['config']['services'], [])
            self.assertTrue(any('profile' in item['message'] for item in profiled['findings']))

            from runsub_client.compose_bootstrap import init_from_compose

            drafted = init_from_compose(root / 'compose.yml', full=True)
            self.assertGreaterEqual(drafted['blockers'], 1)

    def test_literal_default_in_env_expression_redacted(self):
        """P1: ${TOKEN:-SECRET_SENTINEL} must not emit the literal default."""
        compose = """
services:
  web:
    image: nginx:1.27@sha256:%s
    environment:
      TOKEN: ${TOKEN:-SECRET_SENTINEL}
""" % ('a' * 64)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            result = run_parity(root / 'compose.yml')
            web = result['config']['services'][0]
            self.assertEqual(web['env']['TOKEN'], '${TOKEN}')
            blob = json.dumps(result['config']) + json.dumps(gap_dict(result)) + json.dumps(result['findings'])
            self.assertNotIn('SECRET_SENTINEL', blob)
            self.assertTrue(
                any(
                    item['severity'] == 'blocker' and 'literal ${:-}' in item['message']
                    for item in result['findings']
                    if item['service'] == 'web'
                ),
            )

    def test_json_escaped_secret_scrubbed_from_public_tag_expand(self):
        """P1: secret value needing JSON escape must not survive public TAG expansion into image."""
        secret = 'SECRET_"SENTINEL'
        compose = """
services:
  web:
    image: example:${TAG}
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            (root / '.env.vars').write_text('TAG=%s\n' % secret, encoding='utf-8')
            (root / '.env.secrets').write_text('TOKEN=%s\n' % secret, encoding='utf-8')
            result = run_parity(
                root / 'compose.yml',
                env_files=[root / '.env.vars', root / '.env.secrets'],
            )
            blob = json.dumps(result['config']) + json.dumps(gap_dict(result)) + json.dumps(result['findings'])
            self.assertNotIn(secret, blob)
            self.assertNotIn('SECRET_\\"SENTINEL', blob)
            self.assertNotIn(json.dumps(secret)[1:-1], blob)
            web = result['config']['services'][0]
            self.assertNotIn('SECRET_', web['image'])
            self.assertIn('${REDACTED}', web['image'])

    def test_image_and_command_literal_defaults_redacted(self):
        """P1: :- defaults in image/command must not appear in emit or gap text."""
        compose = """
services:
  web:
    image: example:${TAG:-SECRET_SENTINEL}
    command: ["sh", "-c", "echo ${TOKEN:-SECRET_SENTINEL}"]
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            result = run_parity(root / 'compose.yml')
            blob = json.dumps(result['config']) + json.dumps(gap_dict(result)) + json.dumps(result['findings'])
            self.assertNotIn('SECRET_SENTINEL', blob)
            web = result['config']['services'][0]
            self.assertEqual(web['image'], 'example:${TAG}')
            self.assertEqual(web['command'], ['sh', '-c', 'echo ${TOKEN}'])
            self.assertTrue(
                any(item['severity'] == 'blocker' and 'literal ${:-}' in item['message'] for item in result['findings']),
            )

    def test_string_command_default_redacted_before_split(self):
        """P1: command string must be sanitized before shlex so spaced defaults cannot leak."""
        compose = """
services:
  web:
    image: nginx:1@sha256:%s
    command: "echo ${TOKEN:-SECRET_SENTINEL extra}"
    entrypoint: "echo ${TOKEN:-SECRET_SENTINEL extra}"
""" % ('a' * 64)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            result = run_parity(root / 'compose.yml')
            blob = json.dumps(result['config']) + json.dumps(gap_dict(result)) + json.dumps(result['findings'])
            self.assertNotIn('SECRET_SENTINEL', blob)
            web = result['config']['services'][0]
            self.assertEqual(web['command'], ['echo', '${TOKEN}'])
            self.assertEqual(web['entrypoint'], ['echo', '${TOKEN}'])

    def test_workdir_volume_target_port_defaults_redacted(self):
        """P1: working_dir / volume target / published port :- defaults must not leak."""
        compose = """
services:
  web:
    image: nginx:1@sha256:%s
    working_dir: /app/${TOKEN:-SECRET_SENTINEL}
    volumes:
      - type: volume
        source: data
        target: /app/${TOKEN:-SECRET_SENTINEL}
    ports:
      - target: 80
        published: "${PORT:-SECRET_SENTINEL}"
        host_ip: 127.0.0.1
volumes:
  data: {}
""" % ('b' * 64)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            result = run_parity(root / 'compose.yml')
            blob = json.dumps(result['config']) + json.dumps(gap_dict(result)) + json.dumps(result['findings'])
            self.assertNotIn('SECRET_SENTINEL', blob)
            web = result['config']['services'][0]
            self.assertEqual(web['workdir'], '/app/${TOKEN}')
            self.assertEqual(web['volumes'][0]['dst'], '/app/${TOKEN}')
            self.assertEqual(web['ports'][0], '127.0.0.1:${PORT}:80')

    def test_nested_image_default_redacted(self):
        """P1: nested ${TOKEN:-${FALLBACK}SECRET…} must not leave sentinel in image/gap."""
        compose = """
services:
  web:
    image: example:${TOKEN:-${FALLBACK}SECRET_SENTINEL}
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            result = run_parity(root / 'compose.yml')
            blob = json.dumps(result['config']) + json.dumps(gap_dict(result)) + json.dumps(result['findings'])
            self.assertNotIn('SECRET_SENTINEL', blob)
            self.assertEqual(result['config']['services'][0]['image'], 'example:${TOKEN}')

    def test_volume_name_restart_project_defaults_redacted(self):
        """P1: volume name / restart / project name :- defaults must not leak."""
        compose = """
name: demo-${TAG:-SECRET_SENTINEL}
services:
  web:
    image: nginx:1@sha256:%s
    restart: "${POLICY:-SECRET_SENTINEL}"
    volumes:
      - type: volume
        source: data
        target: /data
volumes:
  data:
    name: vol-${TAG:-SECRET_SENTINEL}
""" % ('a' * 64)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            result = run_parity(root / 'compose.yml')
            blob = json.dumps(result['config']) + json.dumps(gap_dict(result)) + json.dumps(result['findings'])
            self.assertNotIn('SECRET_SENTINEL', blob)
            self.assertEqual(result['project'], 'demo-${TAG}')
            web = result['config']['services'][0]
            self.assertEqual(web['restart'], '${POLICY}')
            self.assertEqual(web['volumes'][0]['name'], 'vol-${TAG}')

    def test_gap_messages_use_sanitized_strings_only(self):
        """P1: malformed volume/port blockers must not echo :- literals."""
        compose = """
services:
  web:
    image: nginx:1@sha256:%s
    volumes: ["/app/${TOKEN:-SECRET_SENTINEL}"]
    ports:
      - target: "${PORT:-SECRET_SENTINEL}"
""" % ('b' * 64)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            result = run_parity(root / 'compose.yml')
            blob = json.dumps(result['config']) + json.dumps(gap_dict(result)) + json.dumps(result['findings'])
            self.assertNotIn('SECRET_SENTINEL', blob)

    def test_gap_repr_redacts_before_formatting_backslash_secrets(self):
        """P1: scrub-before-repr so SECRET\\\\suffix cannot defeat post-format scrub."""
        secret = 'SECRET_SENTINEL\\suffix'
        # Raw %r embeds doubled backslashes that a naive raw-substring scrub misses.
        leaked = 'anonymous or malformed volume %r' % (secret,)
        self.assertIn('SECRET_SENTINEL', leaked)
        self.assertNotIn(secret, leaked)  # raw secret (one \\) is absent from repr text
        safe = 'anonymous or malformed volume %s' % gap_repr(secret, {secret})
        self.assertNotIn('SECRET_SENTINEL', safe)
        self.assertIn('${REDACTED}', safe)
        # Defense in depth: scrub_secrets also clears already-repr'd escapes.
        self.assertNotIn('SECRET_SENTINEL', scrub_secrets(leaked, {secret}))

    def test_gap_messages_redact_backslash_secret_before_repr(self):
        """P1: malformed volume/port/health gaps never echo repr-escaped secret bodies.

        Rejudge6 repro: `${TOKEN:-SECRET_SENTINEL\\suffix}` seeds the scrub set, then a
        raw volume/port/health value matching that secret is rejected via gap_repr.
        Covers API + compose-parity (`load_parity`) + `init --full`.
        """
        secret = 'SECRET_SENTINEL\\suffix'
        compose = """
services:
  web:
    image: nginx:1@sha256:%s
    environment:
      TOKEN: ${TOKEN:-%s}
    volumes: [%s]
    ports:
      - target: %s
    healthcheck:
      test: [%s]
""" % ('b' * 64, secret, json.dumps(secret), json.dumps(secret), json.dumps(secret))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(compose, encoding='utf-8')

            result = run_parity(root / 'compose.yml')
            blob = (
                json.dumps(result['config'])
                + json.dumps(gap_dict(result))
                + json.dumps(result['findings'])
            )
            self.assertNotIn('SECRET_SENTINEL', blob)
            messages = ' '.join(item['message'] for item in result['findings'])
            self.assertNotIn(repr(secret), messages)
            self.assertTrue(
                any('malformed volume' in item['message'] for item in result['findings']),
            )

            loaded = load_parity(root / 'compose.yml')
            self.assertNotIn('SECRET_SENTINEL', json.dumps(loaded['findings']) + json.dumps(gap_dict(loaded)))

            from runsub_client.compose_bootstrap import init_from_compose

            out = root / 'drafts'
            drafted = init_from_compose(root / 'compose.yml', out_dir=out, full=True)
            gap_blob = (out / 'compose-gap.json').read_text(encoding='utf-8')
            self.assertNotIn('SECRET_SENTINEL', gap_blob)
            self.assertNotIn('SECRET_SENTINEL', json.dumps(drafted))

        # Same leak class via .env.secrets (compose-parity --env-file path).
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(
                'services:\n  web:\n    image: nginx:1@sha256:%s\n    volumes: [%s]\n'
                % ('c' * 64, json.dumps(secret)),
                encoding='utf-8',
            )
            (root / '.env.secrets').write_text('TOKEN=%s\n' % secret, encoding='utf-8')
            via_env = load_parity(root / 'compose.yml', env_files=['.env.secrets'])
            self.assertNotIn(
                'SECRET_SENTINEL',
                json.dumps(via_env['findings']) + json.dumps(gap_dict(via_env)),
            )

    def test_public_env_default_value_does_not_expand_into_image(self):
        """P1: TAG=${TOKEN:-SECRET} in .env.vars must not become SECRET in image/gap."""
        compose = """
services:
  web:
    image: example:${TAG}
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            (root / '.env.vars').write_text('TAG=${TOKEN:-SECRET_SENTINEL}\n', encoding='utf-8')
            result = run_parity(root / 'compose.yml', env_files=[root / '.env.vars'])
            blob = json.dumps(result['config']) + json.dumps(gap_dict(result)) + json.dumps(result['findings'])
            self.assertNotIn('SECRET_SENTINEL', blob)
            self.assertIn('${TAG}', result['config']['services'][0]['image'])

    def test_healthcheck_retries_default_is_blocker_not_crash(self):
        """P2: healthcheck retries with ${:-} must be a blocker, never ValueError/traceback leak."""
        compose = """
services:
  web:
    image: nginx:1@sha256:%s
    healthcheck:
      test: ["CMD", "true"]
      retries: "${RETRIES:-SECRET_SENTINEL}"
""" % ('c' * 64)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            result = run_parity(root / 'compose.yml')
            blob = json.dumps(result['config']) + json.dumps(gap_dict(result)) + json.dumps(result['findings'])
            self.assertNotIn('SECRET_SENTINEL', blob)
            self.assertTrue(
                any(
                    item['service'] == 'web' and item['severity'] == 'blocker' and 'retries' in item['message']
                    for item in result['findings']
                ),
            )
            health = result['config']['services'][0].get('healthcheck') or {}
            self.assertNotIn('retries', health)

    def test_socket_dest_path_variants_omitted(self):
        """P1: /var/run/docker.sock/ and /var/run/docker.sock/. must omit like exact path."""
        digest = 'sha256:' + 'f' * 64
        for dest in ('/var/run/docker.sock/', '/var/run/docker.sock/.'):
            compose = """
services:
  eng:
    image: x:1@%s
    volumes:
      - ./engine.sock:%s
""" % (digest, dest)
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / 'compose.yml').write_text(compose, encoding='utf-8')
                (root / 'engine.sock').write_text('', encoding='utf-8')
                result = run_parity(root / 'compose.yml')
                self.assertEqual(result['config']['services'], [])
                self.assertTrue(
                    any(item['service'] == 'eng' and 'socket' in item['message'].lower() for item in result['findings']),
                )

    def test_depends_on_and_plus_and_dollar_escape_redacted(self):
        """P1: depends_on, ${:+}, and $${:-} must not emit secret literals."""
        compose = """
services:
  web:
    image: nginx:1@sha256:%s
    depends_on: ["${DEP:-SECRET_SENTINEL}"]
    environment:
      A: "${TOKEN:+SECRET_SENTINEL}"
    env_file: ["$${PATH:-SECRET_SENTINEL}"]
""" % ('a' * 64)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            result = run_parity(root / 'compose.yml')
            blob = json.dumps(result['config']) + json.dumps(gap_dict(result)) + json.dumps(result['findings'])
            self.assertNotIn('SECRET_SENTINEL', blob)
            web = result['config']['services'][0]
            self.assertEqual(web['depends_on'], ['${DEP}'])
            self.assertEqual(web['env']['A'], '${TOKEN}')
            self.assertEqual(web['env_files'], ['$${PATH}'])

    def test_malformed_healthcheck_and_command_quote_are_blockers(self):
        """P2: [CMD-SHELL] alone and unterminated quotes → blockers, not crashes."""
        compose = """
services:
  web:
    image: nginx:1@sha256:%s
    healthcheck:
      test: [CMD-SHELL]
    command: "echo 'unterminated"
""" % ('c' * 64)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            result = run_parity(root / 'compose.yml')
            messages = [item['message'] for item in result['findings'] if item['service'] == 'web']
            self.assertTrue(any('CMD-SHELL' in msg or 'healthcheck' in msg for msg in messages))
            self.assertTrue(any('quoting' in msg for msg in messages))
            self.assertNotIn('command', result['config']['services'][0])

    def test_destination_docker_socket_bind_omitted(self):
        """Socket target /var/run/docker.sock must block even when source is not named docker.sock."""
        digest = 'sha256:' + 'e' * 64
        short = """
services:
  eng:
    image: x:1@%s
    volumes:
      - ./engine.sock:/var/run/docker.sock
""" % digest
        long = """
services:
  eng:
    image: x:1@%s
    volumes:
      - type: bind
        source: ./proxy.sock
        target: /run/docker.sock
""" % digest
        for compose in (short, long):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / 'compose.yml').write_text(compose, encoding='utf-8')
                (root / 'engine.sock').write_text('', encoding='utf-8')
                (root / 'proxy.sock').write_text('', encoding='utf-8')
                result = run_parity(root / 'compose.yml')
                self.assertEqual(result['config']['services'], [])
                self.assertTrue(
                    any(
                        item['service'] == 'eng' and item['severity'] == 'blocker' and 'socket' in item['message'].lower()
                        for item in result['findings']
                    ),
                )
                # Also via init --full emit path.
                from runsub_client.compose_bootstrap import init_from_compose
                drafted = init_from_compose(root / 'compose.yml', full=True)
                self.assertEqual(drafted['services_json']['services'], [])
                self.assertNotIn('docker.sock', json.dumps(drafted['services_json']))

    def test_mixed_reference_operators_do_not_crash_env_parity(self):
        """P2: mixed ${NAME} and ${NAME:-default} must not TypeError on sort."""
        compose = """
services:
  web:
    image: nginx:1.27@sha256:%s
    environment:
      A: ${TOKEN}
      B: ${TOKEN:-fallback}
""" % ('b' * 64)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            (root / '.env.vars').write_text('TOKEN=public\n', encoding='utf-8')
            result = run_parity(root / 'compose.yml', env_files=[root / '.env.vars'])
            self.assertIsInstance(result['findings'], list)
            web = result['config']['services'][0]
            self.assertEqual(web['env']['A'], '${TOKEN}')
            # Literal :- defaults are stripped (secret-safe); expression must not crash env_parity.
            self.assertEqual(web['env']['B'], '${TOKEN}')
            self.assertNotIn('fallback', json.dumps(result['config']))

    def test_null_command_and_numeric_port_are_blockers(self):
        """P2: command: null and ports: [8080] become blockers, not exceptions."""
        compose = """
services:
  web:
    image: nginx:1.27@sha256:%s
    command: null
    entrypoint: null
    ports: [8080]
""" % ('c' * 64)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            result = run_parity(root / 'compose.yml')
            messages = [item['message'] for item in result['findings'] if item['service'] == 'web']
            self.assertTrue(any('command is null' in msg for msg in messages))
            self.assertTrue(any('entrypoint is null' in msg for msg in messages))
            self.assertTrue(any("port '8080'" in msg or 'port "8080"' in msg or "port '8080'" in msg for msg in messages))
            self.assertNotIn('command', result['config']['services'][0])
            self.assertEqual(result['config']['services'][0]['ports'], ['8080'])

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

    def test_multiline_quoted_secret_registers_full_value_for_scrub(self):
        """P1: TOKEN=\"first\\nCANARY\\nlast\" must scrub canary from findings and emit."""
        digest = 'b' * 64
        canary = 'CANARY_SECRET_714982'
        compose = """
services:
  web:
    image: nginx:1@sha256:%s
    env_file: .env.secrets
    command: ["echo", "%s"]
    restart: %s
""" % (digest, canary, canary)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '.env.secrets').write_text(
                'TOKEN="first\n%s\nlast"\n' % canary,
                encoding='utf-8',
            )
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            result = run_parity(root / 'compose.yml')
            blob = (
                json.dumps(result['config'])
                + json.dumps(gap_dict(result))
                + json.dumps(result['findings'])
            )
            self.assertNotIn(canary, blob)
            web = result['config']['services'][0]
            self.assertEqual(web['command'], ['echo', '${REDACTED}'])
            self.assertEqual(web['restart'], '${REDACTED}')
            self.assertFalse(
                any('bare key' in item['message'] for item in result['findings']),
            )

            loaded = load_parity(root / 'compose.yml', env_files=['.env.secrets'])
            self.assertNotIn(canary, json.dumps(loaded['config']) + json.dumps(loaded['findings']))
            from runsub_client.compose_bootstrap import init_from_compose

            out = root / 'drafts'
            drafted = init_from_compose(root / 'compose.yml', out_dir=out, full=True)
            self.assertNotIn(canary, (out / 'services.json').read_text(encoding='utf-8'))
            self.assertNotIn(canary, json.dumps(drafted['gap']))

    def test_public_env_file_multiline_and_invalid_utf8_are_blockers(self):
        """P2: public multiline → blocker not ValueError; invalid UTF-8 secrets → blocker."""
        digest = 'b' * 64
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
""" % digest,
                encoding='utf-8',
            )
            (root / '.env.vars').write_text('FOO="line1\nline2"\n', encoding='utf-8')
            public = run_parity(root / 'compose.yml', env_files=[root / '.env.vars'])
            self.assertGreaterEqual(public['blockers'], 1)
            self.assertTrue(
                any(
                    item['severity'] == 'blocker' and 'could not be parsed' in item['message']
                    for item in public['findings']
                ),
            )
            loaded = load_parity(root / 'compose.yml', env_files=[str(root / '.env.vars')])
            self.assertGreaterEqual(loaded['blockers'], 1)

            (root / 'secret.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    env_file: .env.secrets
""" % digest,
                encoding='utf-8',
            )
            (root / '.env.secrets').write_bytes(b'TOKEN=\xff\xfe\n')
            utf8 = run_parity(root / 'secret.yml')
            self.assertGreaterEqual(utf8['blockers'], 1)
            self.assertTrue(
                any('invalid UTF-8' in item['message'] for item in utf8['findings']),
            )
            via_cli = load_parity(root / 'secret.yml', env_files=['.env.secrets'])
            self.assertGreaterEqual(via_cli['blockers'], 1)
            self.assertTrue(any('invalid UTF-8' in item['message'] for item in via_cli['findings']))

    def test_numeric_service_name_and_scalar_shapes_are_blockers(self):
        """P2: numeric service name / networks:true / depends_on:false / priority:true → blockers."""
        digest = 'b' * 64
        from runsub_client.compose_bootstrap import init_from_compose

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'num.yml').write_text(
                """
services:
  123:
    image: nginx:1@sha256:%s
""" % digest,
                encoding='utf-8',
            )
            numbered = run_parity(root / 'num.yml')
            self.assertGreaterEqual(numbered['blockers'], 1)
            self.assertEqual(numbered['services_translated'], [])
            self.assertTrue(
                any('service name must be a string' in item['message'] for item in numbered['findings']),
            )
            drafted = init_from_compose(root / 'num.yml', full=True)
            self.assertGreaterEqual(drafted['blockers'], 1)

            (root / 'nets.yml').write_text(
                """
networks: true
services:
  web:
    image: nginx:1@sha256:%s
""" % digest,
                encoding='utf-8',
            )
            nets = run_parity(root / 'nets.yml')
            self.assertGreaterEqual(nets['blockers'], 1)
            self.assertTrue(
                any('top-level networks' in item['message'] for item in nets['findings']),
            )

            (root / 'dep.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    depends_on: false
""" % digest,
                encoding='utf-8',
            )
            dep = run_parity(root / 'dep.yml')
            self.assertGreaterEqual(dep['blockers'], 1)
            self.assertTrue(any('depends_on' in item['message'] for item in dep['findings']))

            (root / 'prio.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    networks:
      default:
        priority: true
""" % digest,
                encoding='utf-8',
            )
            prio = run_parity(root / 'prio.yml')
            self.assertGreaterEqual(prio['blockers'], 1)
            self.assertTrue(
                any(
                    item['severity'] == 'blocker' and 'boolean' in item['message']
                    for item in prio['findings']
                ),
            )
            loaded = load_parity(root / 'prio.yml')
            self.assertGreaterEqual(loaded['blockers'], 1)

    def test_escaped_single_quote_multiline_secret_scrubs(self):
        """P1: TOKEN='first\\'value\\nCANARY\\nlast' must scrub canary from findings/emit."""
        digest = 'b' * 64
        canary = 'CANARY_REJUDGE_801729'
        compose = """
services:
  web:
    image: nginx:1@sha256:%s
    env_file: .env.secrets
    command: ["echo", "%s"]
    restart: %s
""" % (digest, canary, canary)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '.env.secrets').write_text(
                "TOKEN='first\\'value\n%s\nlast'\n" % canary,
                encoding='utf-8',
            )
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            result = run_parity(root / 'compose.yml')
            blob = (
                json.dumps(result['config'])
                + json.dumps(gap_dict(result))
                + json.dumps(result['findings'])
            )
            self.assertNotIn(canary, blob)
            self.assertFalse(any('bare key' in item['message'] for item in result['findings']))
            web = result['config']['services'][0]
            self.assertEqual(web['command'], ['echo', '${REDACTED}'])
            self.assertEqual(web['restart'], '${REDACTED}')

            loaded = load_parity(root / 'compose.yml', env_files=['.env.secrets'])
            self.assertNotIn(canary, json.dumps(loaded['config']) + json.dumps(loaded['findings']))
            from runsub_client.compose_bootstrap import init_from_compose

            drafted = init_from_compose(root / 'compose.yml', full=True)
            self.assertNotIn(canary, json.dumps(drafted['services_json']) + json.dumps(drafted['gap']))

    def test_utf8_decode_keeps_prior_secret_lines_for_scrub(self):
        """P1: TOKEN=canary then invalid UTF-8 must still scrub canary (fail-closed)."""
        digest = 'b' * 64
        canary = 'CANARY_REJUDGE_801729'
        compose = """
services:
  web:
    image: nginx:1@sha256:%s
    env_file: .env.secrets
    command: ["echo", "%s"]
    restart: %s
""" % (digest, canary, canary)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '.env.secrets').write_bytes(
                ('TOKEN=%s\n' % canary).encode('utf-8') + b'BROKEN=\xff\xfe\n',
            )
            (root / 'compose.yml').write_text(compose, encoding='utf-8')
            result = run_parity(root / 'compose.yml')
            blob = json.dumps(result['config']) + json.dumps(result['findings'])
            self.assertNotIn(canary, blob)
            self.assertGreaterEqual(result['blockers'], 1)
            self.assertTrue(any('invalid UTF-8' in item['message'] for item in result['findings']))
            self.assertEqual(result['config']['services'][0]['command'], ['echo', '${REDACTED}'])
            self.assertEqual(result['config']['services'][0]['restart'], '${REDACTED}')

            loaded = load_parity(root / 'compose.yml', env_files=['.env.secrets'])
            self.assertNotIn(canary, json.dumps(loaded['config']) + json.dumps(loaded['findings']))
            from runsub_client.compose_bootstrap import init_from_compose

            drafted = init_from_compose(root / 'compose.yml', full=True)
            self.assertNotIn(canary, json.dumps(drafted['services_json']) + json.dumps(drafted['gap']))

    def test_restart_enum_survives_secret_value_collision(self):
        """P2: TOKEN=unless-stopped must not scrub restart: unless-stopped / on-failure."""
        digest = 'b' * 64
        from runsub_client.compose_bootstrap import init_from_compose

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for policy in ('unless-stopped', 'on-failure'):
                (root / '.env.secrets').write_text('TOKEN=%s\n' % policy, encoding='utf-8')
                (root / 'compose.yml').write_text(
                    """
services:
  web:
    image: nginx:1@sha256:%s
    env_file: .env.secrets
    restart: %s
""" % (digest, policy),
                    encoding='utf-8',
                )
                result = run_parity(root / 'compose.yml')
                self.assertEqual(result['config']['services'][0]['restart'], policy)
                self.assertEqual(result['blockers'], 0)
                loaded = load_parity(root / 'compose.yml', env_files=['.env.secrets'])
                self.assertEqual(loaded['config']['services'][0]['restart'], policy)
                self.assertEqual(loaded['blockers'], 0)
                drafted = init_from_compose(root / 'compose.yml', full=True)
                self.assertEqual(drafted['services_json']['services'][0]['restart'], policy)
                self.assertEqual(drafted['blockers'], 0)

    def test_network_internal_true_allowed_priority_true_blocked(self):
        """P2: top-level internal: true ok; service-attachment internal/priority blocked."""
        digest = 'b' * 64
        from runsub_client.compose_bootstrap import init_from_compose

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(
                """
networks:
  private:
    internal: true
services:
  web:
    image: nginx:1@sha256:%s
    networks: [private]
""" % digest,
                encoding='utf-8',
            )
            result = run_parity(root / 'compose.yml')
            self.assertEqual(result['blockers'], 0)
            self.assertEqual(result['config']['services'][0]['network'], 'internal')
            loaded = load_parity(root / 'compose.yml')
            self.assertEqual(loaded['blockers'], 0)
            drafted = init_from_compose(root / 'compose.yml', full=True)
            self.assertEqual(drafted['blockers'], 0)

            (root / 'svc.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    networks:
      default:
        internal: true
""" % digest,
                encoding='utf-8',
            )
            svc = run_parity(root / 'svc.yml')
            self.assertGreaterEqual(svc['blockers'], 1)
            self.assertTrue(
                any(
                    item['severity'] == 'blocker' and 'internal' in item['message']
                    for item in svc['findings']
                ),
            )
            loaded_svc = load_parity(root / 'svc.yml')
            self.assertGreaterEqual(loaded_svc['blockers'], 1)

            (root / 'prio.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    networks:
      default:
        priority: true
""" % digest,
                encoding='utf-8',
            )
            prio = run_parity(root / 'prio.yml')
            self.assertGreaterEqual(prio['blockers'], 1)
            self.assertTrue(
                any(
                    item['severity'] == 'blocker' and 'priority' in item['message']
                    for item in prio['findings']
                ),
            )

    def test_quoted_escaped_secret_decodes_into_scrub_set(self):
        """P1: TOKEN='CANARY\\'suffix' registers decoded form; canary must not emit."""
        digest = 'b' * 64
        canary = 'CANARY_AUDIT_927461'
        decoded = canary + "'suffix"
        from runsub_client.compose_bootstrap import init_from_compose

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '.env.secrets').write_text(
                "TOKEN='%s\\'suffix'\n" % canary,
                encoding='utf-8',
            )
            (root / 'compose.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    env_file: .env.secrets
    command: ["echo", "%s"]
""" % (digest, decoded),
                encoding='utf-8',
            )
            result = run_parity(root / 'compose.yml')
            blob = json.dumps(result['config']) + json.dumps(result['findings'])
            self.assertNotIn(canary, blob)
            self.assertNotIn(decoded, blob)
            self.assertEqual(result['config']['services'][0]['command'], ['echo', '${REDACTED}'])
            self.assertGreaterEqual(result['blockers'], 1)

            loaded = load_parity(root / 'compose.yml', env_files=['.env.secrets'])
            self.assertNotIn(canary, json.dumps(loaded['config']) + json.dumps(loaded['findings']))
            drafted = init_from_compose(root / 'compose.yml', full=True)
            self.assertNotIn(canary, json.dumps(drafted['services_json']) + json.dumps(drafted['gap']))

            # Double-quoted \\n escapes register in decoded form too.
            (root / '.env.secrets').write_text('TOKEN="line1\\nline2"\n', encoding='utf-8')
            (root / 'nl.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    env_file: .env.secrets
    command: ["echo", "line1\nline2"]
""" % digest,
                encoding='utf-8',
            )
            nl = run_parity(root / 'nl.yml')
            self.assertNotIn('line1', json.dumps(nl['config']))
            self.assertEqual(nl['config']['services'][0]['command'][0], 'echo')
            self.assertTrue(all('line' not in part for part in nl['config']['services'][0]['command'][1:]))

    def test_utf8_corrupt_line_keeps_later_secrets_for_scrub(self):
        """P1: corrupt line before TOKEN=canary must not leave canary unscrubbed."""
        digest = 'b' * 64
        canary = 'CANARY_AUDIT_927461'
        from runsub_client.compose_bootstrap import init_from_compose

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '.env.secrets').write_bytes(
                b'BROKEN=\xff\n' + ('TOKEN=%s\n' % canary).encode('utf-8'),
            )
            (root / 'compose.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    env_file: .env.secrets
    command: ["echo", "%s"]
""" % (digest, canary),
                encoding='utf-8',
            )
            result = run_parity(root / 'compose.yml')
            self.assertNotIn(canary, json.dumps(result['config']) + json.dumps(result['findings']))
            self.assertEqual(result['config']['services'][0]['command'], ['echo', '${REDACTED}'])
            self.assertTrue(any('invalid UTF-8' in item['message'] for item in result['findings']))

            # CR-only endings with a corrupt middle line.
            (root / '.env.secrets').write_bytes(
                b'TOKEN=before\rBROKEN=\xff\rTOKEN=%s\r' % canary.encode('utf-8'),
            )
            cr = run_parity(root / 'compose.yml')
            self.assertNotIn(canary, json.dumps(cr['config']))
            self.assertEqual(cr['config']['services'][0]['command'], ['echo', '${REDACTED}'])

            loaded = load_parity(root / 'compose.yml', env_files=['.env.secrets'])
            self.assertNotIn(canary, json.dumps(loaded['config']) + json.dumps(loaded['findings']))
            drafted = init_from_compose(root / 'compose.yml', full=True)
            self.assertNotIn(canary, json.dumps(drafted['services_json']) + json.dumps(drafted['gap']))

    def test_null_volume_declaration_is_declared_empty_map(self):
        """P2: volumes: {store: null} is declared; undeclared volumes are omitted."""
        digest = 'b' * 64
        from runsub_client.compose_bootstrap import init_from_compose

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    volumes: [store:/data]
volumes:
  store: null
""" % digest,
                encoding='utf-8',
            )
            result = run_parity(root / 'compose.yml')
            self.assertEqual(result['blockers'], 0)
            self.assertEqual(
                result['config']['services'][0]['volumes'],
                [{'type': 'volume', 'name': 'store', 'dst': '/data', 'readonly': False}],
            )
            loaded = load_parity(root / 'compose.yml')
            self.assertEqual(loaded['blockers'], 0)
            drafted = init_from_compose(root / 'compose.yml', full=True)
            self.assertEqual(drafted['blockers'], 0)

            (root / 'missing.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    volumes: [missing:/data]
""" % digest,
                encoding='utf-8',
            )
            missing = run_parity(root / 'missing.yml')
            self.assertGreaterEqual(missing['blockers'], 1)
            self.assertTrue(
                any('not declared' in item['message'] for item in missing['findings']),
            )
            self.assertEqual(missing['config']['services'][0]['volumes'], [])

    def test_trailing_comment_after_quoted_secret_still_scrubs(self):
        """P1: TOKEN='CANARY\\'suffix' # comment must decode into scrub set."""
        digest = 'b' * 64
        canary = 'CANARY_AUDIT_927461'
        decoded = canary + "'suffix"
        from runsub_client.compose_bootstrap import init_from_compose

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '.env.secrets').write_text(
                "TOKEN='%s\\'suffix' # comment\n" % canary,
                encoding='utf-8',
            )
            (root / 'compose.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    env_file: .env.secrets
    command: ["echo", %s]
""" % (digest, json.dumps(decoded)),
                encoding='utf-8',
            )
            result = run_parity(root / 'compose.yml')
            blob = json.dumps(result['config']) + json.dumps(result['findings'])
            self.assertNotIn(canary, blob)
            self.assertNotIn(decoded, blob)
            self.assertEqual(result['config']['services'][0]['command'], ['echo', '${REDACTED}'])
            self.assertGreaterEqual(result['blockers'], 1)
            loaded = load_parity(root / 'compose.yml', env_files=['.env.secrets'])
            self.assertNotIn(decoded, json.dumps(loaded['config']) + json.dumps(loaded['findings']))
            drafted = init_from_compose(root / 'compose.yml', full=True)
            self.assertNotIn(decoded, json.dumps(drafted['services_json']) + json.dumps(drafted['gap']))

    def test_unknown_escape_preserved_in_scrub_set(self):
        """P1: TOKEN='CANARY\\q\\'suffix' resolves to CANARY\\q'suffix and must scrub."""
        digest = 'b' * 64
        canary = 'CANARY_AUDIT_927461'
        resolved = canary + "\\q'suffix"
        from runsub_client.compose_bootstrap import init_from_compose

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '.env.secrets').write_text(
                "TOKEN='%s\\q\\'suffix'\n" % canary,
                encoding='utf-8',
            )
            (root / 'compose.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    env_file: .env.secrets
    command: ["echo", %s]
""" % (digest, json.dumps(resolved)),
                encoding='utf-8',
            )
            result = run_parity(root / 'compose.yml')
            blob = json.dumps(result['config']) + json.dumps(result['findings'])
            self.assertNotIn(canary, blob)
            self.assertNotIn(resolved, blob)
            self.assertEqual(result['config']['services'][0]['command'], ['echo', '${REDACTED}'])
            self.assertGreaterEqual(result['blockers'], 1)

            (root / '.env.secrets').write_text(
                'TOKEN="%s\\q\\"suffix"\n' % canary,
                encoding='utf-8',
            )
            resolved_dq = canary + '\\q"suffix'
            (root / 'dq.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    env_file: .env.secrets
    command: ["echo", %s]
""" % (digest, json.dumps(resolved_dq)),
                encoding='utf-8',
            )
            dq = run_parity(root / 'dq.yml')
            self.assertNotIn(resolved_dq, json.dumps(dq['config']))
            loaded = load_parity(root / 'compose.yml', env_files=['.env.secrets'])
            self.assertNotIn(canary, json.dumps(loaded['config']))
            drafted = init_from_compose(root / 'compose.yml', full=True)
            self.assertNotIn(canary, json.dumps(drafted['services_json']))

    def test_utf8_skip_inside_open_quote_keeps_later_token(self):
        """P1: corrupt line closing an open quote must not absorb later TOKEN=canary."""
        digest = 'b' * 64
        canary = 'CANARY_AUDIT_927461'
        from runsub_client.compose_bootstrap import init_from_compose

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '.env.secrets').write_bytes(
                b'OTHER="first\nBROKEN=\xff"\nTOKEN=%s\n' % canary.encode('utf-8'),
            )
            (root / 'compose.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    env_file: .env.secrets
    command: ["echo", "%s"]
""" % (digest, canary),
                encoding='utf-8',
            )
            result = run_parity(root / 'compose.yml')
            self.assertNotIn(canary, json.dumps(result['config']) + json.dumps(result['findings']))
            self.assertEqual(result['config']['services'][0]['command'], ['echo', '${REDACTED}'])
            self.assertTrue(any('invalid UTF-8' in item['message'] for item in result['findings']))
            loaded = load_parity(root / 'compose.yml', env_files=['.env.secrets'])
            self.assertNotIn(canary, json.dumps(loaded['config']) + json.dumps(loaded['findings']))
            drafted = init_from_compose(root / 'compose.yml', full=True)
            self.assertNotIn(canary, json.dumps(drafted['services_json']) + json.dumps(drafted['gap']))

    def test_double_quote_control_escapes_decode_for_scrub(self):
        """P1: double-quoted \\a \\b \\f \\v decode like Compose; \\q stays preserved."""
        digest = 'b' * 64
        from runsub_client.compose_bootstrap import init_from_compose

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cases = [
                ('a', '\a'),
                ('b', '\b'),
                ('f', '\f'),
                ('v', '\v'),
            ]
            for letter, control in cases:
                canary = 'CANARY%sSUFFIX' % control
                (root / '.env.secrets').write_text(
                    'TOKEN="CANARY\\%sSUFFIX"\n' % letter,
                    encoding='utf-8',
                )
                (root / 'compose.yml').write_text(
                    """
services:
  web:
    image: nginx:1@sha256:%s
    env_file: .env.secrets
    command: ["echo", %s]
""" % (digest, json.dumps(canary)),
                    encoding='utf-8',
                )
                result = run_parity(root / 'compose.yml')
                blob = json.dumps(result['config']) + json.dumps(result['findings'])
                self.assertNotIn('CANARY', blob, msg='\\%s' % letter)
                self.assertEqual(
                    result['config']['services'][0]['command'],
                    ['echo', '${REDACTED}'],
                    msg='\\%s' % letter,
                )
                self.assertGreaterEqual(result['blockers'], 1, msg='\\%s' % letter)
                loaded = load_parity(root / 'compose.yml', env_files=['.env.secrets'])
                self.assertNotIn('CANARY', json.dumps(loaded['config']), msg='\\%s' % letter)
                drafted = init_from_compose(root / 'compose.yml', full=True)
                self.assertNotIn('CANARY', json.dumps(drafted['services_json']), msg='\\%s' % letter)

            # Unknown \\q must remain preserved and still scrub the Compose value.
            preserved = 'CANARY\\qSUFFIX'
            (root / '.env.secrets').write_text('TOKEN="CANARY\\qSUFFIX"\n', encoding='utf-8')
            (root / 'compose.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    env_file: .env.secrets
    command: ["echo", %s]
""" % (digest, json.dumps(preserved)),
                encoding='utf-8',
            )
            result = run_parity(root / 'compose.yml')
            self.assertNotIn('CANARY', json.dumps(result['config']))
            self.assertEqual(result['config']['services'][0]['command'], ['echo', '${REDACTED}'])

    def test_empty_secret_assignment_does_not_crash(self):
        """P1: TOKEN= / TOKEN=   must not IndexError; UTF-8 after OTHER= still scrubs."""
        digest = 'b' * 64
        canary = 'CANARY_AUDIT_927461'
        from runsub_client.compose_bootstrap import init_from_compose

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'compose.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    env_file: .env.secrets
    command: ["echo", "hi"]
""" % digest,
                encoding='utf-8',
            )
            for body in ('TOKEN=\n', 'TOKEN=   \n', 'TOKEN=\t\n'):
                (root / '.env.secrets').write_text(body, encoding='utf-8')
                result = run_parity(root / 'compose.yml')
                self.assertEqual(len(result['config']['services']), 1)
                loaded = load_parity(root / 'compose.yml', env_files=['.env.secrets'])
                self.assertEqual(len(loaded['config']['services']), 1)
                drafted = init_from_compose(root / 'compose.yml', full=True)
                self.assertEqual(len(drafted['services_json']['services']), 1)

            (root / '.env.secrets').write_bytes(
                b'OTHER=\nBROKEN=\xff\nTOKEN=%s\n' % canary.encode('utf-8'),
            )
            (root / 'compose.yml').write_text(
                """
services:
  web:
    image: nginx:1@sha256:%s
    env_file: .env.secrets
    command: ["echo", "%s"]
""" % (digest, canary),
                encoding='utf-8',
            )
            result = run_parity(root / 'compose.yml')
            self.assertNotIn(canary, json.dumps(result['config']) + json.dumps(result['findings']))
            self.assertEqual(result['config']['services'][0]['command'], ['echo', '${REDACTED}'])
            loaded = load_parity(root / 'compose.yml', env_files=['.env.secrets'])
            self.assertNotIn(canary, json.dumps(loaded['config']))
            drafted = init_from_compose(root / 'compose.yml', full=True)
            self.assertNotIn(canary, json.dumps(drafted['services_json']))

    def test_outside_bind_unmapped_is_blocker_not_emitted(self):
        """PR-3: host paths outside project root fail closed without --bind-map."""
        digest = 'a' * 64
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'proj'
            root.mkdir()
            outside = Path(tmp) / 'home' / '.ssh'
            outside.mkdir(parents=True)
            (root / 'compose.yml').write_text(
                """
services:
  agent:
    image: x:1@sha256:%s
    volumes: ["%s:/home/node/.ssh:ro"]
""" % (digest, outside),
                encoding='utf-8',
            )
            result = run_parity(root / 'compose.yml')
            services = result['config']['services']
            self.assertEqual(len(services), 1)
            self.assertEqual(services[0]['volumes'], [])
            self.assertFalse(any(str(outside) in json.dumps(vol) for vol in services[0].get('volumes', [])))
            self.assertTrue(
                any(
                    item['service'] == 'agent'
                    and item['severity'] == 'blocker'
                    and 'outside the project root' in item['message']
                    and 'bind map' in item['message']
                    for item in result['findings']
                ),
            )
            # Emitted config must not contain the escaping host path.
            self.assertNotIn(str(outside.resolve()), json.dumps(result['config']))

    def test_outside_bind_remapped_via_operator_map(self):
        """PR-3: --bind-map rewrites SSH/docker-config-style binds under project root."""
        digest = 'b' * 64
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'proj'
            root.mkdir()
            ssh_dest = root / 'secrets' / 'ssh'
            ssh_dest.mkdir(parents=True)
            docker_dest = root / 'secrets' / 'docker-config.json'
            docker_dest.write_text('{}', encoding='utf-8')
            outside_ssh = Path(tmp) / 'home' / '.ssh'
            outside_ssh.mkdir(parents=True)
            outside_docker = Path(tmp) / 'home' / '.docker' / 'config.json'
            outside_docker.parent.mkdir(parents=True)
            outside_docker.write_text('{}', encoding='utf-8')
            nested = Path(tmp) / 'other-repo'
            nested.mkdir()
            nested_dest = root / 'vendor' / 'nested'
            nested_dest.mkdir(parents=True)
            bind_map = {
                str(outside_ssh.resolve()): 'secrets/ssh',
                str(outside_docker.resolve()): 'secrets/docker-config.json',
                str(nested.resolve()): 'vendor/nested',
            }
            (root / 'binds.json').write_text(json.dumps(bind_map), encoding='utf-8')
            (root / 'compose.yml').write_text(
                """
services:
  agent:
    image: x:1@sha256:%s
    volumes:
      - %s:/home/node/.ssh:ro
      - %s:/root/.docker/config.json:ro
      - %s:%s
""" % (digest, outside_ssh, outside_docker, nested, nested),
                encoding='utf-8',
            )
            result = load_parity(
                root / 'compose.yml',
                bind_map_path=root / 'binds.json',
            )
            agent = result['config']['services'][0]
            srcs = {vol['src'] for vol in agent['volumes']}
            self.assertEqual(
                srcs,
                {
                    str(ssh_dest.resolve()),
                    str(docker_dest.resolve()),
                    str(nested_dest.resolve()),
                },
            )
            self.assertFalse(any('outside the project root' in item['message'] for item in result['findings']))
            # Fail-closed on sources: remapped src never escapes project (dst may keep a
            # container path that mirrors a former host absolute path).
            for vol in agent['volumes']:
                self.assertTrue(Path(vol['src']).resolve().is_relative_to(root.resolve()))
                self.assertNotEqual(vol['src'], str(outside_ssh.resolve()))
                self.assertNotEqual(vol['src'], str(outside_docker.resolve()))
                self.assertNotEqual(vol['src'], str(nested.resolve()))

            from runsub_client.compose_bootstrap import init_from_compose

            drafted = init_from_compose(
                root / 'compose.yml',
                full=True,
                bind_map_path=root / 'binds.json',
            )
            drafted_srcs = {vol['src'] for vol in drafted['services_json']['services'][0]['volumes']}
            self.assertEqual(drafted_srcs, srcs)

    def test_bind_map_remap_to_docker_sock_omits_service(self):
        """P1: --bind-map target named docker.sock must omit like a direct socket mount."""
        digest = 'c' * 64
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'proj'
            root.mkdir()
            sock_dest = root / 'state' / 'docker.sock'
            sock_dest.parent.mkdir(parents=True)
            sock_dest.write_text('', encoding='utf-8')
            outside = Path(tmp) / 'host' / 'engine.sock'
            outside.parent.mkdir(parents=True)
            outside.write_text('', encoding='utf-8')
            bind_map = {str(outside.resolve()): 'state/docker.sock'}
            (root / 'binds.json').write_text(json.dumps(bind_map), encoding='utf-8')
            (root / 'compose.yml').write_text(
                """
services:
  eng:
    image: x:1@sha256:%s
    volumes: ["%s:/engine.sock"]
""" % (digest, outside),
                encoding='utf-8',
            )
            result = load_parity(root / 'compose.yml', bind_map_path=root / 'binds.json')
            self.assertEqual(result['config']['services'], [])
            self.assertTrue(
                any('socket' in item['message'].lower() for item in result['findings']),
            )
            blob = json.dumps(result['config'])
            self.assertNotIn('docker.sock', blob)

            from runsub_client.compose_bootstrap import init_from_compose

            drafted = init_from_compose(
                root / 'compose.yml',
                full=True,
                bind_map_path=root / 'binds.json',
            )
            self.assertEqual(drafted['services_json']['services'], [])
            self.assertNotIn('docker.sock', json.dumps(drafted['services_json']))
            self.assertTrue(
                any('socket' in item['message'].lower() for item in drafted['gap']['findings']),
            )

    def test_bind_map_symlink_to_docker_sock_omits_after_remap(self):
        """P1: remap target that symlinks to docker.sock must also omit."""
        digest = 'd' * 64
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'proj'
            root.mkdir()
            real_sock = root / 'state' / 'docker.sock'
            real_sock.parent.mkdir(parents=True)
            real_sock.write_text('', encoding='utf-8')
            alias = root / 'state' / 'engine.sock'
            alias.symlink_to(real_sock)
            outside = Path(tmp) / 'host' / 'alias.sock'
            outside.parent.mkdir(parents=True)
            outside.write_text('', encoding='utf-8')
            (root / 'binds.json').write_text(
                json.dumps({str(outside.resolve()): 'state/engine.sock'}),
                encoding='utf-8',
            )
            (root / 'compose.yml').write_text(
                """
services:
  eng:
    image: x:1@sha256:%s
    volumes: ["%s:/var/run/docker.sock"]
""" % (digest, outside),
                encoding='utf-8',
            )
            # Destination is already docker.sock - omit before remap; also cover source-only case.
            result = load_parity(root / 'compose.yml', bind_map_path=root / 'binds.json')
            self.assertEqual(result['config']['services'], [])

            (root / 'compose.yml').write_text(
                """
services:
  eng:
    image: x:1@sha256:%s
    volumes: ["%s:/engine.sock"]
""" % (digest, outside),
                encoding='utf-8',
            )
            result = load_parity(root / 'compose.yml', bind_map_path=root / 'binds.json')
            self.assertEqual(result['config']['services'], [])
            self.assertNotIn('docker.sock', json.dumps(result['config']))

    def test_bind_map_docker_sock_symlink_to_engine_still_omits(self):
        """P1: map target state/docker.sock→engine.sock must omit (pre-resolve hop)."""
        digest = 'f' * 64
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'proj'
            root.mkdir()
            state = root / 'state'
            state.mkdir()
            engine = state / 'engine.sock'
            engine.write_text('', encoding='utf-8')
            dock = state / 'docker.sock'
            dock.symlink_to(engine)
            outside = Path(tmp) / 'host' / 'x.sock'
            outside.parent.mkdir(parents=True)
            outside.write_text('', encoding='utf-8')
            (root / 'binds.json').write_text(
                json.dumps({str(outside.resolve()): 'state/docker.sock'}),
                encoding='utf-8',
            )
            (root / 'compose.yml').write_text(
                """
services:
  eng:
    image: x:1@sha256:%s
    volumes: ["%s:/engine.sock"]
""" % (digest, outside),
                encoding='utf-8',
            )
            result = load_parity(root / 'compose.yml', bind_map_path=root / 'binds.json')
            self.assertEqual(result['config']['services'], [])
            self.assertGreaterEqual(result['blockers'], 1)
            self.assertTrue(any('socket' in item['message'].lower() for item in result['findings']))
            self.assertNotIn('engine.sock', json.dumps(result['config']))
            self.assertNotIn('docker.sock', json.dumps(result['config']))

            from runsub_client.compose_bootstrap import init_from_compose

            drafted = init_from_compose(
                root / 'compose.yml',
                full=True,
                bind_map_path=root / 'binds.json',
            )
            self.assertEqual(drafted['services_json']['services'], [])
            self.assertGreaterEqual(drafted['blockers'], 1)
            self.assertNotIn('docker.sock', json.dumps(drafted['services_json']))
            self.assertNotIn('engine.sock', json.dumps(drafted['services_json']))

    def test_bind_map_multihop_alias_through_docker_sock_omits(self):
        """P1: alias.sock→docker.sock→engine.sock map target must omit on both CLI routes."""
        digest = '1' * 64
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'proj'
            root.mkdir()
            state = root / 'state'
            state.mkdir()
            engine = state / 'engine.sock'
            engine.write_text('', encoding='utf-8')
            dock = state / 'docker.sock'
            dock.symlink_to(engine)
            alias = state / 'alias.sock'
            alias.symlink_to(dock)
            outside = Path(tmp) / 'host' / 'y.sock'
            outside.parent.mkdir(parents=True)
            outside.write_text('', encoding='utf-8')
            (root / 'binds.json').write_text(
                json.dumps({str(outside.resolve()): 'state/alias.sock'}),
                encoding='utf-8',
            )
            (root / 'compose.yml').write_text(
                """
services:
  eng:
    image: x:1@sha256:%s
    volumes: ["%s:/engine.sock"]
""" % (digest, outside),
                encoding='utf-8',
            )
            result = load_parity(root / 'compose.yml', bind_map_path=root / 'binds.json')
            self.assertEqual(result['config']['services'], [])
            self.assertGreaterEqual(result['blockers'], 1)
            self.assertTrue(any('socket' in item['message'].lower() for item in result['findings']))

            from runsub_client.compose_bootstrap import init_from_compose

            drafted = init_from_compose(
                root / 'compose.yml',
                full=True,
                bind_map_path=root / 'binds.json',
            )
            self.assertEqual(drafted['services_json']['services'], [])
            self.assertGreaterEqual(drafted['blockers'], 1)
            self.assertTrue(
                any('socket' in item['message'].lower() for item in drafted['gap']['findings']),
            )

    def test_unknown_tilde_user_bind_map_is_compose_import_error(self):
        """P2: ~missing_user in --bind-map → ComposeImportError, not RuntimeError traceback."""
        digest = 'e' * 64
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'proj'
            root.mkdir()
            (root / 'compose.yml').write_text(
                """
services:
  web:
    image: x:1@sha256:%s
""" % digest,
                encoding='utf-8',
            )
            (root / 'binds.json').write_text(
                json.dumps({'~__runsub_judge_missing_user__/keys': 'secrets/ssh'}),
                encoding='utf-8',
            )
            with self.assertRaises(ComposeImportError) as ctx:
                load_parity(root / 'compose.yml', bind_map_path=root / 'binds.json')
            self.assertIn('bind map', str(ctx.exception).lower())
            self.assertIn('home', str(ctx.exception).lower())

            from runsub_client.compose_bootstrap import init_from_compose

            with self.assertRaises(ComposeImportError):
                init_from_compose(
                    root / 'compose.yml',
                    full=True,
                    bind_map_path=root / 'binds.json',
                )

    def test_unknown_tilde_user_bind_source_is_compose_import_error(self):
        """P2: ~missing_user in Compose bind source → ComposeImportError (both APIs)."""
        digest = '2' * 64
        missing = '~__runsub_rejudge_missing_user__/keys'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'proj'
            root.mkdir()
            (root / 'compose.yml').write_text(
                """
services:
  web:
    image: x:1@sha256:%s
    volumes: ["%s:/keys:ro"]
""" % (digest, missing),
                encoding='utf-8',
            )
            with self.assertRaises(ComposeImportError) as ctx:
                load_parity(root / 'compose.yml')
            message = str(ctx.exception).lower()
            self.assertIn('bind source', message)
            self.assertIn('home', message)
            with self.assertRaises(ComposeImportError):
                run_parity(root / 'compose.yml')

            from runsub_client.compose_bootstrap import init_from_compose

            with self.assertRaises(ComposeImportError) as init_ctx:
                init_from_compose(root / 'compose.yml', full=True)
            self.assertIn('home', str(init_ctx.exception).lower())

            # Valid bind-map must not mask Compose-source ~user expand failure.
            (root / 'secrets' / 'ssh').mkdir(parents=True)
            (root / 'binds.json').write_text(
                json.dumps({str((root / 'outside-keys').resolve()): 'secrets/ssh'}),
                encoding='utf-8',
            )
            with self.assertRaises(ComposeImportError) as mapped:
                load_parity(root / 'compose.yml', bind_map_path=root / 'binds.json')
            self.assertIn('bind source', str(mapped.exception).lower())
            with self.assertRaises(ComposeImportError):
                init_from_compose(
                    root / 'compose.yml',
                    full=True,
                    bind_map_path=root / 'binds.json',
                )


if __name__ == '__main__':
    unittest.main()
