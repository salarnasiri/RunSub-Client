import unittest
from datetime import datetime,timezone
from runsub_client.cron import Cron

class CronTests(unittest.TestCase):
    def test_timezone_and_summer_time(self):
        cron=Cron('0 5 * * 1','Europe/London')
        self.assertTrue(cron.matches(datetime(2026,7,6,4,tzinfo=timezone.utc).timestamp()))
        self.assertTrue(cron.matches(datetime(2026,1,5,5,tzinfo=timezone.utc).timestamp()))
        self.assertFalse(cron.matches(datetime(2026,7,6,5,tzinfo=timezone.utc).timestamp()))
    def test_invalid_fields_rejected(self):
        for source in ['60 * * * *','* * * *','*/0 * * * *']:
            with self.assertRaises(ValueError):Cron(source)
