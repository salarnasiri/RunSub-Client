import tempfile
import unittest
from pathlib import Path
from runsub_client.state import State

P = '11111111-1111-4111-8111-111111111111'


class StateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = State(Path(self.temp.name) / 'state.sqlite', P)
        self.state.configure('audit', {'steps': [{'kind': 'maintenance'}]})

    def test_cron_missed_skip_once_all(self):
        # Fixed window: matches every minute at :00 of hour 0 UTC for simplicity use * * * * *
        self.state.cron('catchup', 'audit', '* * * * *', timezone='UTC', missed='all', concurrency='allow', now=0)
        self.state.tick(now=180)  # three minutes later → up to 3 candidates (60,120,180)
        with self.state.db() as db:
            all_count = db.execute('select count(*) from jobs').fetchone()[0]
        self.assertGreaterEqual(all_count, 2)

        once = State(Path(self.temp.name) / 'once.sqlite', P)
        once.configure('audit', {'steps': [{'kind': 'maintenance'}]})
        once.cron('catchup', 'audit', '* * * * *', timezone='UTC', missed='once', concurrency='allow', now=0)
        once.tick(now=180)
        with once.db() as db:
            self.assertEqual(db.execute('select count(*) from jobs').fetchone()[0], 1)

        skip = State(Path(self.temp.name) / 'skip.sqlite', P)
        skip.configure('audit', {'steps': [{'kind': 'maintenance'}]})
        skip.cron('catchup', 'audit', '* * * * *', timezone='UTC', missed='skip', concurrency='allow', now=0)
        skip.tick(now=180)
        with skip.db() as db:
            # Only the current minute (180) may enqueue under skip.
            self.assertEqual(db.execute('select count(*) from jobs').fetchone()[0], 1)

    def test_cron_forbid_concurrency_and_invalid_policy(self):
        self.state.cron('solo', 'audit', '* * * * *', missed='all', concurrency='forbid', now=0)
        self.state.tick(now=60)
        with self.state.db() as db:
            first = db.execute('select count(*) from jobs').fetchone()[0]
        self.assertEqual(first, 1)
        self.state.tick(now=120)
        with self.state.db() as db:
            # Queued job still present → forbid blocks further enqueue.
            self.assertEqual(db.execute('select count(*) from jobs').fetchone()[0], 1)
        with self.assertRaises(ValueError):
            self.state.cron('bad', 'audit', '* * * * *', missed='maybe')
        with self.assertRaises(ValueError):
            self.state.cron('bad', 'audit', '* * * * *', concurrency='race')

    def test_schedule_interval_and_enqueue_unknown(self):
        with self.assertRaises(ValueError):
            self.state.schedule('s', 'audit', 30)
        with self.assertRaises(ValueError):
            self.state.enqueue('missing')
        identity = self.state.enqueue('audit')
        self.assertTrue(identity)
        with self.assertRaises(ValueError):
            self.state.configure('cloud/reserved', {'steps': [{'kind': 'maintenance'}]})
        with self.assertRaises(ValueError):
            self.state.configure('repo/reserved', {'steps': [{'kind': 'maintenance'}]})

    def test_apply_plan_reject_paths_and_service_controls(self):
        with self.assertRaises(ValueError):
            self.state.apply_plan({'revision': -1, 'plan': {'workflows': [], 'schedules': []}})
        with self.assertRaises(ValueError):
            self.state.apply_plan({'revision': 1, 'projectId': '44444444-4444-4444-8444-444444444444',
                                 'plan': {'workflows': [], 'schedules': []}})
        with self.assertRaises(ValueError):
            self.state.apply_plan({'revision': 1, 'plan': {'workflows': [], 'schedules': [], 'extra': True}})
        with self.assertRaises(ValueError):
            self.state.apply_plan({'revision': 1, 'plan': {
                'workflows': [{'id': 'w', 'steps': [{'kind': 'maintenance'}]}],
                'schedules': [{'id': 's', 'workflowId': 'w', 'intervalSeconds': 10, 'enabled': True}],
            }})
        ok = {
            'revision': 1,
            'plan': {
                'workflows': [{'id': 'w', 'steps': [{'kind': 'maintenance'}]}],
                'schedules': [{'id': 's', 'workflowId': 'w', 'intervalSeconds': 60, 'enabled': True}],
                'services': [{'name': 'worker', 'enabled': False}],
            },
        }
        self.assertTrue(self.state.apply_plan(ok))
        with self.state.db() as db:
            self.assertEqual(db.execute('select enabled from service_overrides where name=?', ('worker',)).fetchone()[0], 0)
        with self.assertRaises(ValueError):
            self.state.apply_plan({'revision': 2, 'plan': {
                'workflows': [], 'schedules': [], 'services': [{'name': 'Bad', 'enabled': True}],
            }})

    def test_apply_override_plan_repo_schedules(self):
        from runsub_client.manifest_apply import REPO_PREFIX
        encoded = State.workflow({'steps': [{'kind': 'maintenance'}]})
        with self.state.db() as db:
            db.execute('INSERT INTO workflows VALUES(?,?,1)', (REPO_PREFIX + 'nightly', encoded))
            db.execute(
                'INSERT INTO cron_schedules VALUES(?,?,?,?,?,?,1,?)',
                (REPO_PREFIX + 'nightly', REPO_PREFIX + 'nightly', '0 3 * * *', 'UTC', 'once', 0, 'forbid'),
            )
        override = {
            'revision': 3,
            'plan': {
                'manifestSha': 'a' * 64,
                'overrides': {
                    'schedules': [{'id': 'nightly', 'enabled': False}],
                    'services': [{'name': 'web', 'enabled': False}],
                },
            },
        }
        self.assertTrue(self.state.apply_plan(override))
        with self.state.db() as db:
            self.assertEqual(db.execute('SELECT enabled FROM cron_schedules WHERE id=?', (REPO_PREFIX + 'nightly',)).fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT enabled FROM service_overrides WHERE name=?', ('web',)).fetchone()[0], 0)

    def test_workflow_validation_edges(self):
        with self.assertRaises(ValueError):
            State.workflow({'steps': [], 'extra': 1})
        with self.assertRaises(ValueError):
            State.workflow({'steps': []})
        with self.assertRaises(ValueError):
            State.workflow({'steps': [{'kind': 'content'}]})
        with self.assertRaises(ValueError):
            State.workflow({'steps': [{'kind': 'maintenance', 'topic': 'nope'}]})

    def test_checkpoint_finish_and_sqlite_mode(self):
        job_id = self.state.enqueue('audit')
        self.state.next_job()
        self.state.checkpoint(job_id, 1)
        self.state.finish(job_id, 'passed', {'checks': 2, 'secret': 'drop'})
        result = self.state.result(job_id)
        self.assertEqual(result['metrics'], {'checks': 2})
        self.assertEqual(result['outcome'], 'passed')
        mode = Path(self.state.path).stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)


if __name__ == '__main__':
    unittest.main()
