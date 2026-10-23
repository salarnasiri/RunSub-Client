import json
import tempfile
import unittest
from pathlib import Path

try:
    import yaml  # noqa: F401
    HAS_YAML = True
except ImportError:
    HAS_YAML = False

from runsub_client.compose_bootstrap import init_from_compose


COMPOSE = """
services:
  web:
    image: nginx:1.27@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
  worker:
    image: python:3.12-alpine
    environment:
      TOPIC: hello
"""


@unittest.skipUnless(HAS_YAML, 'PyYAML optional dev dependency not installed')
class ComposeBootstrapTests(unittest.TestCase):
    def test_draft_without_out_is_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'compose.yml'
            path.write_text(COMPOSE, encoding='utf-8')
            digests = Path(tmp) / 'digests.json'
            digests.write_text(json.dumps({'python:3.12-alpine': 'sha256:' + 'b' * 64}), encoding='utf-8')
            result = init_from_compose(path, digests_path=digests)
        self.assertIn('version: 1', result['runsub_yaml'])
        self.assertEqual({s['name'] for s in result['services_json']['services']}, {'web', 'worker'})
        worker = next(s for s in result['services_json']['services'] if s['name'] == 'worker')
        self.assertIn('@sha256:', worker['image'])

    def test_writes_drafts_with_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            compose = Path(tmp) / 'compose.yml'
            compose.write_text(COMPOSE, encoding='utf-8')
            out = Path(tmp) / 'drafts'
            init_from_compose(compose, out_dir=out)
            self.assertTrue((out / 'runsub.yaml').is_file())
            self.assertTrue((out / 'services.json').is_file())
            gap = json.loads((out / 'compose-gap.json').read_text())
            self.assertIn('findings', gap)


if __name__ == '__main__':
    unittest.main()
