import unittest
from datetime import datetime,timezone
from runsub_client.cron import Cron, field

class CronTests(unittest.TestCase):
    def test_timezone_and_summer_time(self):
        cron=Cron('0 5 * * 1','Europe/London')
        self.assertTrue(cron.matches(datetime(2026,7,6,4,tzinfo=timezone.utc).timestamp()))
        self.assertTrue(cron.matches(datetime(2026,1,5,5,tzinfo=timezone.utc).timestamp()))
        self.assertFalse(cron.matches(datetime(2026,7,6,5,tzinfo=timezone.utc).timestamp()))
    def test_invalid_fields_rejected(self):
        for source in ['60 * * * *','* * * *','*/0 * * * *','* * 0 * *','* * * 13 *','1-0 * * * *']:
            with self.assertRaises(ValueError):Cron(source)
    def test_ranges_lists_steps_and_weekday_aliases(self):
        self.assertEqual(field('1,3,5',0,59),{1,3,5})
        self.assertEqual(field('10-12',0,59),{10,11,12})
        self.assertEqual(field('*/15',0,59),{0,15,30,45})
        cron=Cron('0 0 * * 0,7')
        sunday=datetime(2026,1,4,0,tzinfo=timezone.utc).timestamp()  # Sunday
        monday=datetime(2026,1,5,0,tzinfo=timezone.utc).timestamp()
        self.assertTrue(cron.matches(sunday))
        self.assertFalse(cron.matches(monday))
        both=Cron('0 12 15 * 1')  # DOM and DOW both set → OR semantics
        mid=datetime(2026,1,15,12,tzinfo=timezone.utc).timestamp()  # Thursday 15th
        mon=datetime(2026,1,12,12,tzinfo=timezone.utc).timestamp()  # Monday not 15th
        self.assertTrue(both.matches(mid))
        self.assertTrue(both.matches(mon))
