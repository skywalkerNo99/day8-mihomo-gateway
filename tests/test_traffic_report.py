import sqlite3
import tempfile
import unittest
from pathlib import Path

from day8_gateway.traffic import Ledger
from day8_gateway.traffic_report import report


class TrafficReportTests(unittest.TestCase):
    def test_hour_boundaries_and_domain_ranking_across_sources(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'ledger'
            ledger = Ledger(path)
            now = 100 * 3600 + 30
            for hour, value in [(75, 99), (76, 3), (99, 4), (100, 5), (101, 99)]:
                ledger.record(hour * 3600, 'transport', '', '', '', value, 1)
            for destination, route, source, down in [
                ('large.test', 'Day8-native', 'one', 6),
                ('large.test', 'Residual-egress', 'two', 5),
                ('small.test', 'Day8-native', 'one', 10),
                ('(upstream)', 'Day8-native', 'one', 300),
                ('192.0.2.1', 'Residual-egress', 'one', 20),
            ]:
                ledger.record(99 * 3600, route, source, '', destination, 0, down)
            ledger.flush(now)
            try:
                data = report(path, now)
            finally:
                ledger.close()
            self.assertEqual((data['start'], data['end']), (76 * 3600, 100 * 3600))
            self.assertEqual(len(data['hours']), 24)
            self.assertEqual([row['counts'] for row in data['hours'] if row['counts']],
                             [{'upload': 3, 'download': 1}, {'upload': 4, 'download': 1}])
            self.assertEqual(data['current'], {'upload': 5, 'download': 1})
            self.assertEqual([(d['name'], d['download']) for d in data['domains']],
                             [('large.test', 11), ('small.test', 10)])
            self.assertEqual([r['download'] for r in data['routes']], [25, 16])

    def test_missing_ledger_is_not_created(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'absent'
            with self.assertRaises(sqlite3.OperationalError):
                report(path, 0)
            self.assertFalse(path.exists())
