import tempfile
import unittest
from pathlib import Path
from runsub_client import envfile


class EnvfileTests(unittest.TestCase):
    def test_parse_skips_comments_and_export(self):
        entries = envfile.parse('# comment\nexport FOO=bar\nBAZ="hello"\nQUOTED=\'${FOO}\'\n')
        self.assertEqual(entries['FOO'], ('bar', False))
        self.assertEqual(entries['BAZ'], ('hello', False))
        self.assertEqual(entries['QUOTED'], ('${FOO}', True))

    def test_parse_rejects_invalid_lines(self):
        for text in ['=nope', '1BAD=x', 'BAD NAME=x']:
            with self.assertRaises(ValueError):
                envfile.parse(text)

    def test_parse_bare_key_as_empty_value(self):
        """Compose accepts a bare KEY (no '=') as an empty value."""
        self.assertEqual(envfile.parse('TOKEN\n'), {'TOKEN': ('', False)})

    def test_interpolate_defaults_required_and_escape(self):
        lookup = lambda name: {'A': 'one'}.get(name)
        self.assertEqual(envfile.interpolate('$$${A}', lookup), '$one')
        self.assertEqual(envfile.interpolate('${MISSING:-fallback}', lookup), 'fallback')
        self.assertEqual(envfile.interpolate('${A:-ignored}', lookup), 'one')
        with self.assertRaises(ValueError):
            envfile.interpolate('${MISSING:?needed}', lookup)
        self.assertEqual(envfile.interpolate('${MISSING}', lookup), '')

    def test_load_order_process_env_and_circular(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'first').write_text('A=1\nB=${A}-x\n')
            (root / 'second').write_text('A=2\nC=${B}\n')
            values = envfile.load(['first', 'second'], base=root, process_env={})
            self.assertEqual(values['A'], '2')
            self.assertEqual(values['B'], '2-x')
            self.assertEqual(values['C'], '2-x')
            process_wins = envfile.load(['first'], base=root, process_env={'A': 'proc'})
            self.assertEqual(process_wins['B'], 'proc-x')
            (root / 'cycle').write_text('X=${Y}\nY=${X}\n')
            with self.assertRaises(ValueError):
                envfile.load(['cycle'], base=root, process_env={})
            self.assertEqual(envfile.names(['first', 'second'], base=root), {'A', 'B', 'C'})
            literal = envfile.load([root / 'first'], process_env={})
            # Absolute path works without base.
            self.assertEqual(literal['A'], '1')


if __name__ == '__main__':
    unittest.main()
