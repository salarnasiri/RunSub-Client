"""Y1 conformance: walk tests/fixtures/runsub-yaml against the Python loader."""
import json
import unittest
from pathlib import Path

from runsub_client import project_config

FIXTURES = Path(__file__).resolve().parent / 'fixtures' / 'runsub-yaml'


class RunsubYamlFixtureTests(unittest.TestCase):
    def test_valid_corpus_size_and_sha(self):
        cases = sorted(path for path in (FIXTURES / 'valid').iterdir() if path.is_dir())
        self.assertGreaterEqual(len(cases), 15)
        for case in cases:
            with self.subTest(case=case.name):
                result = project_config.load_project_config(case)
                expected = json.loads((case / 'expected.json').read_text(encoding='utf-8'))
                self.assertEqual(result['manifestSha'], expected['manifestSha'])
                for key in ('version', 'project', 'agents', 'workflows', 'services', 'findings'):
                    self.assertEqual(result[key], expected[key])

    def test_invalid_corpus_size_and_codes(self):
        cases = sorted(path for path in (FIXTURES / 'invalid').iterdir() if path.is_dir())
        self.assertGreaterEqual(len(cases), 21)
        for case in cases:
            with self.subTest(case=case.name):
                code = (case / 'error.txt').read_text(encoding='utf-8').strip()
                with self.assertRaises(project_config.ProjectConfigError) as ctx:
                    project_config.load_project_config(case)
                self.assertEqual(ctx.exception.code, code)


if __name__ == '__main__':
    unittest.main()
