import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from day8_gateway import adapter, traffic


class TrafficTests(unittest.TestCase):
    def test_samples_increment_count_once_and_keep_transport_totals(self):
        now = int(time.time()) // 3600 * 3600 + 1800
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'usage.db'
            ledger = traffic.Ledger(path)
            row = {'id': 'a', 'chains': ['Residual-egress'], 'upload': 5, 'download': 10,
                   'metadata': {'sourceIP': '192.0.2.7', 'host': 'test.example',
                                'destinationIP': '198.51.100.1', 'processPath': '/tmp/example/browser'}}
            hidden = {'198.51.100.1'}
            ledger.sample([row], hidden, now)
            ledger.sample([{**row, 'download': 15}, {**row, 'id': 'b', 'chains': ['DIRECT']}],
                          hidden, now + 1)
            with patch.object(traffic.time, 'time', return_value=now + 1):
                ledger.transferred(8, 22)
            report = ledger.report(1, now + 2)
            self.assertEqual(report['transport'], {'upload': 8, 'download': 22})
            self.assertEqual(report['sampled'], {'upload': 5, 'download': 15})
            self.assertEqual(report['top'][0], {
                'route': 'Residual-egress', 'source': '192.0.2.7', 'process': 'browser',
                'destination': 'test.example', 'upload': 5, 'download': 15,
            })
            ledger.close()
            reopened = traffic.Ledger(path)
            self.assertEqual(reopened.report(1, now + 3)['top'], report['top'])
            reopened.close()

    def test_internal_dial_does_not_count_twice_and_reports_ingress_label(self):
        with TemporaryDirectory() as temp:
            ledger = traffic.Ledger(Path(temp) / 'usage.db')
            now = int(time.time())
            ledger.record(now, 'Day8-native', '', '', '(upstream)', 11, 0)
            ledger.sample([
                {'id': 'outer', 'chains': ['Day8-native'], 'upload': 10,
                 'metadata': {'destinationIP': '192.0.2.7'}},
                {'id': 'request', 'chains': ['Residual-egress'], 'upload': 9,
                 'metadata': {'host': 'test.example', 'inboundName': 'system-tun', 'sourceIP': '127.0.0.1'}},
            ], {'192.0.2.7'}, now)
            report = ledger.report(1, now)
            self.assertEqual(report['sampled'], {'upload': 9, 'download': 0})
            row, = report['top']
            self.assertEqual(row['destination'], 'test.example')
            self.assertEqual(row['source'], 'mac-tun')
            ledger.close()

    def test_minute_table_records_and_prunes_independently_from_hourly(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'usage.db'
            ledger = traffic.Ledger(path)
            now = 2000 * 3600 + 120
            old_ts = now - (traffic.MINUTES + 10) * 60
            fresh_ts = now - 5 * 60
            try:
                ledger.record(old_ts, 'transport', '', '', '', 10, 20)
                ledger.record(fresh_ts, 'transport', '', '', '', 30, 40)
                ledger.record(fresh_ts, 'Residual-egress', 'mac-tun', '', 'api.example', 12, 8)
                ledger.flush(now)
                minute_rows = ledger.db.execute(
                    'SELECT minute, route, upload, download FROM usage_minute ORDER BY minute'
                ).fetchall()
                self.assertEqual(
                    minute_rows,
                    [
                        (fresh_ts // 60, 'Residual-egress', 12, 8),
                        (fresh_ts // 60, 'transport', 30, 40),
                    ],
                )
                # Hourly table retains the 48h+ record (within 31-day retention)
                hour_rows = ledger.db.execute(
                    'SELECT hour, upload FROM usage WHERE route = "transport" ORDER BY hour'
                ).fetchall()
                self.assertEqual(len(hour_rows), 2)
                self.assertEqual(hour_rows[0][1], 10)
            finally:
                ledger.close()


class AdapterTrafficTests(unittest.IsolatedAsyncioTestCase):
    async def test_meter_uses_forwarded_payload_sizes_in_both_directions(self):
        with TemporaryDirectory() as temp:
            ledger = traffic.Ledger(Path(temp) / 'usage.db')
            sent = asyncio.Event()

            class Stream:
                async def send(self, data):
                    self.upload = data
                    sent.set()

                async def receive(self):
                    await sent.wait()
                    if self.upload is None:
                        await asyncio.Future()
                    self.upload = None
                    return b'abcdef'

                async def close(self):
                    pass

            stream = Stream()
            class Peer:
                async def connect(self, *_):
                    return stream

            peer = Peer()
            active = set()

            def connect(reader, writer):
                task = asyncio.create_task(adapter.handle(reader, writer, peer, ledger.transferred))
                active.add(task)
                task.add_done_callback(active.discard)

            server = await asyncio.start_server(connect, '127.0.0.1', 0)
            try:
                reader, writer = await asyncio.open_connection('127.0.0.1', server.sockets[0].getsockname()[1])
                try:
                    writer.write(b'\x05\x01\x00\x05\x01\x00\x01\x7f\x00\x00\x01\x00\x50xyz')
                    async with asyncio.timeout(3):
                        self.assertEqual(await reader.readexactly(2), b'\x05\x00')
                        self.assertEqual((await reader.readexactly(10))[:2], b'\x05\x00')
                        self.assertEqual(await reader.readexactly(6), b'abcdef')
                    self.assertEqual(ledger.report(1)['transport'], {'upload': 3, 'download': 6})
                finally:
                    writer.close()
                    await writer.wait_closed()
            finally:
                server.close()
                await server.wait_closed()
                if active:
                    await asyncio.wait_for(asyncio.gather(*active), 3)
                ledger.close()
