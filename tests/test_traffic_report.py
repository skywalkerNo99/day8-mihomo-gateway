import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from day8_gateway.traffic import Ledger
from day8_gateway.traffic_report import query, report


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

    def test_query_presets_filters_locked_multi_hour_bucket_and_drilldown(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'ledger.sqlite3'
            ledger = Ledger(path)
            now = 500 * 3600 + 120
            try:
                # Populate a 7d span (168h => 6h buckets) and current hour
                for offset in range(1, 10):
                    h = (500 - offset) * 3600
                    ledger.record(h, 'transport', '', '', '', offset * 10, offset * 2)
                ledger.record(500 * 3600, 'transport', '', '', '', 77, 11)

                # Multiple sampled targets across routes, sources, domains and IPs
                ledger.record(498 * 3600, 'Residual-egress', 'mac-tun', '', 'api.openai.com', 50, 10)
                ledger.record(497 * 3600, 'Residual-egress', 'mac-tun', '', 'api.openai.com', 30, 5)
                ledger.record(498 * 3600, 'Day8-native', '192.0.2.10', '', 'cdn.example.org', 20, 100)
                ledger.record(498 * 3600, 'Day8-native', 'mac-tun', '', '198.51.100.7', 40, 20)
                ledger.flush(now)

                # 24h without filter returns transport totals + rolling bounds
                res24 = query(path, {'preset': '24h', 'includeCurrent': False}, now)
                self.assertEqual(res24['totalsSource'], 'transport')
                self.assertEqual(res24['summary']['upload'], sum(range(1, 10)) * 10)
                self.assertIsNotNone(res24['rolling'])

                # includeCurrent=True pulls current hour into 1h preset
                res1 = query(path, {'preset': '1h', 'includeCurrent': True}, now)
                self.assertEqual(res1['summary']['upload'], 77)

                # Wildcard, CIDR, route, source, targetKind and sorting
                res_cidr = query(path, {'preset': '24h', 'query': '198.51.100.0/24', 'targetKind': 'ip'}, now)
                self.assertEqual([t['name'] for t in res_cidr['targets']], ['198.51.100.7'])
                self.assertEqual(res_cidr['totalsSource'], 'filtered')

                res_glob = query(path, {'preset': '24h', 'query': '*.openai.*', 'route': 'Residual-egress', 'source': 'mac-tun'}, now)
                self.assertEqual(res_glob['summary']['upload'], 80)
                self.assertEqual([t['name'] for t in res_glob['targets']], ['api.openai.com'])

                res_dl = query(path, {'preset': '24h', 'sortBy': 'download', 'limit': 1}, now)
                self.assertEqual([t['name'] for t in res_dl['targets']], ['cdn.example.org'])
                self.assertEqual(res_dl['summary']['targetCount'], 3)

                # 7d preset uses 6-hour buckets; locking a timestamp aligns to bucket start/end
                res7 = query(path, {'preset': '7d', 'lockedHour': 498 * 3600}, now)
                self.assertEqual(res7['bucketHours'], 6)
                self.assertIsNotNone(res7['lockedHour'])
                self.assertIsNotNone(res7['lockedEnd'])
                self.assertEqual(res7['lockedEnd'] - res7['lockedHour'], 6 * 3600)
                bucket = next(b for b in res7['buckets'] if b['start'] == res7['lockedHour'])
                self.assertEqual(res7['summary']['upload'], bucket['upload'])
                self.assertEqual(res7['summary']['download'], bucket['download'])

                # Drilldown returns peak bucket, routes, sources and series
                res_drill = query(path, {'preset': '24h', 'drilldownTarget': 'api.openai.com'}, now)
                drill = res_drill['drilldown']
                self.assertIsNotNone(drill)
                self.assertEqual(drill['upload'], 80)
                self.assertEqual(drill['download'], 15)
                self.assertEqual(drill['peakBucket']['upload'], 50)
                self.assertEqual(drill['routes'][0]['name'], 'Residual-egress')
                self.assertEqual(drill['sources'][0]['name'], 'mac-tun')
            finally:
                ledger.close()

    def test_cli_query_protocol(self):
        script = Path(__file__).resolve().parents[1] / 'src/day8_gateway/traffic_report.py'
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'ledger.sqlite3'
            ledger = Ledger(path)
            now = int(ledger.report(1)['from'])
            ledger.record(now, 'Day8-native', 'mac-tun', '', 'cli.test', 12, 34)
            ledger.flush(now)
            ledger.close()
            proc = subprocess.run(
                [sys.executable, str(script), '--query', '--path', str(path)],
                input=json.dumps({'preset': '24h', 'includeCurrent': True}),
                text=True, capture_output=True, check=True,
            )
            payload = json.loads(proc.stdout)
            self.assertTrue(payload['ok'])
            self.assertEqual([t['name'] for t in payload['query']['targets']], ['cli.test'])

            missing = subprocess.run(
                [sys.executable, str(script), '--query', '--path', str(Path(temp) / 'missing.sqlite3')],
                input='{}', text=True, capture_output=True, check=False,
            )
            self.assertFalse(json.loads(missing.stdout)['ok'])
