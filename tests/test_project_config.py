"""Loader fixtures plus a check that the shipped runsub.example.yaml stays valid."""
import tempfile
import unittest
from pathlib import Path

from runsub_client import project_config
from runsub_client.project_config import ProjectConfigError

try:
    import yaml  # noqa: F401
except ImportError:
    yaml = None

MINIMAL = {
    'version': 1,
    'project': {'name': 'Fixture Site', 'slug': 'fixture-site', 'description': 'Test only'},
    'agents': [
        {
            'id': 'repo-audit',
            'kind': 'maintenance',
            'prompt': 'Scan for syntax issues.\nReport paths only.\n',
        },
        {
            'id': 'weekly-content',
            'kind': 'content',
            'prompt_file': 'runsub.d/weekly-content.md',
        },
    ],
    'workflows': [
        {
            'id': 'nightly-audit',
            'steps': [{'agent': 'repo-audit'}],
            'schedule': {'cron': '0 3 * * *', 'timezone': 'Europe/London', 'missed': 'once'},
        },
        {
            'id': 'monday-brief',
            'steps': [{'agent': 'weekly-content'}],
            'schedule': {'cron': '0 9 * * 1', 'timezone': 'Europe/London', 'missed': 'catch-up'},
        },
    ],
    'services': [
        {'id': 'web', 'role': 'http', 'description': 'Public website process'},
        {'id': 'worker', 'role': 'queue', 'description': 'Background job runner'},
    ],
}


@unittest.skipUnless(yaml, 'PyYAML not installed')
class ProjectConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'runsub.d').mkdir()
        (self.root / 'runsub.d' / 'weekly-content.md').write_text(
            '# Weekly\n\nDraft a short outline for the marketing site.\n',
            encoding='utf-8',
        )

    def write_yaml(self, data, name='runsub.yaml'):
        path = self.root / name
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding='utf-8')
        return path

    def test_loads_contract_shaped_config_and_resolves_prompt_file(self):
        self.write_yaml(MINIMAL)
        result = project_config.load_project_config(self.root)
        self.assertEqual(result['schema'], 'runsub-yaml-contract-v1')
        self.assertEqual(result['project']['slug'], 'fixture-site')
        agents = {item['id']: item for item in result['agents']}
        self.assertIn('Draft a short outline', agents['weekly-content']['prompt'])
        self.assertEqual(agents['weekly-content']['prompt_file'], 'runsub.d/weekly-content.md')
        nightly = next(item for item in result['workflows'] if item['id'] == 'nightly-audit')
        self.assertEqual(nightly['steps'], [{'agent': 'repo-audit'}])
        self.assertEqual(nightly['schedule']['missed'], 'once')
        monday = next(item for item in result['workflows'] if item['id'] == 'monday-brief')
        self.assertEqual(monday['schedule']['missed'], 'catch-up')
        self.assertEqual([item['id'] for item in result['services']], ['web', 'worker'])
        self.assertEqual(result['blockers'], 0)

    def test_parse_without_file_io_matches_contract_keys(self):
        result = project_config.parse_project_config(MINIMAL, self.root)
        self.assertTrue({'version', 'project', 'agents', 'workflows', 'services', 'findings'} <= set(result))
        self.assertTrue(all('image' not in service for service in result['services']))

    def test_unknown_top_level_key_is_warning_not_failure(self):
        data = {**MINIMAL, 'future_extension': {'ok': True}}
        result = project_config.parse_project_config(data, self.root)
        self.assertEqual(result['blockers'], 0)
        self.assertTrue(any(item['path'] == 'future_extension' for item in result['findings']))

    def test_prompt_file_outside_runsub_d_rejected(self):
        (self.root / 'secret.md').write_text('nope', encoding='utf-8')
        data = {
            'version': 1,
            'agents': [{'id': 'x', 'kind': 'content', 'prompt_file': 'secret.md'}],
        }
        with self.assertRaises(ProjectConfigError):
            project_config.parse_project_config(data, self.root)

    def test_service_runtime_fields_rejected(self):
        data = {
            'version': 1,
            'services': [{'id': 'web', 'role': 'http', 'image': 'x@sha256:' + 'a' * 64}],
        }
        with self.assertRaises(ProjectConfigError) as ctx:
            project_config.parse_project_config(data, self.root)
        self.assertIn('host runtime', str(ctx.exception))

    def test_symlinked_config_outside_root_rejected(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        target = Path(outside.name) / 'runsub.yaml'
        target.write_text(yaml.safe_dump(MINIMAL), encoding='utf-8')
        (self.root / 'runsub.yaml').symlink_to(target)
        with self.assertRaisesRegex(ProjectConfigError, 'escapes repository root'):
            project_config.load_project_config(self.root)

    def test_symlinked_prompt_dir_outside_root_rejected(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        (Path(outside.name) / 'leak.md').write_text('OUTSIDE_SENTINEL\n', encoding='utf-8')
        repo = self.root / 'repo'
        repo.mkdir()
        (repo / 'runsub.d').symlink_to(outside.name)
        data = {'version': 1, 'agents': [{'id': 'x', 'kind': 'content', 'prompt_file': 'runsub.d/leak.md'}]}
        with self.assertRaisesRegex(ProjectConfigError, 'must stay under'):
            project_config.parse_project_config(data, repo)

    def test_shipped_example_matches_contract(self):
        repo = Path(__file__).resolve().parents[1]
        data = project_config.load_yaml_mapping(repo / 'runsub.example.yaml')
        result = project_config.parse_project_config(data, repo)
        self.assertEqual(result['blockers'], 0)
        self.assertEqual(result['findings'], [])
        self.assertEqual([item['id'] for item in result['services']], ['web', 'worker', 'crawler'])
        for workflow in result['workflows']:
            project_config.local_workflow_definition(result, workflow['id'])

    def test_example_yaml_filename_not_loaded_as_config(self):
        self.write_yaml(MINIMAL, 'runsub.example.yaml')
        with self.assertRaises(ProjectConfigError):
            project_config.load_project_config(self.root, path=self.root / 'runsub.example.yaml')
        self.assertIsNone(project_config.find_config_path(self.root))

    def test_local_workflow_maps_agent_kinds(self):
        result = project_config.parse_project_config(MINIMAL, self.root)
        audit = project_config.local_workflow_definition(result, 'nightly-audit')
        self.assertEqual(audit, {'steps': [{'kind': 'maintenance'}]})
        brief = project_config.local_workflow_definition(result, 'monday-brief')
        self.assertEqual(brief['steps'][0]['kind'], 'content')
        self.assertIn('Draft a short outline', brief['steps'][0]['topic'])

    def test_findings_never_include_env_values(self):
        (self.root / 'host-secrets.env').write_text('TOKEN=SECRET_SENTINEL\n', encoding='utf-8')
        data = {**MINIMAL, 'env_files': ['host-secrets.env'], 'extra': 'SECRET_SENTINEL'}
        result = project_config.parse_project_config(data, self.root)
        blob = repr(result)
        self.assertNotIn('SECRET_SENTINEL', blob)
        # env_files is not a contract top-level key — warned and ignored.
        self.assertTrue(any(item['path'] == 'env_files' for item in result['findings']))


class ComposeImportTests(unittest.TestCase):
    def test_digest_helper_and_gap_report_redacts_env(self):
        from runsub_client import compose_import

        digest = 'sha256:' + 'd' * 64
        pinned, err = compose_import.apply_digest('ghcr.io/o/app:1.2', {'ghcr.io/o/app:1.2': digest})
        self.assertIsNone(err)
        self.assertEqual(pinned, 'ghcr.io/o/app@' + digest)
        report = compose_import.gap_report(
            {
                'services': {
                    'web': {
                        'image': 'ghcr.io/o/app:1.2',
                        'environment': {'TOKEN': 'SECRET_SENTINEL'},
                    },
                    'odd': {'image': 'x:1', 'volumes': ['/var/run/docker.sock:/var/run/docker.sock']},
                }
            },
            {'ghcr.io/o/app:1.2': digest},
        )
        self.assertFalse(report['discovery'])
        self.assertNotIn('SECRET_SENTINEL', repr(report))
        self.assertTrue(any('Docker socket' in item['message'] for item in report['findings']))
        self.assertGreaterEqual(report['blockers'], 1)


if __name__ == '__main__':
    unittest.main()
