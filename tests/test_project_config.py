"""Loader unit tests (fixtures corpus lives under tests/fixtures/runsub-yaml/)."""
import tempfile
import unittest
from pathlib import Path

from runsub_client import project_config, yaml_profile
from runsub_client.project_config import ProjectConfigError

MINIMAL_YAML = """\
version: 1
project:
  name: Fixture Site
  slug: fixture-site
  description: Test only
agents:
  - id: repo-audit
    kind: maintenance
    prompt: |
      Scan for syntax issues.
      Report paths only.
  - id: weekly-content
    kind: content
    prompt_file: runsub.d/weekly-content.md
workflows:
  - id: nightly-audit
    steps:
      - agent: repo-audit
    schedule:
      cron: "0 3 * * *"
      timezone: Europe/London
      missed: once
  - id: monday-brief
    steps:
      - agent: weekly-content
    schedule:
      cron: "0 9 * * 1"
      timezone: Europe/London
      missed: catch-up
services:
  - id: web
    role: http
    description: Public website process
  - id: worker
    role: queue
    description: Background job runner
"""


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

    def write_yaml(self, text=MINIMAL_YAML, name='runsub.yaml'):
        path = self.root / name
        path.write_text(text, encoding='utf-8')
        return path

    def test_loads_contract_shaped_config_and_resolves_prompt_file(self):
        self.write_yaml()
        result = project_config.load_project_config(self.root)
        self.assertEqual(result['schema'], 'runsub-yaml-contract-v1')
        self.assertEqual(result['project']['slug'], 'fixture-site')
        self.assertIn('manifestSha', result)
        agents = {item['id']: item for item in result['agents']}
        self.assertIn('Draft a short outline', agents['weekly-content']['prompt'])
        nightly = next(item for item in result['workflows'] if item['id'] == 'nightly-audit')
        self.assertEqual(nightly['schedule']['missed'], 'once')
        monday = next(item for item in result['workflows'] if item['id'] == 'monday-brief')
        self.assertEqual(monday['schedule']['missed'], 'all')  # catch-up → all
        self.assertEqual(result['blockers'], 0)
        self.assertTrue(any('display-only' in item['message'] for item in result['findings']))

    def test_parse_dict_matches_contract_keys(self):
        data = yaml_profile.parse(MINIMAL_YAML)
        result = project_config.parse_project_config(data, self.root)
        self.assertTrue({'version', 'project', 'agents', 'workflows', 'services', 'findings', 'manifestSha'} <= set(result))

    def test_unknown_top_level_key_is_warning_not_failure(self):
        data = yaml_profile.parse(MINIMAL_YAML)
        data['future_extension'] = {'ok': True}
        result = project_config.parse_project_config(data, self.root)
        self.assertEqual(result['blockers'], 0)
        self.assertTrue(any(item['path'] == 'future_extension' for item in result['findings']))

    def test_prompt_file_outside_runsub_d_rejected(self):
        (self.root / 'secret.md').write_text('nope', encoding='utf-8')
        data = {'version': 1, 'agents': [{'id': 'x', 'kind': 'content', 'prompt_file': 'secret.md'}]}
        with self.assertRaises(ProjectConfigError) as ctx:
            project_config.parse_project_config(data, self.root)
        self.assertEqual(ctx.exception.code, 'E_PROMPT_PATH')

    def test_service_runtime_fields_rejected(self):
        data = {'version': 1, 'services': [{'id': 'web', 'role': 'http', 'image': 'x@sha256:' + 'a' * 64}]}
        with self.assertRaises(ProjectConfigError) as ctx:
            project_config.parse_project_config(data, self.root)
        self.assertEqual(ctx.exception.code, 'E_EXEC_FIELD')
        self.assertIn('services.json', str(ctx.exception))

    def test_prompt_size_errors_without_truncation(self):
        data = {'version': 1, 'agents': [{'id': 'big', 'kind': 'content', 'prompt': 'x' * 2001}]}
        with self.assertRaises(ProjectConfigError) as ctx:
            project_config.parse_project_config(data, self.root)
        self.assertEqual(ctx.exception.code, 'E_PROMPT_SIZE')

    def test_symlinked_config_outside_root_rejected(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        target = Path(outside.name) / 'runsub.yaml'
        target.write_text(MINIMAL_YAML, encoding='utf-8')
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
        example = repo / 'runsub.example.yaml'
        if not example.is_file():
            self.skipTest('no runsub.example.yaml shipped in this tree')
        data = project_config.load_yaml_mapping(example)
        result = project_config.parse_project_config(data, repo)
        self.assertEqual(result['blockers'], 0)
        self.assertEqual([item['id'] for item in result['services']], ['web', 'worker', 'crawler'])
        self.assertTrue(any('display-only' in item['message'] for item in result['findings']))
        for workflow in result['workflows']:
            project_config.local_workflow_definition(result, workflow['id'])

    def test_example_yaml_filename_not_loaded_as_config(self):
        self.write_yaml(name='runsub.example.yaml')
        with self.assertRaises(ProjectConfigError) as ctx:
            project_config.load_project_config(self.root, path=self.root / 'runsub.example.yaml')
        self.assertEqual(ctx.exception.code, 'E_PATH')
        self.assertIsNone(project_config.find_config_path(self.root))

    def test_local_workflow_maps_agent_kinds(self):
        data = yaml_profile.parse(MINIMAL_YAML)
        result = project_config.parse_project_config(data, self.root)
        audit = project_config.local_workflow_definition(result, 'nightly-audit')
        self.assertEqual(audit, {'steps': [{'kind': 'maintenance'}]})
        brief = project_config.local_workflow_definition(result, 'monday-brief')
        self.assertEqual(brief['steps'][0]['kind'], 'content')

    def test_findings_never_include_env_values(self):
        (self.root / 'host-secrets.env').write_text('TOKEN=SECRET_SENTINEL\n', encoding='utf-8')
        data = yaml_profile.parse(MINIMAL_YAML)
        data['notes'] = 'contains SECRET_SENTINEL only as a sentinel string in an unknown key'
        result = project_config.parse_project_config(data, self.root)
        # Unknown keys are warned; their values must not be copied into the manifest.
        self.assertNotIn('SECRET_SENTINEL', project_config.canonical_manifest({
            'agents': result['agents'], 'findings': result['findings'], 'project': result['project'],
            'services': result['services'], 'version': result['version'], 'workflows': result['workflows'],
        }))
        self.assertTrue(any(item['path'] == 'notes' for item in result['findings']))

    def test_env_files_key_is_exec_field_error(self):
        data = {'version': 1, 'env_files': ['.env']}
        with self.assertRaises(ProjectConfigError) as ctx:
            project_config.parse_project_config(data, self.root)
        self.assertEqual(ctx.exception.code, 'E_EXEC_FIELD')

    def test_manifest_sha_stable(self):
        data = yaml_profile.parse(MINIMAL_YAML)
        a = project_config.parse_project_config(data, self.root)
        b = project_config.parse_project_config(data, self.root)
        self.assertEqual(a['manifestSha'], b['manifestSha'])
        self.assertEqual(len(a['manifestSha']), 64)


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
                    'web': {'image': 'ghcr.io/o/app:1.2', 'environment': {'TOKEN': 'SECRET_SENTINEL'}},
                    'odd': {'image': 'x:1', 'volumes': ['/var/run/docker.sock:/var/run/docker.sock']},
                }
            },
            {'ghcr.io/o/app:1.2': digest},
        )
        self.assertFalse(report['discovery'])
        self.assertNotIn('SECRET_SENTINEL', repr(report))
        self.assertTrue(any('Docker socket' in item['message'] for item in report['findings']))


class YamlProfileTests(unittest.TestCase):
    def test_rejects_anchors_and_allows_cron_stars(self):
        with self.assertRaises(yaml_profile.YamlProfileError) as ctx:
            yaml_profile.parse('a: &id 1\nb: *id\n')
        self.assertEqual(ctx.exception.code, 'E_YAML_ANCHOR')
        data = yaml_profile.parse('cron: "0 3 * * *"\n')
        self.assertEqual(data['cron'], '0 3 * * *')


if __name__ == '__main__':
    unittest.main()
