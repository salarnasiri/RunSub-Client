import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from runsub_client import agent


class AgentTests(unittest.TestCase):
    def test_audit_parses_and_reports_findings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'ok.py').write_text('x = 1\n')
            (root / 'bad.py').write_text('def (\n')
            (root / 'ok.json').write_text('{"a":1}')
            (root / 'bad.json').write_text('{')
            (root / 'skip.txt').write_text('ignored')
            nested = root / 'node_modules'
            nested.mkdir()
            (nested / 'ignore.py').write_text('syntax error ((')
            result = agent.audit(root)
            self.assertGreaterEqual(result['checks'], 3)
            kinds = {item['issue'] for item in result['findings']}
            self.assertIn('SyntaxError', kinds)
            self.assertFalse(result['truncated'])
            files = {item['file'] for item in result['findings']}
            self.assertNotIn(str(Path('node_modules') / 'ignore.py'), files)

    def test_audit_truncates_at_check_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for index in range(510):
                (root / ('f%d.py' % index)).write_text('x=%d\n' % index)
            result = agent.audit(root)
            self.assertEqual(result['checks'], 500)
            self.assertTrue(result['truncated'])

    def test_main_content_brief_and_unknown_operation(self):
        with patch.dict('os.environ', {'RUNSUB_OPERATION': 'content_brief'}), \
                patch('builtins.input', return_value=json.dumps({'topic': 'Soil'})), \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            agent.main()
            payload = json.loads(out.getvalue())
        self.assertEqual(payload['topic'], 'Soil')
        self.assertEqual(payload['checks'], 1)
        self.assertIn('outline', payload)
        with patch.dict('os.environ', {'RUNSUB_OPERATION': 'unknown'}):
            with self.assertRaises(SystemExit) as raised:
                agent.main()
            self.assertEqual(raised.exception.code, 2)


if __name__ == '__main__':
    unittest.main()
