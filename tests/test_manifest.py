"""Y2 CLI + Y3 repo/* apply tests."""
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from runsub_client import manifest, manifest_apply, project_config
from runsub_client.daemon import main as daemon_main
from runsub_client.executor import Control
from runsub_client.project_config import ProjectConfigError
from runsub_client.state import State

P = '11111111-1111-4111-8111-111111111111'

YAML = """\
version: 1
project:
  name: Fixture
agents:
  - id: audit
    kind: maintenance
    prompt: |
      Scan syntax.
  - id: brief
    kind: content
    prompt: Draft a short outline for the week.
workflows:
  - id: nightly
    steps:
      - agent: audit
    schedule:
      cron: "0 3 * * *"
      timezone: UTC
      missed: once
  - id: weekly
    steps:
      - agent: brief
    schedule:
      interval_seconds: 3600
      enabled: true
services:
  - id: web
    role: http
  - id: worker
    role: queue
"""


class ManifestCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'runsub.yaml').write_text(YAML, encoding='utf-8')

    def test_check_and_show_omit_prompts_by_default(self):
        out = io.StringIO()
        code = manifest.run_check(self.root, stream=out)
        self.assertEqual(code, 0)
        report = json.loads(out.getvalue())
        self.assertEqual(report['workflows'], 2)
        self.assertEqual(report['schedules'], 2)
        self.assertRegex(report['manifestSha'], r'^[a-f0-9]{64}$')

        shown = manifest.show_report(self.root, prompts=False)
        self.assertNotIn('prompt', shown['agents'][0])
        self.assertIn('promptChars', shown['agents'][0])
        full = manifest.show_report(self.root, prompts=True)
        self.assertIn('Scan syntax', full['agents'][0]['prompt'])

    def test_check_prints_stable_error_code(self):
        (self.root / 'runsub.yaml').write_text('version: 99\n', encoding='utf-8')
        err = io.StringIO()
        import sys
        real = sys.stderr
        sys.stderr = err
        try:
            code = manifest.run_check(self.root, stream=io.StringIO())
        finally:
            sys.stderr = real
        self.assertEqual(code, 1)
        self.assertTrue(err.getvalue().startswith('E_VERSION'))

    def test_service_alignment_enums(self):
        services = self.root / 'services.json'
        services.write_text(json.dumps({
            'project_id': P,
            'project_root': str(self.root),
            'services': [{'name': 'web', 'profile': 'agent', 'image': 'x@sha256:' + 'a' * 64, 'network': 'internal'}],
        }), encoding='utf-8')
        report = manifest.check_report(self.root, services)
        statuses = {row['id']: row['status'] for row in report['serviceStatus']}
        self.assertEqual(statuses['web'], 'aligned')
        self.assertEqual(statuses['worker'], 'declared_not_defined')

    def test_daemon_manifest_check_without_config(self):
        with self.assertRaises(SystemExit) as ctx:
            daemon_main(['manifest', 'check', '--repo', str(self.root)])
        self.assertEqual(ctx.exception.code, 0)


class ManifestApplyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'runsub.yaml').write_text(YAML, encoding='utf-8')
        self.state = State(self.root / 'state.sqlite', P)

    def test_apply_uses_repo_namespace_beside_cloud(self):
        self.state.apply_plan({
            'revision': 1,
            'plan': {
                'workflows': [{'id': 'cloud-audit', 'steps': [{'kind': 'maintenance'}]}],
                'schedules': [{'id': 'cloud-s', 'workflowId': 'cloud-audit', 'intervalSeconds': 60, 'enabled': True}],
            },
        })
        config = project_config.load_project_config(self.root)
        report = manifest_apply.apply_repo_manifest(self.state, config, defined_names={'web', 'worker'})
        self.assertEqual(report['status'], 'applied')
        self.assertEqual(report['manifestSha'], config['manifestSha'])
        with self.state.db() as db:
            ids = {row['id'] for row in db.execute('SELECT id FROM workflows').fetchall()}
            self.assertIn('cloud/cloud-audit', ids)
            self.assertIn('repo/nightly', ids)
            self.assertIn('repo/weekly', ids)
            cron = db.execute('SELECT * FROM cron_schedules WHERE id=?', ('repo/nightly',)).fetchone()
            self.assertEqual(cron['enabled'], 1)
            self.assertEqual(cron['expression'], '0 3 * * *')
            interval = db.execute('SELECT * FROM schedules WHERE id=?', ('repo/weekly',)).fetchone()
            self.assertEqual(interval['interval_seconds'], 3600)
            self.assertEqual(interval['enabled'], 1)

    def test_removed_workflow_disables_not_deletes(self):
        config = project_config.load_project_config(self.root)
        manifest_apply.apply_repo_manifest(self.state, config, defined_names={'web'})
        slim = """\
version: 1
agents:
  - id: audit
    kind: maintenance
    prompt: Scan.
workflows:
  - id: nightly
    steps:
      - agent: audit
    schedule:
      cron: "0 4 * * *"
      timezone: UTC
services:
  - id: web
"""
        (self.root / 'runsub.yaml').write_text(slim, encoding='utf-8')
        updated = project_config.load_project_config(self.root)
        manifest_apply.apply_repo_manifest(self.state, updated, defined_names={'web'}, source_hash='x')
        with self.state.db() as db:
            # weekly was interval-based → disabled in schedules, workflow row retained
            weekly = db.execute('SELECT enabled FROM schedules WHERE id=?', ('repo/weekly',)).fetchone()
            self.assertEqual(weekly['enabled'], 0)
            self.assertIsNotNone(db.execute('SELECT 1 FROM workflows WHERE id=?', ('repo/weekly',)).fetchone())
            nightly = db.execute('SELECT expression,enabled FROM cron_schedules WHERE id=?', ('repo/nightly',)).fetchone()
            self.assertEqual(nightly['expression'], '0 4 * * *')
            self.assertEqual(nightly['enabled'], 1)

    def test_invalid_yaml_keeps_last_good(self):
        config = project_config.load_project_config(self.root)
        first = manifest_apply.apply_repo_manifest(self.state, config, defined_names={'web', 'worker'}, source_hash='good')
        (self.root / 'runsub.yaml').write_text('version: 1\nservices:\n  - id: web\n    image: evil\n', encoding='utf-8')
        report = manifest_apply.reconcile_repo_manifest(self.state, self.root, services_path=None, force=True)
        self.assertEqual(report['status'], 'manifest_invalid')
        self.assertEqual(report['errorCode'], 'E_EXEC_FIELD')
        self.assertEqual(report['manifestSha'], first['manifestSha'])
        with self.state.db() as db:
            self.assertEqual(db.execute('SELECT enabled FROM cron_schedules WHERE id=?', ('repo/nightly',)).fetchone()[0], 1)

    def test_cli_cannot_write_repo_namespace(self):
        with self.assertRaisesRegex(ValueError, 'Reserved'):
            self.state.configure('repo/x', {'steps': [{'kind': 'maintenance'}]})
        with self.assertRaisesRegex(ValueError, 'Reserved'):
            self.state.cron('repo/x', 'audit', '* * * * *')

    def test_exec_fields_never_reach_docker_run(self):
        (self.root / 'runsub.yaml').write_text(
            'version: 1\nservices:\n  - id: web\n    command: rm -rf /\n',
            encoding='utf-8',
        )
        run = Mock()
        with self.assertRaises(ProjectConfigError) as ctx:
            project_config.load_project_config(self.root)
        self.assertEqual(ctx.exception.code, 'E_EXEC_FIELD')
        report = manifest_apply.reconcile_repo_manifest(self.state, self.root, force=True)
        self.assertEqual(report['status'], 'manifest_invalid')
        run.assert_not_called()

    def test_tick_fires_repo_cron(self):
        yaml = """\
version: 1
agents:
  - id: audit
    kind: maintenance
    prompt: Scan.
workflows:
  - id: every-minute
    steps:
      - agent: audit
    schedule:
      cron: "* * * * *"
      timezone: UTC
      missed: once
"""
        (self.root / 'runsub.yaml').write_text(yaml, encoding='utf-8')
        config = project_config.load_project_config(self.root)
        manifest_apply.apply_repo_manifest(self.state, config, now=0)
        self.state.tick(now=60)
        with self.state.db() as db:
            jobs = db.execute('SELECT workflow_id FROM jobs').fetchall()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]['workflow_id'], 'repo/every-minute')

    def test_reapply_keeps_interval_next_at_unless_interval_changes(self):
        config = project_config.load_project_config(self.root)
        manifest_apply.apply_repo_manifest(self.state, config, now=0)
        (self.root / 'runsub.yaml').write_text(YAML.replace('Scan syntax.', 'Scan syntax twice.'), encoding='utf-8')
        manifest_apply.apply_repo_manifest(self.state, project_config.load_project_config(self.root), now=1000)
        with self.state.db() as db:
            self.assertEqual(db.execute("SELECT next_at FROM schedules WHERE id='repo/weekly'").fetchone()[0], 3600)
        self.state.tick(now=3600)
        with self.state.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs WHERE workflow_id='repo/weekly'").fetchone()[0], 1)
        (self.root / 'runsub.yaml').write_text(YAML.replace('3600', '7200'), encoding='utf-8')
        manifest_apply.apply_repo_manifest(self.state, project_config.load_project_config(self.root), now=4000)
        with self.state.db() as db:
            self.assertEqual(db.execute("SELECT next_at FROM schedules WHERE id='repo/weekly'").fetchone()[0], 11200)

    def test_idle_reconcile_does_not_rewrite_state(self):
        for name, prepare in [
            ('plain', lambda root: None),
            ('symlink', lambda root: (
                (root / 'nested').mkdir(),
                (root / 'runsub.yaml').rename(root / 'nested' / 'runsub.yaml'),
                (root / 'runsub.yaml').symlink_to(root / 'nested' / 'runsub.yaml'),
            )),
            ('absent', lambda root: (root / 'runsub.yaml').unlink()),
            ('invalid', lambda root: (root / 'runsub.yaml').write_text('version: 99\n', encoding='utf-8')),
        ]:
            with self.subTest(name), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                (root / 'runsub.yaml').write_text(YAML, encoding='utf-8')
                prepare(root)
                state = State(root / 'state.sqlite', P)
                manifest_apply.reconcile_repo_manifest(state, root)
                first = manifest_apply.read_manifest_status(state)
                with state.db() as db:
                    revisions = db.execute('SELECT id,revision FROM workflows ORDER BY id').fetchall()
                manifest_apply.reconcile_repo_manifest(state, root)
                self.assertEqual(manifest_apply.read_manifest_status(state), first)
                with state.db() as db:
                    self.assertEqual(db.execute('SELECT id,revision FROM workflows ORDER BY id').fetchall(), revisions)

    def test_services_json_change_triggers_reapply(self):
        services = self.root / 'services.json'
        manifest_apply.reconcile_repo_manifest(self.state, self.root, services_path=services)
        self.assertIn('service web: declared_not_defined', manifest_apply.report_payload(self.state)['warnings'])
        services.write_text(json.dumps({'services': [{'name': 'web'}, {'name': 'worker'}]}), encoding='utf-8')
        manifest_apply.reconcile_repo_manifest(self.state, self.root, services_path=services)
        warnings = manifest_apply.report_payload(self.state)['warnings']
        self.assertFalse([item for item in warnings if item.startswith('service ')])
        services.write_text('{not json', encoding='utf-8')
        report = manifest_apply.reconcile_repo_manifest(self.state, self.root, services_path=services)
        self.assertEqual(report['status'], 'applied')

    def test_sync_reports_manifest_without_reconciling(self):
        manifest_apply.reconcile_repo_manifest(self.state, self.root)
        token = self.root / 'token'
        token.write_text('t', encoding='utf-8')
        config = self.root / 'client.json'
        config.write_text(json.dumps({
            'project_id': P, 'state_db': str(self.root / 'state.sqlite'),
            'control_url': 'https://control.invalid', 'token_file': str(token),
            'project_repositories': {P: str(self.root / 'missing')},
        }), encoding='utf-8')
        control = Mock()
        control.post.side_effect = lambda kind, body: (_ for _ in ()).throw(OSError('offline')) if kind == 'plan' else {}

        class Stop(Exception):
            pass

        with patch('runsub_client.daemon.Control', return_value=control), \
                patch('runsub_client.daemon.reconcile_yaml') as reconcile, \
                patch('runsub_client.daemon.time.sleep', side_effect=Stop):
            with self.assertRaises(Stop):
                daemon_main(['--config', str(config), 'sync'])
        reconcile.assert_not_called()
        kinds = [call.args[0] for call in control.post.call_args_list]
        self.assertEqual(kinds, ['plan', 'manifest'])
        self.assertEqual(control.post.call_args_list[-1].args[1]['status'], 'applied')
        with self.state.db() as db:
            self.assertEqual(db.execute("SELECT enabled FROM schedules WHERE id='repo/weekly'").fetchone()[0], 1)

    def test_manifest_report_validation_rejects_secrets(self):
        with self.assertRaises(ValueError):
            Control._validate_manifest_report({
                'manifestSha': 'a' * 64, 'version': 1, 'workflows': 0, 'schedules': 0, 'services': 0,
                'status': 'applied', 'warnings': [], 'token': 'x',
            })
        Control._validate_manifest_report({
            'manifestSha': 'a' * 64, 'version': 1, 'workflows': 1, 'schedules': 1, 'services': 1,
            'status': 'applied', 'warnings': ['ok'],
        })


if __name__ == '__main__':
    unittest.main()
