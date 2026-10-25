"""Unit tests for project-scoped Compose bind rewrite (fail-closed)."""
import json
import tempfile
import unittest
from pathlib import Path

from runsub_client.bind_rewrite import (
    BindRewriteError,
    load_bind_map,
    normalize_bind_map,
    rewrite_bind_source,
    lookup_bind_remap,
)


class BindRewriteTests(unittest.TestCase):
    def test_in_tree_bind_passes_through(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            nested = root / 'data' / 'cfg'
            nested.parent.mkdir()
            nested.write_text('x', encoding='utf-8')
            src, reason = rewrite_bind_source(str(nested), root)
            self.assertIsNone(reason)
            self.assertEqual(src, str(nested.resolve()))

    def test_relative_in_tree_bind(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / 'keys').mkdir()
            src, reason = rewrite_bind_source('./keys', root)
            self.assertIsNone(reason)
            self.assertTrue(Path(src).is_relative_to(root))

    def test_outside_unmapped_is_blocker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / 'proj'
            root.mkdir()
            outside = Path(tmp).resolve() / 'home' / '.ssh'
            outside.mkdir(parents=True)
            src, reason = rewrite_bind_source(str(outside), root)
            self.assertIsNone(src)
            self.assertEqual(reason, 'unmapped')

    def test_outside_mapped_rewrites_under_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / 'proj'
            root.mkdir()
            (root / 'secrets' / 'ssh').mkdir(parents=True)
            outside = Path(tmp).resolve() / 'home' / '.ssh'
            outside.mkdir(parents=True)
            bind_map = {str(outside): 'secrets/ssh'}
            src, reason = rewrite_bind_source(str(outside), root, bind_map)
            self.assertIsNone(reason)
            self.assertEqual(src, str((root / 'secrets' / 'ssh').resolve()))
            self.assertTrue(Path(src).is_relative_to(root))

    def test_docker_config_file_remap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / 'proj'
            root.mkdir()
            dest = root / 'secrets' / 'docker-config.json'
            dest.parent.mkdir(parents=True)
            dest.write_text('{}', encoding='utf-8')
            outside = Path(tmp).resolve() / 'home' / '.docker' / 'config.json'
            outside.parent.mkdir(parents=True)
            outside.write_text('{}', encoding='utf-8')
            src, reason = rewrite_bind_source(
                str(outside),
                root,
                {str(outside): 'secrets/docker-config.json'},
            )
            self.assertIsNone(reason)
            self.assertEqual(src, str(dest.resolve()))

    def test_normalize_rejects_escape_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / 'proj'
            root.mkdir()
            with self.assertRaises(BindRewriteError):
                normalize_bind_map({'/tmp/host-keys': '../escape'}, root)

    def test_load_bind_map_requires_object(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'binds.json'
            path.write_text(json.dumps(['not', 'an', 'object']), encoding='utf-8')
            with self.assertRaises(BindRewriteError):
                load_bind_map(path)

    def test_empty_map_never_emits_outside_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / 'proj'
            root.mkdir()
            outside = '/var/lib/elsewhere/data'
            src, reason = rewrite_bind_source(outside, root, {})
            self.assertIsNone(src)
            self.assertEqual(reason, 'unmapped')

    def test_unknown_tilde_user_in_map_key_is_bind_rewrite_error(self):
        """P2: ~missing_user must not raise uncaught RuntimeError."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / 'proj'
            root.mkdir()
            missing = '~__runsub_judge_missing_user__/keys'
            with self.assertRaises(BindRewriteError) as ctx:
                normalize_bind_map({missing: 'secrets/ssh'}, root)
            self.assertIn('home directory', str(ctx.exception).lower())

    def test_unknown_tilde_user_in_map_target_is_bind_rewrite_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / 'proj'
            root.mkdir()
            outside = Path(tmp).resolve() / 'host-keys'
            outside.mkdir()
            missing = '~__runsub_judge_missing_user__/dest'
            with self.assertRaises(BindRewriteError) as ctx:
                normalize_bind_map({str(outside): missing}, root)
            self.assertIn('home directory', str(ctx.exception).lower())

    def test_normalize_keeps_docker_sock_logical_path_through_symlink(self):
        """P1: map value state/docker.sock→engine.sock must stay logical (pre-resolve)."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / 'proj'
            root.mkdir()
            state = root / 'state'
            state.mkdir()
            engine = state / 'engine.sock'
            engine.write_text('', encoding='utf-8')
            dock = state / 'docker.sock'
            dock.symlink_to(engine)
            outside = Path(tmp).resolve() / 'host' / 'x.sock'
            outside.parent.mkdir(parents=True)
            outside.write_text('', encoding='utf-8')
            normalized = normalize_bind_map({str(outside): 'state/docker.sock'}, root)
            values = set(normalized.values())
            self.assertIn(str(dock), values)
            self.assertNotIn(str(engine), values)
            remapped = lookup_bind_remap(str(outside), root, normalized)
            self.assertEqual(remapped, str(dock))
            src, reason = rewrite_bind_source(str(outside), root, normalized)
            self.assertIsNone(reason)
            self.assertEqual(src, str(dock))
            self.assertTrue(src.endswith('docker.sock'))


if __name__ == '__main__':
    unittest.main()
